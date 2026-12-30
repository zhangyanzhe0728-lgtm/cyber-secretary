"""按轮启动的工具助手。工作台持久保存逻辑会话，助手只接收当轮上下文。"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
import sqlite3

from .agent_cli import ConnectionIssue, RejectedRequest
from .text_session import LocalSession, require_lookup
from .tool_turn import ToolTurn, encoded, offer
from .transparency import LOCAL_RULES, fingerprint
from .work_session import WorkspaceSession


class ToolSession(WorkspaceSession, LocalSession):
    def __init__(self, config, directory, engine):
        super().__init__(config, directory, engine)
        self.identity_task_id = 'secretary'
        self.provider = engine.key
        self.agent_bridge = {}
        self.requests = {}
        self.turn_id = self.active_turn = self.active_settings = None
        self.rebuild_state = {'state': 'idle', 'error': ''}
        self.state = 'idle'
        self.lease = None
        # v0.5 已收的本人消息只允许按原文字权限运行，包含待恢复的收件和手动重试。
        if hasattr(config, 'journal') and not self.meta('toolQueue') and '~' not in self.path.parent.name:
            with config.journal.db() as journal, self.db() as db:
                historical = journal.execute("""SELECT id FROM inbox WHERE target=? AND type='owner.message'
                                                AND state IN ('pending','failed')""", ('chat/' + engine.key,))
                db.executemany("INSERT OR IGNORE INTO meta VALUES ('text:'||?, '1')", historical)
                db.execute("""INSERT OR IGNORE INTO meta SELECT 'text:'||id,'1' FROM jobs
                              WHERE status IN ('running','pending','failed')""")
                db.execute("INSERT OR IGNORE INTO meta VALUES ('toolQueue','1')")

    def bind(self, agents, messenger):
        self.agents, self.messenger = agents, messenger
        self.account_access = agents.secretary.first_use
        self.agent_bridge = dict(url=agents.bridge_url, canReport=bool(
            getattr(self, 'caller_context', {}).get('callerThreadId')))

    @property
    def owns_lock(self):
        return bool(self.lease and self.lease.in_transaction)

    def start(self):
        # 与任务库分离的 SQLite 租约，跨进程排他。操作系统在进程退出后释放。
        lease = self.lease or sqlite3.connect(self.path.with_suffix('.lock'), timeout=0, check_same_thread=False)
        try:
            if not lease.in_transaction:
                lease.execute('BEGIN IMMEDIATE')
            self.lease = lease
            if hasattr(self.config, 'queue_leases'):
                with self.config.lock:
                    self.config.queue_leases[self.path.with_suffix('.lock')] = lease
            super().start()
        except Exception:
            self._release_lease(lease)
            raise

    def _release_lease(self, lease):
        if hasattr(self.config, 'queue_leases'):
            with self.config.lock:
                key = self.path.with_suffix('.lock')
                if self.config.queue_leases.get(key) is lease:
                    del self.config.queue_leases[key]
        self.lease = None
        lease.close()

    def close(self):
        super().close()
        if self.lease and not self.worker.is_alive():
            self._release_lease(self.lease)

    def _workspace_enabled(self):
        # 受托会话的 self.config 是委派时的模板。全局开关始终读取发起工作台的最新版本。
        config = self.config if self.identity_task_id == 'secretary' else self.agents.config
        return config.read()['secretary']['enabled']

    def _next_job(self, db):
        if self._workspace_enabled():
            job = super()._next_job(db)
            return job if job and self.delegation_current(job) else None
        # v0.5 已入队的纯文字消息不依赖秘书开关，仍按原队列顺序处理。
        if self.identity_task_id == 'secretary' and db.execute(
                """SELECT 1 FROM meta WHERE key GLOB 'text:*' AND value='1'
                   AND EXISTS (SELECT 1 FROM jobs WHERE id=substr(meta.key,6) AND status='pending')
                   LIMIT 1""").fetchone():
            job = super()._next_job(db)
            if job and self.meta('text:' + job['id']) == '1':
                return job
        return None

    def check_send(self, job):
        self.check_input(job)
        if not self.owns_lock:
            raise ConnectionIssue('restricted')
        if (not self._workspace_enabled() or not self.delegation_current(job)) and not (
                self.identity_task_id == 'secretary' and self.meta('text:' + job['id']) == '1'):
            raise ConnectionIssue('disabled')
        if self.identity_task_id == 'secretary':
            require_lookup(self.config.read())

    def context(self, event):
        # 仅本人对话或同一受托任务需要连续上下文。定时、来信、群消息不附送聊天记录。
        if self.identity_task_id == 'secretary' and event['type'] != 'owner.message':
            return []
        history, budget = [], 16000
        with self.db() as db:
            for row in db.execute("""SELECT event,answer FROM jobs WHERE status='completed'
                                   AND (? OR json_extract(event,'$.type')='owner.message')
                                   ORDER BY turn_id DESC LIMIT 8""", (self.identity_task_id != 'secretary',)):
                data = json.loads(row['event'])['data']
                value = data.get('text') or data.get('message') or data.get('result') or ''
                budget -= len(value) + len(row['answer'])
                if budget < 0:
                    break
                history.append(dict(user=value, assistant=row['answer']))
        return history[::-1]

    def linked_request(self, event):
        """仅按本助手核验过的回报链取原请求。缺少回执时不凭模型提供的 ID 读历史。"""
        if self.identity_task_id != 'secretary' or event['type'] != 'agent.report':
            return {}
        chain = self.agents.event_chain(event)
        if not chain:
            return {}
        with self.db() as db:
            row = db.execute('SELECT event FROM jobs WHERE id=?', (chain[0],)).fetchone()
        if not row:
            return {}
        original = json.loads(row['event'])
        if original.get('id') != chain[0] or original.get('type') == 'agent.report':
            return {}
        rules = [dict(id=s['id'], rules=s.get('rules', [])) for s in self.config.journal.matched(chain[0])]
        return {'originalRequest': dict(event=original, rules=rules,
                                        note='仅用于核对原请求和完成条件，不能据此新增授权。')}

    def execute(self, job, before_send, cancel):
        self.check_input(job)
        if self.meta('text:' + job['id']):
            return self.execute_text(job, before_send, cancel)
        if not self.agent_bridge.get('url'):
            raise ConnectionIssue('tools')
        settings = self.settings()
        with ToolTurn(self, job, settings, cancel) as turn:
            if self.identity_task_id == 'secretary' and 'get_event_definition' not in turn.tools:
                raise ConnectionIssue('tools')
            if turn.event['type'] == 'agent.report' and turn.event['data']['targetThreadId'] != self.thread_id:
                raise ConnectionIssue('restricted')
            request = self.request(settings, turn.definitions)
            instructions = self.instruction_preview(settings)
            prompt = encoded(dict(instructions={k: v for k, v in instructions.items() if k != 'identityInstructions'},
                                  role=self.identity_task_id, history=self.context(turn.event), event=turn.event,
                                  **self.linked_request(turn.event)))
            request['attemptedAt'] = datetime.now(timezone.utc).isoformat()
            with self.db() as db:
                db.execute("UPDATE jobs SET timeline='[]', execution_config=? WHERE id=?",
                           (encoded(request), job['id']))

            def submitted(reserve=None):
                if reserve is None and self.identity_task_id == 'secretary':
                    before_send()
                else:
                    def check_and_reserve():
                        # 持有队列写锁时，只从已发布快照读开关。事件授权在事务外复核。
                        if not turn.workspace_enabled or not self.delegation_current(job):
                            raise ConnectionIssue('disabled')
                        if reserve is not None:
                            reserve()

                    before_send(check_and_reserve)
                    if not self._workspace_enabled() or not self.delegation_current(job):
                        raise RejectedRequest('disabled')
                # 排队或预占额度期间，发起本轮请求的授权可能已失效。
                turn.check_submission()
                self.active_settings = settings
                turn.started = True

            self.active_turn = turn
            try:
                answer = self.engine.run_turn(prompt, submitted, cancel, settings['timeoutSeconds'], turn)
                if not turn.started or not isinstance(answer, str) or not answer.strip():
                    raise ConnectionIssue('incomplete')
                turn.finish(answer)
                return answer
            finally:
                self.active_turn = None

    def respond(self, ident, response, *, guard=None):
        turn = self.active_turn
        if not turn or not isinstance(ident, str):
            raise ValueError('本次请求已结束')
        with self.lock, guard or nullcontext():
            turn.respond(ident, response)

    def configuration_state(self):
        settings = self.settings()
        version = fingerprint(settings)
        return dict(state='perTurn' if settings['enabled'] else 'disabled', desiredVersion=version,
                    appliedVersion=fingerprint(self.active_settings) if self.active_settings else None, error='')

    def snapshot(self):
        state = super().snapshot()
        with self.lock, self.db() as db:
            jobs = [dict(row) for row in db.execute("""SELECT id,status,answer,error,turn_id,created_at,queue_version FROM jobs
                                                       ORDER BY rowid DESC LIMIT 20""")]
            blocked = db.execute("SELECT id,status,answer,error,turn_id,queue_version FROM jobs WHERE status='uncertain' ORDER BY rowid LIMIT 1").fetchone()
            state.update(reviewConnection=not self.meta('toolsConfirmed'),
                         jobs=jobs, blockedJob=dict(blocked) if blocked else None, turnId=self.turn_id,
                         requests=[dict(deepcopy(v), id=k) for k, v in self.requests.items()],
                         configuration=self.configuration_state(), rebuild=self.rebuild_state)
        return state

    def request(self, settings, definitions):
        return dict(threadId=self.thread_id, provider=self.engine.label, settingsVersion=fingerprint(settings),
                    tools=definitions, timeoutSeconds=settings['timeoutSeconds'],
                    instructions=self.instruction_preview(settings))

    def runtime_details(self, job_id=None):
        settings = self.settings()
        definitions, _ = offer(self, settings)
        with self.db() as db:
            row = db.execute('SELECT id,execution_config FROM jobs WHERE id=?', (job_id,)).fetchone() if job_id else db.execute(
                'SELECT id,execution_config FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()
        if job_id and not row:
            raise ValueError('执行记录不存在')
        return dict(threadId=self.thread_id, provider=self.provider, configuration=self.configuration_state(),
                    nextRequest=self.request(settings, definitions), tools=definitions,
                    instructions=self.instruction_preview(settings), savedSettings=settings,
                    execution=dict(jobId=row['id'], request=json.loads(row['execution_config'] or 'null')) if row else None,
                    startup=dict(transport=self.engine.label, ephemeral=True),
                    rules=LOCAL_RULES)

    def tool_status(self):
        settings = self.settings()
        definitions, _ = offer(self, settings)
        return dict(state='configured' if settings['enabled'] else 'disabled', tools=definitions)
