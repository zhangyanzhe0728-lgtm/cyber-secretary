"""按轮调用助手的持久队列。纯对话模式由运行层代查规则。"""
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
import json
import secrets
import sqlite3
import threading

from events.catalog import event_definition
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from . import turn_control
from .agent_cli import Cancelled, ConnectionIssue, RejectedRequest, TurnAssistant
from .log import SessionLog


def require_lookup(document):
    settings = document['secretary']
    tools = settings['mcpServers']['events']
    if (not tools['enabled'] or 'get_event_definition' not in settings['availableTools']
            or not any(t['name'] == 'get_event_definition' for t in tools['tools'])):
        raise ValueError('请在工具与授权和秘书配置中启用事件定义查询，再发送')


class LocalSession(SessionLog):
    def __init__(self, config, directory, engine: TurnAssistant):
        self.config, self.engine = config, engine
        self.initialize_log(directory)
        with self.db() as db:
            db.execute("CREATE INDEX IF NOT EXISTS completed_turns ON jobs(turn_id) WHERE status='completed'")
        self.thread_id = self.meta('threadId') or self.meta('threadId', 'chat-' + secrets.token_hex(16))
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.first_use = engine.access(self.stopping)
        self.wakeup = threading.Event()
        self.active = None
        self.paused = False
        self.worker = threading.Thread(target=self.run_when_ready, daemon=True)
        self.dormant = False
        self.error = ''

    def start(self):
        with self.db() as db:
            db.execute("""UPDATE jobs SET status='failed',error='发送前服务已退出，可以手动重试。'
                          WHERE status='running' AND id=(SELECT value FROM meta WHERE key='preparingJob')""")
            db.execute("DELETE FROM meta WHERE key='preparingJob'")
            db.execute("""UPDATE jobs SET status='uncertain',error='处理时服务退出，请核对结果。不会自动重发。'
                          WHERE status='running'""")
        # 连接可以长期保留历史。没有待办时不为每条历史连接常驻一个轮询线程。
        with self.lock, self.db() as db:
            self.dormant = hasattr(self, 'conversations') and not db.execute(
                "SELECT 1 FROM jobs WHERE status='pending' LIMIT 1").fetchone()
            if not self.dormant:
                self.worker.start()

    def notify_work(self):
        with self.lock:
            self.wakeup.set()
            if self.dormant and not self.stopping.is_set():
                self.dormant = False
                self.worker = threading.Thread(target=self.run, daemon=True)
                self.worker.start()

    def running_job(self):
        return None if self.dormant else super().running_job()

    def close(self):
        with self.lock:
            self.stopping.set()
            if self.active:
                self.active[1].set()
            self.wakeup.set()
        self.first_use.close()
        if self.worker.is_alive():
            self.worker.join(timeout=10)

    def enqueue_text(self, event):
        if event.type != OWNER_MESSAGE or event.sourceId != CHAT_SOURCE['id']:
            raise ValueError('该会话仅接收本人对话')
        with self.lock, self.db() as db:
            db.execute('INSERT OR IGNORE INTO jobs (id,event,status,created_at) VALUES (?,?,?,?)',
                       (event.id, json.dumps(asdict(event), ensure_ascii=False), 'pending',
                        datetime.now(timezone.utc).isoformat()))
        self.notify_work()

    def snapshot(self):
        with self.lock, self.db() as db:
            counts = dict(db.execute('SELECT status,count(*) FROM jobs GROUP BY status'))
            current = self.active[0] if self.active else None
            error = self.error or ('请先核对结果待确认的消息。' if counts.get('uncertain') else '')
        return dict(threadId=self.thread_id, counts=counts, state='working' if current else 'error' if error else 'idle',
                    requests=[], archives=[], error=error, activeJob=current, setupReview=None,
                    configuration=dict(state='applied'), reviewConnection=False, activeTurn=None)

    def interrupt(self, ident, expected_turn=None):
        with self.lock, self.db() as db:
            if expected_turn is not None and not db.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND status='running' AND turn_id=?",
                    (ident, expected_turn)).fetchone():
                raise ValueError('当前轮次已结束，请刷新核对')
            if expected_turn is None and db.execute(
                    "UPDATE jobs SET status='stopped' WHERE id=? AND status='pending'", (ident,)).rowcount:
                return 'stopped'
            if self.active and self.active[0] == ident:
                self.active[1].set()
                return 'interrupting'
        raise ValueError('消息已结束，请刷新查看')

    def resolve_job(self, ident, action, turn, status, *, guard=None):
        if status not in ('failed', 'uncertain') or action not in ('retry', 'skip'):
            raise ValueError('请核对处理方式')
        if action == 'retry' and status != 'failed':
            raise ValueError('结果未知，不能重试')
        with (guard or nullcontext()), self.lock, self.db() as db:
            changed = db.execute("""UPDATE jobs SET status=?,error='',queue_version=queue_version+?
                                    WHERE id=? AND turn_id=? AND status=?""",
                                 ('pending' if action == 'retry' else 'skipped', int(action=='retry'), ident, turn, status))
            if not changed.rowcount:
                raise ValueError('消息轮次或结果已变化，请刷新核对')
        self.notify_work()

    def text_prompt(self, job):
        from .roles import role_config, role_of
        doc = role_config(self.config.read(), role_of(self))
        require_lookup(doc)
        event = json.loads(job['event'])
        definition = event_definition(event['type'], doc.get('eventHandlingRules'))
        rules = self.config.journal.lookup(self, definition, doc)
        if not rules['subscriptions'] or rules['deliveryPolicy'] != 'internal':
            raise ValueError('没有匹配的内部回复规则')
        # 只保留本助手按处理顺序完成的最近对话。排队、取消、跳过的消息都不传给模型。
        history, remaining = [], 16000
        with self.db() as db:
            for row in db.execute("""SELECT event,answer FROM jobs WHERE status='completed'
                                     AND json_extract(event,'$.type')='owner.message' ORDER BY turn_id DESC LIMIT 8"""):
                text = json.loads(row['event'])['data']['text']
                remaining -= len(text) + len(row['answer'])
                if remaining < 0:
                    break
                history.append(dict(user=text, assistant=row['answer']))
        return json.dumps(dict(handlingRules=rules['handlingRules'], history=history[::-1],
                               event=dict(type=event['type'], data=event['data'])), ensure_ascii=False)

    def _next_job(self, db):
        return turn_control.next_job(db)

    def _claim(self):
        with self.lock, self.db() as db:
            self.paused = False
            # 先查状态索引。空闲时不读连接；暂停时不解析整批事件或为优先级排序。
            if (self.stopping.is_set() or
                    not db.execute("SELECT 1 FROM jobs WHERE status='pending' LIMIT 1").fetchone() or
                    db.execute("SELECT 1 FROM jobs WHERE status='uncertain' LIMIT 1").fetchone()):
                return None
            job = None if self.engine.paused() else self._next_job(db)
            self.paused = job is None
            if self.paused:
                return None
            sequence = int(self.meta('lastTurn') or 0) + 1
            if not db.execute("""UPDATE jobs SET status='running',turn_id=?
                                 WHERE id=? AND status='pending'""", (f'{sequence:020d}', job['id'])).rowcount:
                return None
            db.execute("INSERT OR REPLACE INTO meta VALUES ('lastTurn',?)", (str(sequence),))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('preparingJob',?)", (job['id'],))
            self.active = job['id'], threading.Event()
            self.turn_id = f'{sequence:020d}'
            self.state = 'working'
            return job

    def execute_text(self, job, before_send, cancel):
        return self.engine.complete(self.text_prompt(job), before_send, cancel)

    def check_send(self, job):
        require_lookup(self.config.read())

    def _process(self, job):
        from configuration import ConfigurationPending
        ident, cancel = self.active
        sent = retry_config = False

        def before_send(reserve=None):
            nonlocal sent
            if sent:
                raise ConnectionIssue('protocol')
            self.check_send(job)
            with self.lock, self.db() as db:
                if cancel.is_set():
                    raise Cancelled()
                # 先取得队列写锁。若提交前的校验失败，发送标记随本次事务一起回滚。
                if not db.execute("DELETE FROM meta WHERE key='preparingJob' AND value=?", (ident,)).rowcount:
                    raise ConnectionIssue('protocol')
                if reserve is not None:
                    reserve()
            sent = True

        access = getattr(self, 'account_access', self.first_use)
        generation = access.generation
        status, answer, error = 'completed', '', ''
        try:
            answer = self.execute(job, before_send, cancel)
            if not sent or not isinstance(answer, str) or not answer.strip():
                raise ConnectionIssue('incomplete')
            answer.encode('utf-8')  # 所有文字适配器的结果都须能安全写入本机记录。
        except Cancelled:
            status = 'stopped'
        except Exception as exc:
            answer = ''
            if isinstance(exc, ConnectionIssue):
                access.connection_lost(generation if exc.generation is None else exc.generation, exc.phase)
            status = 'uncertain' if sent and not isinstance(exc, RejectedRequest) else 'failed'
            error = str(exc) if isinstance(exc, ConnectionIssue) else '会话处理失败，请检查助手连接和事件定义查询权限。'
            retry_config = not sent and isinstance(exc, ConfigurationPending)
            if retry_config or (status == 'failed' and isinstance(exc, ConnectionIssue)
                                and exc.phase in ('modelLimit', 'disabled')):
                # 未提交的任务保留原位置，恢复后重新核对配置、权限和额度。
                status, error = 'pending', ''
            if status == 'uncertain':
                error += ' 消息可能已送达，请核对后跳过，不会自动重发。'
        with self.lock, self.db() as db:
            if retry_config and cancel.is_set():
                status = 'stopped'
            db.execute("""UPDATE jobs SET status=?,answer=?,error=? WHERE id=? AND status='running'""",
                       (status, answer, error, ident))
            db.execute("DELETE FROM meta WHERE key='preparingJob' AND value=?", (ident,))
            self.active = self.turn_id = None
            self.state = 'idle'
        if retry_config:
            self.wakeup.wait(1)

    def run(self):
        from configuration import ConfigurationPending
        while not self.stopping.is_set():
            self.wakeup.clear()
            try:
                try:
                    job = self._claim()
                except ConfigurationPending:
                    # 尚未领取任务，保留队列。会话记录自身的读写故障仍按原规则暂停。
                    self.wakeup.wait(1)
                    continue
                if job:
                    self._process(job)
                    continue
            except sqlite3.Error:
                with self.lock:
                    self.active = None
                    self.error = '本机会话记录读写失败，已暂停。请检查磁盘后重启工作台。'
                return
            if not self.paused and hasattr(self, 'conversations'):
                with self.lock:
                    if self.wakeup.is_set():
                        continue
                    self.dormant = True
                    return
            self.wakeup.wait(2 if self.paused else None)


class TextSession(LocalSession):
    """不向模型暴露工作台工具，只接收本人消息。"""
    enqueue = LocalSession.enqueue_text
    execute = LocalSession.execute_text
