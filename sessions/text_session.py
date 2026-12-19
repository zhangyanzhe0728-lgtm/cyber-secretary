"""按轮调用本地 CLI 的持久队列。纯对话模式由运行层代查规则。"""
from dataclasses import asdict
from datetime import datetime, timezone
import json
import secrets
import sqlite3
import threading

from events.catalog import event_definition
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from . import turn_control
from .agent_cli import Cancelled, ConnectionIssue, LocalCLI
from .access import TextSetup
from .log import SessionLog


def require_lookup(document):
    settings = document['secretary']
    tools = settings['mcpServers']['events']
    if (not tools['enabled'] or 'get_event_definition' not in settings['availableTools']
            or not any(t['name'] == 'get_event_definition' for t in tools['tools'])):
        raise ValueError('请在工具与授权和秘书配置中启用事件定义查询，再发送')


class LocalSession(SessionLog):
    def __init__(self, config, directory, engine: LocalCLI):
        self.config, self.engine = config, engine
        self.initialize_log(directory)
        with self.db() as db:
            db.execute("CREATE INDEX IF NOT EXISTS completed_turns ON jobs(turn_id) WHERE status='completed'")
        self.thread_id = self.meta('threadId') or self.meta('threadId', 'chat-' + secrets.token_hex(16))
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.first_use = TextSetup(engine, self.stopping)
        self.wakeup = threading.Event()
        self.active = None
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.error = ''

    def start(self):
        with self.db() as db:
            db.execute("""UPDATE jobs SET status='failed',error='发送前服务已退出，可以手动重试。'
                          WHERE status='running' AND id=(SELECT value FROM meta WHERE key='preparingJob')""")
            db.execute("DELETE FROM meta WHERE key='preparingJob'")
            db.execute("""UPDATE jobs SET status='uncertain',error='处理时服务退出，请核对结果。不会自动重发。'
                          WHERE status='running'""")
        self.worker.start()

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
        self.wakeup.set()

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

    def resolve_job(self, ident, action, turn, status):
        if status not in ('failed', 'uncertain') or action not in ('retry', 'skip'):
            raise ValueError('请核对处理方式')
        if action == 'retry' and status != 'failed':
            raise ValueError('结果未知，不能重试')
        with self.lock, self.db() as db:
            changed = db.execute("""UPDATE jobs SET status=?,error='',queue_version=queue_version+?
                                    WHERE id=? AND turn_id=? AND status=?""",
                                 ('pending' if action == 'retry' else 'skipped', int(action=='retry'), ident, turn, status))
            if not changed.rowcount:
                raise ValueError('消息轮次或结果已变化，请刷新核对')
        self.wakeup.set()

    def text_prompt(self, job):
        doc = self.config.read()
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

    def enabled(self, job):
        return True

    def _claim(self):
        with self.lock, self.db() as db:
            if self.stopping.is_set() or db.execute("SELECT 1 FROM jobs WHERE status='uncertain' LIMIT 1").fetchone():
                return None
            job = turn_control.next_job(db)
            if not job or not self.enabled(job):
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
        ident, cancel = self.active
        sent = False

        def before_send():
            nonlocal sent
            if sent:
                raise ConnectionIssue('protocol')
            self.check_send(job)
            with self.lock, self.db() as db:
                if cancel.is_set():
                    raise Cancelled()
                # 在交给 CLI 前持久化发送边界，重启只把可能已提交的轮次归为待核对。
                if not db.execute("DELETE FROM meta WHERE key='preparingJob' AND value=?", (ident,)).rowcount:
                    raise ConnectionIssue('protocol')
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
                access.connection_lost(generation, exc.phase)
            status = 'uncertain' if sent else 'failed'
            error = str(exc) if isinstance(exc, ConnectionIssue) else '会话处理失败，请检查助手连接和事件定义查询权限。'
            if sent:
                error += ' 消息可能已送达，请核对后跳过，不会自动重发。'
        with self.lock, self.db() as db:
            db.execute("""UPDATE jobs SET status=?,answer=?,error=? WHERE id=? AND status='running'""",
                       (status, answer, error, ident))
            db.execute("DELETE FROM meta WHERE key='preparingJob' AND value=?", (ident,))
            self.active = self.turn_id = None
            self.state = 'idle'

    def run(self):
        while not self.stopping.is_set():
            self.wakeup.clear()
            try:
                job = self._claim()
                if job:
                    self._process(job)
                    continue
            except sqlite3.Error:
                with self.lock:
                    self.active = None
                    self.error = '本机会话记录读写失败，已暂停。请检查磁盘后重启工作台。'
                return
            self.wakeup.wait(getattr(self, 'check_interval', None))


class TextSession(LocalSession):
    """不向模型暴露工作台工具，只接收本人消息。"""
    enqueue = LocalSession.enqueue_text
    execute = LocalSession.execute_text
