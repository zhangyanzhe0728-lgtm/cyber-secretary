"""只迁入用户选择的已停机工作台。新旧目录不合并，不原地修复旧库。"""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import time

from .lease import exclusive, legacy_queue, LOCK, plain


def atomic_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        # Windows 读者短暂持有不允许删除的句柄时，原子替换会返回拒绝访问。
        # 有界重试同一已同步临时文件，绝不删除或截断原指针。
        for attempt in range(9):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 8:
                    raise
                time.sleep(.025 * (attempt + 1))
        if os.name == 'posix':
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def database(path, *, live=False):
    plain(path)
    options = '?mode=ro' if live else '?mode=ro&immutable=1'
    db = sqlite3.connect(path.as_uri() + options, uri=True, timeout=1 if live else 0)
    db.execute('PRAGMA trusted_schema=OFF')
    return closing(db)


def managed_db(rel):
    return (rel.as_posix() in ('secretary.sqlite3', 'agents/tasks.sqlite3', 'config.journal.sqlite3',
                               'config.models.sqlite3', 'config.mail.sqlite3', 'dingtalk-messages.sqlite3',
                               'records-index.sqlite3')
            or len(rel.parts) == 3 and rel.parts[0] in ('conversations', 'agents')
            and rel.name == 'secretary.sqlite3')


def sidecar(rel):
    for suffix in ('-wal', '-shm', '-journal'):
        if len(rel.name) > len(suffix) and rel.name.endswith(suffix) and managed_db(rel.with_name(rel.name[:-len(suffix)])):
            return suffix
    return None


def transient_lock(rel):
    # SQLite 的写租约会在 BEGIN IMMEDIATE 和关闭时临时创建、删除自己的 journal。
    # 这些文件由新进程重建，不能当成工作记录，也不能把租约复制给新工作台。
    if len(rel.parts) == 3 and rel.parts[0] in ('conversations', 'agents'):
        name = 'secretary.lock'
    elif len(rel.parts) == 1:
        name = 'config.models.credentials.lock'
    else:
        return False
    return rel.name in (name, name+'-journal', name+'-wal', name+'-shm')


def inventory(root):
    """不遍历联接、其他挂载点或特殊文件。只有停机后才允许复制工作台快照。"""
    device = plain(root).st_dev
    files = {}
    stack = [root]
    while stack:
        for path in stack.pop().iterdir():
            st = plain(path)
            if st.st_dev != device:
                raise ValueError('数据跨越多个磁盘，请先核对原工作台。')
            relative = path.relative_to(root)
            if stat.S_ISDIR(st.st_mode):
                stack.append(path)
                files[relative] = None
            elif relative.as_posix() not in (LOCK, '.managed') and not transient_lock(relative):
                auxiliary = sidecar(relative)
                if auxiliary in ('-wal', '-journal') and st.st_size:
                    raise ValueError('数据库仍有未合并的写入，请先用原工作台正常启动并退出。')
                if not auxiliary:
                    files[relative] = (st.st_size, st.st_mtime_ns, st.st_ino)
    return files


def validate_workspace(root):
    """在任何 SQLite 连接之前检查程序将直接写入的文件和子目录，避免跟随链接。"""
    plain(root)
    for path in root.iterdir():
        plain(path)
        if path.name in ('agents', 'conversations'):
            for entry in path.iterdir():
                if stat.S_ISDIR(plain(entry).st_mode):
                    for item in entry.iterdir():
                        plain(item)


def validate_history(root, *, live=False):
    """缺少历史库时不能让构造函数创建空表，特别是会重新补发首次请求的受托会话。"""
    validate_workspace(root)
    plain(root / 'config.json')
    cfg = json.loads((root / 'config.json').read_text('utf-8'))
    for rel, table in (('config.journal.sqlite3', 'versions'), ('config.mail.sqlite3', 'letters'),
                       ('dingtalk-messages.sqlite3', 'replies'), ('secretary.sqlite3', 'jobs'),
                       ('conversations/codebuddy/secretary.sqlite3', 'jobs')):
        with database(root / rel, live=live) as db:
            db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
    models = root / 'config.models.sqlite3'
    profiles, creating = set(), set()
    if models.exists():
        with database(models, live=live) as db:
            profiles = {row[0] for row in db.execute('SELECT id FROM profiles')}
            if 'creating_queue' in {r[1] for r in db.execute('PRAGMA table_info(profiles)')}:
                creating = {row[0] for row in db.execute('SELECT id FROM profiles WHERE creating_queue=1')}
    def model(key):
        return isinstance(key, str) and re.fullmatch(r'(api|text)_[a-f0-9]{24}', key)

    queues = {p.name for p in (root / 'conversations').iterdir() if model(p.name)}
    provider = cfg.get('automationProvider')
    if (queues - profiles or profiles - queues - creating or (model(provider) and provider not in profiles - creating)
            or any(not model(key) for key in profiles)):
        raise ValueError('模型连接与历史会话不一致，请核对原工作台。')
    for key in profiles - creating:
        with database(root / 'conversations' / key / 'secretary.sqlite3', live=live) as db:
            db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone()
    validate_assignments(root, live=live, valid_provider=lambda key: not model(key) or key in profiles - creating)


def validate_assignments(root, *, live=False, valid_provider=None):
    """启动任何会话前先核对受托队列。源码用户的配置文件名可以自定。"""
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        new_tasks = set()
        if 'creating_queue' in {r[1] for r in db.execute('PRAGMA table_info(tasks)')}:
            new_tasks = {row[0] for row in db.execute('SELECT id FROM tasks WHERE creating_queue=1')}
        tasks = list(db.execute('''SELECT t.id,t.message,t.settings,t.cycle,c.receipt FROM tasks t
                      LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle'''))
    for ident, message, settings, cycle, receipt in tasks:
        provider = json.loads(settings).get('_provider')
        if not re.fullmatch('[a-f0-9]{32}', ident) or (valid_provider and not valid_provider(provider)):
            raise ValueError('受托事项的会话标识或连接不完整，请先核对原工作台。')
        if ident in new_tasks and cycle == 1 and receipt is None:
            continue  # 尚未第一次启动工作线程，恢复首次入队不会重放已执行的请求。
        with database(root / 'agents' / ident / 'secretary.sqlite3', live=live) as db:
            job = db.execute('SELECT event FROM jobs WHERE id=?',
                             (hashlib.sha256(b'initial').hexdigest(),)).fetchone()
            if not job or json.loads(job[0])['data']['message'] != message:
                raise ValueError('受托事项缺少原始请求，已阻止自动重发。')
            if receipt is not None:
                proof = json.loads(receipt)
                last = db.execute('SELECT id,status FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()
                thread = db.execute("SELECT value FROM meta WHERE key='threadId'").fetchone()
                stopped_early = (not thread and proof.get('confirmedBy') == 'owner'
                                 and last[1] in ('stopped', 'skipped') and proof.get('threadId') is None)
                if (proof.get('taskId') != ident or proof.get('cycle') != cycle or 'threadId' not in proof
                        or (not stopped_early and (not thread or thread[0] != proof['threadId']))
                        or last[0] != proof.get('jobId') or last[1] not in ('completed','stopped','skipped')):
                    raise ValueError('受托事项的完成凭据与会话不一致，请核对原工作台。')


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def summary(root, *, live=False):
    plain(root / 'config.json')
    cfg = json.loads((root / 'config.json').read_text('utf-8'))
    rules = [s for s in cfg['subscriptions'] if s['match']['type'] != 'owner.message']
    with database(root / 'config.journal.sqlite3', live=live) as db:
        row = db.execute('SELECT revision,document FROM versions ORDER BY revision DESC LIMIT 1').fetchone()
        if not row or row[0] != cfg['revision'] or json.loads(row[1]) != cfg:
            raise ValueError('配置与版本记录不一致，请先回原工作台核对。')
        events = db.execute('SELECT COUNT(*) FROM inbox').fetchone()[0]
    with database(root / 'config.mail.sqlite3', live=live) as db:
        mail, todo = db.execute("SELECT COUNT(*), COUNT(*) FILTER(WHERE kind!='notice' AND state!='done') FROM letters").fetchone()
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        tasks = db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
    jobs = sessions = 0
    for path in [root / 'secretary.sqlite3', *sorted(root.glob('conversations/*/secretary.sqlite3'))]:
        with database(path, live=live) as db:
            amount = db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
            sessions += bool(amount)
            jobs += amount
    return dict(subscriptions=len(rules), active=sum(bool(s['enabled']) for s in rules),
                enabled=cfg['secretary']['enabled'], mail=mail, todo=todo, tasks=tasks, jobs=jobs,
                sessions=sessions, events=events, revision=cfg['revision'])


@contextmanager
def legacy(root):
    """v0.13 的工具队列即使未登录也持有此 SQLite 写租约。缺少该凭据时不猜是否停机。"""
    if root.name != 'data' or not (root.parent / 'main.py').is_file() or os.path.lexists(root / '.managed'):
        raise ValueError('请选择旧版源码工作台的文件夹，不能选择安装版或备份。')
    if not (root / 'config.json').is_file():
        raise ValueError('没有找到旧版 data/config.json，请选择包含 data 的文件夹。')
    plain(root)
    with (exclusive(root) if (root / LOCK).exists() else nullcontext()):
        with legacy_queue(root, required=True):
            yield


def inspect_old(folder, home):
    if not folder.is_absolute() or str(folder).startswith(('\\\\', '//')):
        raise ValueError('请选择本机文件夹。')
    plain(folder)
    root = folder.resolve() / 'data'
    if root.is_relative_to(home) or home.is_relative_to(root):
        raise ValueError('不能把当前工作台或其上级目录作为来源。')
    with legacy(root):
        files = inventory(root)
        revision = fingerprint(files)
        check_idle(root)
        return dict(root=str(root), version=revision, summary=summary(root))


def fingerprint(files):
    return hashlib.sha256(repr(sorted((str(k), v) for k, v in files.items())).encode()).hexdigest()


@contextmanager
def origin_lease(state):
    source = Path(state['legacy'])
    with legacy(source):
        if fingerprint(inventory(source)) != state['legacyVersion']:
            raise ValueError('原工作台已变化。请返回并撤销迁入，再重新选择旧版。')
        check_idle(source)
        yield


def check_origin(state):
    with origin_lease(state):
        pass


def ensure_empty(root, *, live=False):
    info = summary(root, live=live)
    with database(root / 'config.mail.sqlite3', live=live) as db:
        preferences = db.execute('SELECT 1 FROM preferences LIMIT 1').fetchone()
    if (info['revision'] != 1 or info['enabled'] or preferences
            or any(info[k] for k in ('subscriptions', 'jobs', 'events', 'mail', 'tasks'))
            or any((root / path).exists() for path in ('records', 'guides', 'config.models.sqlite3'))):
        raise ValueError('当前工作台已有数据，不能迁入或合并。原文件保持不变。')


def check_idle(root, *, live=False):
    """服务停止后再查一次。队列、委派和确认卡均不得在切换间隙被中断。"""
    with database(root / 'config.journal.sqlite3', live=live) as db:
        if db.execute("SELECT 1 FROM inbox WHERE state='pending' LIMIT 1").fetchone():
            raise ValueError('还有正在投递的事件，请稍后重试。')
        if db.execute("""SELECT 1 FROM receipts WHERE json_extract(detail,'$.status')='unknown'
                         AND COALESCE(json_extract(detail,'$.reviewedAt'),'')='' LIMIT 1""").fetchone():
            raise ValueError('有外部操作的结果待核对，请先查看站内信。')
        # 只考虑当前版本的有效确认卡。换会话、已发新请求或已过期的历史卡不能永久锁住升级。
        pending = dict(db.execute("""SELECT thread,event FROM setup_reviews
                       WHERE state IN ('ready','saving','recheck') AND
                       (revision=(SELECT MAX(revision) FROM versions)
                        OR (state!='saving' AND json_extract(preview,'$.mode')='connect'))"""))
    for path in [root / 'secretary.sqlite3', *root.glob('conversations/*/secretary.sqlite3'),
                 *root.glob('agents/*/secretary.sqlite3')]:
        with database(path, live=live) as db:
            if db.execute("SELECT 1 FROM jobs WHERE status IN ('pending','running','uncertain') LIMIT 1").fetchone():
                raise ValueError('还有排队、执行中或结果待核对的消息，请先在原会话处理。')
            if pending:
                thread = db.execute("SELECT value FROM meta WHERE key='threadId'").fetchone()
                if thread and thread[0] in pending:
                    latest = db.execute("""SELECT id,status FROM jobs WHERE json_extract(event,'$.type')='owner.message'
                                           ORDER BY rowid DESC LIMIT 1""").fetchone()
                    if latest == (pending[thread[0]], 'completed'):
                        raise ValueError('有待确认的配置，请先回到原会话处理。')
    with database(root / 'agents' / 'tasks.sqlite3', live=live) as db:
        if db.execute('''SELECT 1 FROM tasks t LEFT JOIN task_completions c
                         ON t.id=c.task_id AND t.cycle=c.cycle WHERE c.receipt IS NULL LIMIT 1''').fetchone():
            raise ValueError('受托事项仍未确认完成，请先回到原会话核对。')
    validate_history(root, live=live)


def snapshot(source, dest, expected=None):
    """目标始终是新目录。中断仅留下未激活的副本。"""
    files = inventory(source)
    if expected and fingerprint(files) != expected:
        raise ValueError('旧工作台数据已变化，请重新选择并核对。')
    check_idle(source)
    before = summary(source)
    size = sum(v[0] for v in files.values() if v)
    if shutil.disk_usage(dest.parent).free < size + (32 << 20):
        raise ValueError('本机空间不足，尚未切换数据。')
    dest.mkdir(mode=0o700)
    (dest / '.managed').touch(mode=0o600)
    for rel, meta in files.items():
        original, copy = source / rel, dest / rel
        attributes = plain(original)
        if meta is None:
            copy.mkdir(mode=0o700)
            continue
        if original.resolve() != original:
            raise ValueError('迁移时发现路径变化，请核对原目录。')
        with original.open('rb') as inp, copy.open('xb') as out:
            shutil.copyfileobj(inp, out, 1 << 20)
            out.flush()
            if os.name == 'posix':
                os.fchmod(out.fileno(), attributes.st_mode & 0o700)
            os.utime(copy, ns=(attributes.st_atime_ns, attributes.st_mtime_ns))
            os.fsync(out.fileno())
        if digest(original) != digest(copy):
            raise ValueError('副本校验未通过，已保留原目录。')
        if managed_db(rel):
            with database(copy) as db:
                if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError('数据完整性检查失败，请核对原工作台。')
    if inventory(source) != files or before != summary(dest):
        raise ValueError('数据复制期间有变化，请重新核对。')
    return before
