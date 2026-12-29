"""打开会话前验证真实文件和归属。已发布的秘书绝不以空队列替代缺失的历史。"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile

from desktop.lease import plain
from desktop.storage import database, verify_queue_owner
from .log import initialize_schema
from .roles import DEFAULT, target_for


def _initialize(path, target):
    # 工作台写租约内先在同目录创建空队列，归属与完整表结构同时可见。
    fd, temp = tempfile.mkstemp(prefix='.new-queue-', dir=path.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(temp)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            initialize_schema(db)
            db.execute("INSERT INTO meta VALUES('secretaryTarget',?)", (target,))
        if os.path.lexists(path):
            raise ValueError('秘书会话目录发生变化，不能覆盖原队列')
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def open_queue(hub, engine, *, fresh=False):
    root, rid = hub.config.path.parent, hub.role_id
    primary = engine.primary_queue and rid == DEFAULT
    target = 'secretary' if primary else target_for(rid, engine.key)
    folder = root if primary else root / 'conversations' / target[5:]
    path = folder / 'secretary.sqlite3'
    parents = (root,) if primary else (root, folder.parent, folder)
    for part in parents:
        if os.path.lexists(part):
            plain(part)
    if fresh and os.path.lexists(folder):
        raise ValueError('该秘书的存储位置已存在，不能复用')
    for base in (path, path.with_suffix('.lock')):
        for suffix in ('', '-journal', '-wal', '-shm'):
            file = base.with_name(base.name + suffix)
            if os.path.lexists(file):
                plain(file)
    new = not path.exists()
    managed = getattr(engine, 'store', None) is hub.models.store
    preparing = managed and hub.models.store.preparing(engine.key)
    if new and hub.protect_history and not fresh and not preparing:
        raise ValueError('秘书的历史会话缺失，请恢复完整工作台备份')
    if not new:
        with database(path, live=True) as db:
            verify_queue_owner(db, target, legacy=rid == DEFAULT and not hub.protect_history,
                               initializing=preparing)
    folder.mkdir(parents=True, exist_ok=True)
    if new:
        _initialize(path, target)
    elif preparing or rid == DEFAULT and not hub.protect_history:
        # 已核验的旧版默认会话，或从未发布且完全为空的创建中连接。
        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            initialize_schema(db)
            db.execute("INSERT OR IGNORE INTO meta VALUES('secretaryTarget',?)", (target,))
    session = engine.open_session(hub.config, folder)
    session.role_id, session.provider, session.target = rid, engine.key, target
    session.conversations = hub
    session.queue_identity = tuple((p, plain(p)) for p in (*parents, path))
    return session
