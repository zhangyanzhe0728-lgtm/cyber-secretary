"""各会话使用独立目录，复用相同的消息、游标与本机回执格式。"""
from contextlib import contextmanager
import json
import os
from desktop.lease import plain
import secrets
from pathlib import Path
import sqlite3

from . import turn_control


def initialize_schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, event TEXT NOT NULL, '
               'status TEXT NOT NULL, answer TEXT NOT NULL DEFAULT "", error TEXT NOT NULL DEFAULT "", '
               'turn_id TEXT, created_at TEXT NOT NULL)')
    if 'steps' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
        db.execute("ALTER TABLE jobs ADD COLUMN steps TEXT NOT NULL DEFAULT '[]'")
    if 'timeline' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
        db.execute("ALTER TABLE jobs ADD COLUMN timeline TEXT NOT NULL DEFAULT '[]'")
    if 'execution_config' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
        db.execute("ALTER TABLE jobs ADD COLUMN execution_config TEXT")
    if 'queue_version' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
        db.execute('ALTER TABLE jobs ADD COLUMN queue_version INTEGER NOT NULL DEFAULT 0')
    db.execute('CREATE TABLE IF NOT EXISTS archives (thread_id TEXT PRIMARY KEY, archived_at TEXT NOT NULL, replacement_id TEXT NOT NULL)')
    db.execute('CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status)')
    turn_control.initialize(db)


class SessionLog:
    def run_when_ready(self):
        # 安装版可先取得原生队列的写租约。父进程确认工作台指针前，禁止启动真实助手。
        gate = getattr(self, 'startup_gate', None)
        if gate is not None:
            gate.wait()
        if not self.stopping.is_set():
            self.run()

    def initialize_log(self, directory):
        self.history_revision = secrets.token_hex(12)
        self.path = Path(directory) / 'secretary.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            owner = getattr(self.config, 'task_owner', None)
            if isinstance(owner, list):
                # 受托库必须先有归属，才允许创建本地会话标识。建表失败时一起回滚。
                db.execute('BEGIN IMMEDIATE')
            initialize_schema(db)
            if isinstance(owner, list):
                db.execute("INSERT OR IGNORE INTO meta VALUES('taskOwner',?)", (json.dumps(owner),))
                actual = db.execute("SELECT value FROM meta WHERE key='taskOwner'").fetchone()
                if not actual or json.loads(actual[0]) != owner:
                    raise ValueError('受托队列归属已变化，请核对原会话')

    @contextmanager
    def db(self):
        if hasattr(self, 'queue_identity'):
            for part, expected in self.queue_identity:
                if not os.path.samestat(plain(part), expected):
                    raise ValueError('会话目录或历史文件被替换，请重新核对工作台')
            for suffix in ('-journal', '-wal', '-shm'):
                side = self.path.with_name(self.path.name + suffix)
                try:
                    plain(side, sqlite_temporary=True)
                except FileNotFoundError:
                    pass  # 写事务提交时 SQLite 会立即删除自己的临时日志。
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
            if db.total_changes:
                # 仅已提交的写入使缓存失效。进程重启也会更换标识，无需读取整份历史。
                self.history_revision = secrets.token_hex(12)
        finally:
            db.close()

    def meta(self, key, value=None):
        with self.db() as db:
            if value is not None:
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, value))
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return row['value'] if row else None

    def cancel_queued(self, ident, version):
        """只取消页面看到的那次排队。领取、重试和取消共用同一条原子状态检查。"""
        if type(version) is not int or not 0 <= version < 2**63:
            raise ValueError('排队版本无效')
        with self.db() as db:
            return bool(db.execute("""UPDATE jobs SET status='stopped'
                                      WHERE id=? AND status='pending' AND queue_version=?""",
                                   (ident, version)).rowcount)

    def notify_work(self):
        self.wakeup.set()

    def running_job(self):
        with self.db() as db:
            row = db.execute("SELECT id,turn_id,event FROM jobs WHERE status='running' LIMIT 1").fetchone()
        if not row:
            return None
        event = json.loads(row['event'])
        preview = event.get('data', {}).get('text', '') if event.get('type') == 'owner.message' else ''
        return dict(jobId=row['id'], turnId=row['turn_id'], type=event.get('type'),
                    preview=' '.join(preview.split())[:42])

    def history(self, before=None, after=None, watch=None):
        if watch is not None and (before is not None or after is not None or not 1 <= len(watch) <= 64
                                  or any(type(i) is not int or not 0 < i < 2**63 for i in watch)):
            raise ValueError('历史记录核对范围无效')
        if before is not None and after is not None:
            raise ValueError('不能同时向前和向后查询记录')
        if any(type(value) is not int or value < 1 for value in (before, after) if value is not None):
            raise ValueError('记录位置无效')
        clause, values = 'WHERE rowid >= ?', (int(self.meta('historyStart') or 0),)
        if before is not None:
            clause += ' AND rowid < ?'
            values += (before,)
        if after is not None:
            clause += ' AND rowid >= ?'
            values += (after,)
        if watch:
            clause += ' AND rowid IN (' + ','.join('?' for _ in watch) + ')'
            values += tuple(watch)
        order = 'ASC' if after is not None else 'DESC'
        limit = len(watch) if watch else 30
        with self.db() as db:
            rows = db.execute(f'SELECT rowid AS sequence,* FROM jobs {clause} ORDER BY rowid {order} LIMIT ?',
                              (*values, limit+1)).fetchall()
            items = [dict(row) for row in rows[:limit]]
            turn_control.attach_guidance(db, items)
        for item in items:
            item.pop('execution_config', None)
            item['event'] = json.loads(item['event'])
            item['steps'] = json.loads(item['steps'])
            item['timeline'] = json.loads(item['timeline'])
        if after is None:
            items.reverse()
        return {'items': items, 'hasMore': len(rows) > limit}
