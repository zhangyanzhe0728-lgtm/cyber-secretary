"""锁住实际工作目录。文件始终留在原位，生存期由内核管理，不靠删除 PID 文件解锁。"""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import stat


class InUse(RuntimeError):
    pass


LOCK = '.secretary.lock'


def plain(path, *, sqlite_temporary=False):
    info = path.lstat()
    # 与提交并发时，POSIX 可能返回刚被移除的 SQLite 日志。只对这类普通临时文件重查一次。
    # 消失时由调用者处理 FileNotFoundError，仍在原路径的文件必须通过下方全部检查。
    if (sqlite_temporary and os.name == 'posix' and stat.S_ISREG(info.st_mode) and info.st_nlink == 0
            and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
        info = path.lstat()
    # Windows 上 SQLite 删除日志时，文件名可能仍可查而链接数已归零。仅允许临时普通文件。
    deleting = sqlite_temporary and os.name == 'nt' and info.st_nlink == 0 and stat.S_ISREG(info.st_mode)
    if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or sqlite_temporary and not stat.S_ISREG(info.st_mode)
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
            or stat.S_ISREG(info.st_mode) and info.st_nlink != 1 and not deleting):
        raise ValueError('数据目录含链接或特殊文件，请先核对原件。')
    return info


@contextmanager
def exclusive(directory: Path):
    directory = directory.resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / LOCK
    if os.path.lexists(path):
        plain(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if not os.path.samestat(os.fstat(fd), plain(path)):
            raise InUse('工作目录已变化，请重新打开。')
        try:
            if os.name == 'nt':
                from msvcrt import LK_NBLCK, locking
                locking(fd, LK_NBLCK, 1)
            else:
                from fcntl import LOCK_EX, LOCK_NB, flock
                flock(fd, LOCK_EX | LOCK_NB)
        except OSError as exc:
            raise InUse('数据目录正在使用或无法独占。请回到原工作台，勿同时打开两份。') from exc
        yield directory
    finally:
        os.close(fd)


@contextmanager
def legacy_queue(root, *, required=False, owned=None):
    """v0.13 没有目录锁，但工作台即使未启用助手也会持有工具队列的写租约。"""
    guard = root / 'conversations' / 'codebuddy' / 'secretary.lock'
    if owned and (instance := owned.get(guard)) is not None and instance.in_transaction:
        yield guard, instance
        return
    for entry in (guard.parent.parent, guard.parent, guard):
        if not os.path.lexists(entry):
            if required:
                raise ValueError('无法确认旧版已停机。请先用兼容的 v0.13 工作台正常启动并退出。')
            yield None
            return
        plain(entry)
    for suffix in ('-journal', '-wal', '-shm'):
        side = guard.with_name(guard.name + suffix)
        if os.path.lexists(side):
            plain(side)
    with closing(sqlite3.connect(guard.as_uri() + '?mode=rw', uri=True, timeout=0, check_same_thread=False)) as db:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            raise InUse('请先退出旧版工作台。只关闭浏览器不会停止服务。') from exc
        yield guard, db


@contextmanager
def source_lease(root, *, owned=None):
    with exclusive(root) as directory:
        if os.path.lexists(directory / '.managed'):
            raise ValueError('该数据目录由安装版管理，请通过原工作台操作。')
        with legacy_queue(directory, owned=owned) as held:
            yield held
