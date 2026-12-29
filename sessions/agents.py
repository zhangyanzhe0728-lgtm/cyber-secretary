"""Agent 调用：保存调用关系，提供查询、继续对话和显式回报。"""
from contextlib import contextmanager
from copy import copy, deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from uuid import uuid4

from desktop.lease import plain
from desktop.storage import database, verify_task_owner
from events import Event, EventBus
from integrations import dingtalk_notices
from events.impl.agent import AgentReport
from . import task_lifecycle
from .report_chain import Trace, stored_receipt, valid_receipt
from .codex import CodexSession, defaults
from .config import session_defaults
from .roles import DEFAULT, assigned, role_config, role_of
from .tools import configured_mcp_servers


def now():
    return datetime.now(timezone.utc).isoformat()


def key_hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def check_sidecars(path):
    for suffix in ('-journal', '-wal', '-shm'):
        try:
            plain(path.with_name(path.name + suffix), sqlite_temporary=True)
        except FileNotFoundError:
            pass  # SQLite 提交后会自行删除临时日志。


class AgentSession(CodexSession):
    def prompt(self, job):
        event = json.loads(job['event'])
        if event['type'] == 'agent.report' or event['data'].get('subscriptionRequest') or event['data'].get('ownerReplyTo'):
            return super().prompt(job)
        return event['data']['message']


class AgentTasks:
    initial_job_id = key_hash('initial')

    def __init__(self, config, directory, session_factory=AgentSession):
        self.config, self.session_factory = config, session_factory
        self.directory = Path(directory) / 'agents'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / 'tasks.sqlite3'
        self.storage_identity = tuple((p, plain(p)) for p in (self.directory.parent, self.directory))
        if os.path.lexists(self.path):
            plain(self.path)
        elif any(p.is_dir() for p in self.directory.iterdir()):
            raise ValueError('受托事项索引缺失，请核对工作台备份')
        self.lock = threading.RLock()
        self.sessions = {}
        self.blocked_projects = {}
        self.stopping = threading.Event()
        self.bridge_url = ''
        self.caller_tokens = {}
        self.checked_results = {}
        self.closed_rounds = {}  # 仅缓存已确认事项的不变轮次索引，不缓存正文或配置。
        self.secretary = None
        self.messenger = None
        self.bridge_lock = threading.Lock()
        self.turn_bridges = {}
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS report_receipts ('
                       'id TEXT PRIMARY KEY, message_hash TEXT NOT NULL, receipt TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, tool_id TEXT NOT NULL, '
                       'request_key TEXT NOT NULL, project TEXT NOT NULL, message TEXT NOT NULL, '
                       'settings TEXT NOT NULL, tool_name TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL, '
                       'UNIQUE(tool_id, request_key))')
            if 'caller_id' not in {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}:
                db.execute("ALTER TABLE tasks ADD COLUMN caller_id TEXT NOT NULL DEFAULT 'secretary'")
            columns = {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}
            if 'creating_queue' not in columns:
                db.execute('ALTER TABLE tasks ADD COLUMN creating_queue INTEGER NOT NULL DEFAULT 0')
            for column in ('caller_thread_id', 'caller_job_id'):
                if column not in columns:
                    db.execute(f'ALTER TABLE tasks ADD COLUMN {column} TEXT')
            task_lifecycle.initialize(db)
        self.storage_identity += ((self.path, plain(self.path)),)

    def for_secretary(self, secretary):
        """同一事项库和锁。只在调用上下文中绑定原发起会话，永不改写其他线程的身份。"""
        if secretary is self.secretary:
            return self
        view = copy(self)
        view.secretary = secretary
        return view

    @staticmethod
    def role_for_task(task):
        """归属只从创建时的快照读取。旧事项及其下级均归原秘书。"""
        return json.loads(task['settings']).get('_role', DEFAULT)

    def for_task(self, task):
        chats = getattr(self.secretary, 'conversations', None)
        provider = json.loads(task['settings']).get('_provider')
        role = self.role_for_task(task)
        if not chats:
            if provider or role != role_of(self.secretary):
                raise ValueError('原事项秘书或助手尚未连接')
            return self
        if role != role_of(self.secretary):
            chats = chats.for_role(role)
        return self.for_secretary(chats.session(provider or chats.primary_key))

    def bound_task(self, task_id):
        task = self.task(task_id)
        if self.for_task(task).secretary is not self.secretary:
            raise ValueError('只能查询或继续自己调用的 Agent 任务')
        return task

    def report_origin(self, task):
        """子任务的本地轮次标识可能相同。只用真实调用链最上层的派单记录选回报快照。"""
        if self.for_task(task).secretary is not self.secretary:
            raise ValueError('回报与发起秘书不匹配')
        seen = set()
        while task['caller_id'] != 'secretary':
            if task['id'] in seen:
                raise ValueError('受托事项的调用关系不完整')
            seen.add(task['id'])
            task = self.bound_task(task['caller_id'])
        return task['caller_job_id']

    def live_delegation(self, task, doc):
        """子任务不能在上级撤权后继续借用旧模板。沿持久化的直接调用关系追溯到原订阅。"""
        from .dispatch import approved, in_scope
        role = role_of(self.secretary)
        templates = {t['id']: t for t in doc['agentTools'] if t['enabled']}
        seen = set()
        child_id = None
        while task['id'] not in seen:
            seen.add(task['id'])
            tool = templates.get(task['tool_id'])
            settings = json.loads(task['settings'])
            if (self.role_for_task(task) != role or task['completion'] or not tool
                    or task['id'] in self.blocked_projects
                    or tool['name'] != task['tool_name']
                    or any(settings.get(key) != tool[key] for key in ('sandbox', 'approvalPolicy', 'approvalsReviewer'))
                    or bool(tool.get('subscriptionOnly')) != bool(settings.get('_subscriptionOnly'))):
                return False
            if task['project'] and not any(p['id'] == task['project'] and p['cwd'] == settings['cwd']
                                           for p in tool['projects']):
                return False
            if child_id and (child_id not in tool['availableTools']
                             or child_id not in settings.get('availableTools', settings.get('_availableTools', []))):
                return False
            if task['caller_id'] == 'secretary':
                origin = task['caller_job_id']
                return bool(origin and task['caller_thread_id'] == self.secretary.thread_id
                            and tool['id'] in doc['secretary']['availableTools']
                            and in_scope(self.config, doc, origin, role, self.secretary)
                            and approved(self.config, {'id': origin}, tool['name'], document=doc, role_id=role))
            child_id = tool['id']
            task = self.bound_task(task['caller_id'])
        return False

    def can_submit(self, session, job):
        """准备会话、排队或重启期间均可撤权。已执行的下级回报只按原收件凭据交还。"""
        allowed = self._can_submit(session, job)
        # 只记录本次提交核对的结果。取消、重试和接管后不能沿用旧提醒。
        session.waiting_delegation = None if allowed else (job['id'], job['queue_version'])
        return allowed

    def _can_submit(self, session, job):
        doc = self.config.read()
        if 'team' not in doc:
            return role_of(session) == DEFAULT
        ident = session.identity_task_id
        if self.sessions.get(ident) is not session or role_of(session) != role_of(self.secretary):
            return False
        task = self.bound_task(ident)
        if task['completion'] or session.task_cycle != task['cycle']:
            return False
        event = json.loads(job['event'])
        if event['type'] != 'agent.report':
            return self.live_delegation(task, doc)
        if (event['sourceId'] != self.config.agent_source_id or event['id'] != job['id']
                or event['data'].get('targetThreadId') != session.thread_id
                or self.config.journal.target_for(event['id']) != ident):
            return False
        with self.db() as db:
            ack = db.execute('SELECT * FROM report_receipts WHERE id=?', (event['id'],)).fetchone()
        return valid_receipt(self, ack, event)

    def child_permissions(self, task, doc):
        settings = json.loads(task['settings'])
        allowed = settings.get('availableTools', settings.get('_availableTools', []))
        if 'team' not in doc:
            return allowed if self.role_for_task(task) == DEFAULT else []
        if not self.live_delegation(task, doc):
            return []
        template = next(t for t in doc['agentTools'] if t['id'] == task['tool_id'])
        # 受托人把结果交还原发起者，由其核对交付范围；不直接使用工作台的发送账号。
        return [key for key in allowed if key in template['availableTools'] and key != 'reply_dingtalk_message']

    def caller_for_token(self, token):
        with self.lock:
            for caller_id, expected in self.caller_tokens.items():
                if token and secrets.compare_digest(token, expected):
                    return caller_id
        raise PermissionError('Agent 工具调用凭证无效')

    def available_tools(self, caller_id):
        doc = self.config.read()
        if caller_id == 'secretary':
            doc = role_config(doc, role_of(self.secretary))
            tools = doc.get('agentTools', [])
            allowed = doc.get('secretary', {}).get('availableTools')
            return [tool for tool in tools if tool['enabled'] and (allowed is None or tool['id'] in allowed)]
        task = self.bound_task(caller_id)
        tools = doc.get('agentTools', [])
        allowed = self.child_permissions(task, doc)
        return [tool for tool in tools if tool['enabled'] and tool['id'] in allowed]

    def owned_task(self, task_id, caller_id):
        task = self.bound_task(task_id)
        if task['caller_id'] != caller_id:
            raise ValueError('只能查询或继续自己调用的 Agent 任务')
        return task

    def group_origin(self, task, child_job):
        """只读委派从持久化的调用关系取原事件，任务正文不能指定来源或目标。"""
        settings = json.loads(task['settings'])
        if (not self.secretary or self.for_task(task).secretary is not self.secretary
                or task['caller_id'] != 'secretary' or not task['caller_thread_id']
                or task['caller_thread_id'] != self.secretary.thread_id
                or not settings.get('_subscriptionOnly') or settings.get('sandbox') != 'read-only'
                or not child_job or child_job['id'] != key_hash('initial') or child_job['status'] != 'running'
                or json.loads(child_job['event'])['data'].get('callerJobId') != task['caller_job_id']):
            raise PermissionError('只能关联原秘书会话直接委派的本轮只读任务')
        with self.secretary.db() as db:
            row = db.execute("SELECT event FROM jobs WHERE id=? AND status IN ('running','completed')",
                             (task['caller_job_id'],)).fetchone()
        if not row or not task['caller_job_id']:
            raise PermissionError('未找到有效的原始事件')
        event = json.loads(row['event'])
        if event['id'] != task['caller_job_id']:
            raise PermissionError('委派来源与事件标识不一致')
        return event, self.config.journal.matched(event['id'])

    def verified_group_task(self, report, original):
        """已入队的真实回报才能交回原订阅，不能从回报正文或同名工具取得授权。"""
        data = report['data']
        task = self.owned_task(data['taskId'], 'secretary')
        with self.lock, self.db() as db:
            ack = db.execute('SELECT * FROM report_receipts WHERE id=?', (report['id'],)).fetchone()
        if (not valid_receipt(self, ack, report)
                or report['type'] != 'agent.report' or report['sourceId'] != self.config.agent_source_id
                or data.get('replyParts') or data.get('ownerReplyTo') or not data.get('threadId')
                or data.get('jobId') != key_hash('initial') or data['tool'] != task['tool_name']
                or data['targetThreadId'] != self.secretary.thread_id or task['caller_thread_id'] != self.secretary.thread_id
                or not original or original['id'] != task['caller_job_id'] or original['id'] != data['callerJobId']):
            raise PermissionError('回报、调用任务、原事件或会话不一致')
        with self.secretary.db() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND status='completed'", (original['id'],)).fetchone():
                raise PermissionError('委派尚未完成')
        return task

    @contextmanager
    def db(self):
        for path, expected in self.storage_identity:
            if not os.path.samestat(plain(path), expected):
                raise ValueError('受托目录或事项索引已变化，请核对工作台备份')
        check_sidecars(self.path)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def task(self, task_id):
        with self.db() as db:
            row = db.execute(task_lifecycle.TASKS+' WHERE t.id=?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('Agent 任务不存在')
        return dict(row)

    def queue_path(self, ident):
        if not isinstance(ident, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,128}', ident):
            raise ValueError('受托事项标识无效')
        folder = self.directory / ident
        path = folder / 'secretary.sqlite3'
        for entry in (folder, path, folder / 'workspace', path.with_suffix('.lock')):
            if os.path.lexists(entry):
                plain(entry)
        check_sidecars(path)
        check_sidecars(path.with_suffix('.lock'))
        return path

    def _verify_queue(self, db, task, settings, creating):
        initial = None
        if creating and '_role' not in settings and 'team' not in self.config.read():
            # 关注列表平时只取标识，只有旧版创建中断才需核对原始派单。
            if 'message' not in task:
                task = self.task(task['id'])
                settings = json.loads(task['settings'])
            initial = task['message'], task['caller_job_id']
        return verify_task_owner(db, task['id'], settings, creating=creating, initial=initial)

    def session(self, task, *, inspect_only=False):
        self.require_role(task)
        owner = self.for_task(task)
        if owner is not self:
            return owner.session(task, inspect_only=inspect_only)
        with self.lock:
            if task['id'] not in self.sessions:
                task = self.bound_task(task['id'])
                if not inspect_only and task['id'] in self.blocked_projects:
                    raise task_lifecycle.ProjectOverlap(self.blocked_projects[task['id']])
                if not inspect_only and (task['completion'] or self.stopping.is_set()):
                    raise ValueError('事项已完成或服务正在停止。如需继续，请在事项中重新接管原会话')
                settings = json.loads(task['settings'])
                path = self.queue_path(task['id'])
                creating = task['creating_queue'] == 1 and task['cycle'] == 1 and not task['completion']
                if creating and inspect_only:
                    raise ValueError('受托事项还在初始化，请稍后再查看运行配置')
                if path.exists():
                    with database(path, live=True) as db:
                        self._verify_queue(db, task, settings, creating)
                elif not creating:
                    raise ValueError('受托事项缺少原始请求，已阻止自动重发。请先恢复原会话数据。')
                # 未指定项目的会话始终归当前工作台，不能在迁入后写入旧目录或备份。
                if not task['project']:
                    settings['cwd'] = str((self.directory / task['id'] / 'workspace').resolve())
                elif not inspect_only:
                    with self.db() as db:
                        task_lifecycle.check_project(self, db, self.role_for_task(task), settings['cwd'])
                provider = settings.pop('_provider', None)
                role = settings.pop('_role', DEFAULT)
                if '_availableTools' in settings:
                    settings['availableTools'] = settings.pop('_availableTools')
                def read_settings():
                    current = deepcopy(settings)
                    from integrations.external import agent_extensions
                    doc = self.config.read()
                    if 'team' in doc and not provider:
                        # 包括开通分工前创建的未结事项。原模板仅作为历史凭据保留。
                        current.update(sandbox='read-only', approvalPolicy='on-request',
                                       approvalsReviewer='user', _workspaceOnly=True)
                    current['availableTools'] = self.child_permissions(task, doc)
                    current['mcpServers'] = configured_mcp_servers(doc, current['availableTools'])
                    extensions = agent_extensions(doc, task['tool_id'], current['availableTools'])
                    definitions = [d for d, _ in extensions]
                    if definitions:
                        current['mcpServers']['events']['_agentExtensions'] = definitions
                    return {'secretary': current, 'agentTools': self.available_tools(task['id'])}
                expected = [task['id'], role, provider]
                config = SimpleNamespace(read=read_settings, task_owner=None if inspect_only else expected)
                if provider:
                    engine = self.secretary.conversations.providers[provider]
                    if engine.text_only or engine.primary_queue:
                        raise ValueError('此助手不能承接原委派任务')
                    session = engine.open_session(config, self.directory / task['id'])
                else:
                    session = self.session_factory(config, self.directory / task['id'])
                    # 模板保留受托会话的连接和原生写锁，接单则服从发起工作台的实时开关。
                    session.workspace_config = self.config
                session.caller_context = {'taskId': task['id'], 'callerTaskId': task['caller_id'],
                                          'callerThreadId': task['caller_thread_id'], 'callerJobId': task['caller_job_id']}
                session.identity_task_id = task['id']
                session.role_id = role
                session.agent_manager = self
                session.queue_identity = tuple((p, plain(p)) for p in (self.directory, path.parent, path))
                owner = session.meta('taskOwner')
                if owner is not None and json.loads(owner) != expected:
                    raise ValueError('受托队列与原事项、秘书或助手不匹配，请核对工作台备份')
                if not inspect_only and owner is None:
                    session.meta('taskOwner', json.dumps(expected))
                session.task_cycle = task['cycle']
                if provider:
                    session.bind(self, self.messenger)
                if inspect_only:
                    session.title = task['title']
                    return session
                if self.bridge_url and not provider:
                    token = self.caller_tokens.setdefault(task['id'], secrets.token_urlsafe(32))
                    session.agent_bridge = {'url': self.bridge_url, 'token': token, 'canReport': bool(task['caller_thread_id'])}
                session.title = task['title']
                self.sessions[task['id']] = session
                # 创建任务后即使服务退出，重启仍能补入尚未入队的首次请求。
                try:
                    self.enqueue(session, 'initial', task['message'], task)
                    if task['creating_queue']:
                        with self.db() as db:
                            db.execute('UPDATE tasks SET creating_queue=0 WHERE id=?', (task['id'],))
                    session.start()
                except Exception:
                    self.sessions.pop(task['id'], None)
                    self.caller_tokens.pop(task['id'], None)
                    raise
            return self.sessions[task['id']]

    def dispatch_context(self, task, initial):
        # 只绑定发起这一轮的真实消息，恢复旧任务时不借用其他派单的权限。
        context = {'callerJobId': task['caller_job_id'] if initial else None}
        if task['caller_id'] != 'secretary':
            parent = self.sessions.get(task['caller_id'])
            if not initial and parent and parent.thread_id == task['caller_thread_id']:
                with parent.db() as db:
                    row = db.execute("SELECT id FROM jobs WHERE status='running'").fetchone()
                    context['callerJobId'] = row[0] if row else None
            return context
        if (not self.secretary or task['caller_id'] != 'secretary'
                or task['caller_thread_id'] != self.secretary.thread_id):
            return context
        with self.secretary.db() as db:
            row = db.execute("SELECT id,event FROM jobs WHERE status='running'").fetchone()
        if not row or (initial and task['caller_job_id'] != row['id']):
            return context
        context['callerJobId'] = row['id']
        event = json.loads(row['event'])
        if event['type'] != 'dingtalk.message.received':
            return context
        if 'download_dingtalk_image' in json.loads(task['settings']).get('availableTools', []):
            context['imageEventId'] = row['id']
        journal = getattr(self.config, 'journal', None)
        if journal:
            if journal.policy(row['id']) != 'internal':
                match = self.grant(row['id'], task['tool_name'], event)
                if match:
                    context['replyOrigin'] = match
        return context

    def grant(self, ident, name, event):
        from .dispatch import in_scope
        current = self.config.read()
        journal = self.config.journal
        role = role_of(self.secretary)
        if not in_scope(self.config, current, ident, role, self.secretary):
            return None
        for original in journal.matched(ident):
            live = next((s for s in current['subscriptions'] if s['id']==original['id'] and s['enabled']), None)
            if (not live or assigned(current, original['id']) != role
                    or live.get('delivery') not in ('origin', 'ask')
                    or original.get('delivery') not in ('origin', 'ask')
                    or original['match'] != live['match']):
                continue
            for grant in original.get('grants', []):
                if (grant in live.get('grants', []) and grant['tool']==name
                        and grant['conversationId']==event['data']['conversation']['id']
                        and any(t['name']==name and t['enabled'] and t['id'] in current['secretary']['availableTools']
                                for t in current['agentTools'])):
                    return dict(grant, eventId=ident, sourceId=event['sourceId'], subscription=original['id'])
        return None

    def task_tool(self, task):
        # 旧任务保留创建时的会话设置，但停用、删除、改名或更改授权后不能再派新一轮。
        doc = self.config.read()
        if 'team' in doc and not self.live_delegation(task, doc):
            raise PermissionError('原事项的委派授权已变化，请由本人核实')
        tool = next((t for t in self.available_tools(task['caller_id'])
                     if t['id']==task['tool_id'] and t['name']==task['tool_name']), None)
        if not tool or bool(tool.get('subscriptionOnly')) != bool(json.loads(task['settings']).get('_subscriptionOnly')):
            raise PermissionError('原工具授权已变更，请由本人在事项中核对')
        return tool

    def event_chain(self, event):
        if event['type'] != 'agent.report':
            return (event['id'],)
        with self.lock:
            try:
                return self.authorization_path(event['data'].get('taskId'), event['id'], delivery=True)
            except (PermissionError,ValueError):
                # 回报可展示，断链时不继承外发等执行权限。
                return ()

    def authorization_path(self, task_id, ident, *, delivery=False, granted_by=None):
        with self.lock, self.db() as db:
            return Trace(self, db).path(task_id, ident, delivery=delivery, granted_by=granted_by)

    def job_context(self, task, job):
        event = json.loads(job['event'])
        if event['type'] != 'agent.report':
            return event['data']
        with self.lock, self.db() as db:
            return Trace(self, db).context(task, self.session(task, inspect_only=True), event)

    def check_subscription(self, tool, caller_id, origin=None, task_id=None):
        """受限工具的新任务与续跑均以原轮订阅快照和当前启用状态为准。"""
        from .dispatch import approved, in_scope
        doc = self.config.read()
        if not tool.get('subscriptionOnly') and ('team' not in doc or caller_id != 'secretary'):
            return
        if caller_id != 'secretary' or not self.secretary:
            raise PermissionError('该工具仅允许由命中的秘书订阅调用')
        if origin is None:
            with self.secretary.db() as db:
                row = db.execute("SELECT id FROM jobs WHERE status='running'").fetchone()
            origin = row['id'] if row else None
        if origin:
            # 普通工具也可能由回报本身的订阅明确派单。新事项只取当前规则，
            # 续办原事项才沿经核验的回报链恢复派单权限。
            if tool.get('subscriptionOnly'):
                origin = self.authorization_path(task_id, origin)[0]
            elif task_id is not None:
                grant = self.owned_task(task_id, caller_id)['caller_job_id']
                origin = self.authorization_path(task_id, origin, granted_by=grant)[0]
            role = role_of(self.secretary)
            if (in_scope(self.config, doc, origin, role, self.secretary)
                    and approved(self.config, {'id': origin}, tool['name'], document=doc, role_id=role)):
                return
        raise PermissionError('当前事件没有启用该工具的订阅，不能发起或继续任务')

    def enqueue(self, session, request_key, message, task):
        job_id = key_hash(request_key)
        with session.db() as db:
            existing = db.execute('SELECT event FROM jobs WHERE id=?', (job_id,)).fetchone()
        if existing:
            if json.loads(existing['event'])['data']['message'] != message:
                raise ValueError('相同 requestKey 不能用于不同消息')
            return False
        if request_key == 'initial' and not (task['creating_queue'] == 1 and task['cycle'] == 1 and not task['completion']):
            raise ValueError('受托事项缺少原始请求，已阻止自动重发。请先恢复原会话数据。')
        stamp = now()
        data = {'message': message, 'taskCycle': task['cycle'], **self.dispatch_context(task, request_key == 'initial')}
        if json.loads(task['settings']).get('_subscriptionOnly'):
            data['subscriptionRequest'] = True
        session.enqueue(Event(job_id, 'secretary', 'agent.message', stamp, stamp, data))
        return True

    def check_resolution(self, task, session, job_id, *, retry):
        """调用方持有事项管理锁。只处理原接管周期的阻塞轮次，否则核对最新一轮。"""
        with session.db() as db:
            job = db.execute("SELECT id,event FROM jobs WHERE status='uncertain' ORDER BY rowid LIMIT 1").fetchone()
            job = job or db.execute("SELECT id,event FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
        if not job or job['id']!=job_id:
            raise ValueError('已有更新的任务轮次，请核对最新结果')
        if not retry:
            return
        context = self.job_context(task, job)
        if context.get('taskCycle', 1)!=task['cycle']:
            raise ValueError('原任务轮次已经过期，不能在新一轮接管中重试')
        parent = self.secretary if task['caller_id']=='secretary' else self.sessions.get(task['caller_id'])
        if not parent or parent.thread_id != task['caller_thread_id']:
            raise ValueError('原调用会话已变化，不能续跑')
        tool = self.task_tool(task)
        origin = context.get('ownerReplyTo') or context.get('callerJobId')
        if tool.get('subscriptionOnly') and not origin:
            raise PermissionError('无法核对本轮的原始订阅，不能重试')
        self.check_subscription(tool, task['caller_id'], origin=origin, task_id=task['id'])

    def continue_report(self, report_id, message):
        """本机页面针对一份已核实的最新回报补充指示。此入口不作为 Agent 工具暴露。"""
        message = self.text({'message': message}, 'message').strip()
        with self.secretary.db() as db:
            row = db.execute("SELECT event FROM jobs WHERE id=? AND status='completed'", (report_id,)).fetchone()
        report = json.loads(row['event']) if row else {}
        if report.get('type') != 'agent.report' or report.get('sourceId') != self.config.agent_source_id:
            raise ValueError('请选择已处理的 Agent 回报')
        data = report['data']
        with self.lock:
            with self.db() as db:
                ack = db.execute('SELECT * FROM report_receipts WHERE id=?', (report_id,)).fetchone()
            task = self.owned_task(data['taskId'], 'secretary')
            if (not valid_receipt(self, ack, report)
                    or self.secretary.thread_id != data['targetThreadId']
                    or task['caller_thread_id'] != data['targetThreadId'] or not data.get('callerJobId')):
                raise PermissionError('回报与当前秘书会话不匹配')
            tool = self.task_tool(task)
            if not tool.get('subscriptionOnly'):
                raise PermissionError('当前工具不支持在回报上继续')
            self.check_subscription(tool, 'secretary', origin=report_id, task_id=task['id'])
            session = self.session(task)
            job_id = key_hash('owner:' + report_id)
            with session.db() as db:
                last = db.execute('SELECT id,status,event FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()
            if last and last['id'] == job_id and json.loads(last['event'])['data']['message'] == message:
                return dict(duplicate=True)
            if (not last or last['id'] != data['jobId'] or last['status'] != 'completed'
                    or session.thread_id != data['threadId']):
                raise ValueError('本轮仍在进行或已有后续处理，请检查最新任务及回报')
            stamp = now()
            session.enqueue(Event(job_id, 'secretary', 'agent.message', stamp, stamp,
                                  dict(message=message, taskCycle=task['cycle'], callerJobId=report_id, ownerReplyTo=report_id)))
            return dict(duplicate=False)

    @staticmethod
    def text(args, key):
        value = args.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 100000:
            raise ValueError(f'{key} 必须是非空文本')
        return value

    def call(self, name, args, caller_id='secretary'):
        controls = {
            'get_agent_result': {'taskId', 'waitSeconds'},
            'complete_agent_task': task_lifecycle.KEYS | {'reason'},
            'send_agent_message': {'taskId', 'message', 'requestKey', 'requestId', 'answers'},
            'report_to_caller': {'taskId', 'targetThreadId', 'message', 'requestKey', 'replyParts', 'title', 'summary'},
        }
        allowed = controls.get(name, {'callerThreadId', 'callerTaskId', 'project', 'message', 'requestKey'})
        if not isinstance(args, dict) or set(args) - allowed:
            raise ValueError('Agent 工具参数无效，请使用当前工具定义')
        if self.stopping.is_set():
            raise ValueError('服务正在停止')
        if caller_id != 'secretary':
            self.bound_task(caller_id)
        if name == 'report_to_caller':
            if self.text(args, 'taskId') != caller_id:
                raise ValueError('taskId 与当前调用身份不一致')
            return self.report_to_caller(caller_id, self.text(args, 'targetThreadId'), self.text(args, 'message'),
                                         self.text(args, 'requestKey'), args.get('replyParts'),
                                         {k:self.text(args,k)[:500] for k in ('title','summary') if k in args})
        if name == 'complete_agent_task':
            return task_lifecycle.confirm(self,args,caller=caller_id)
        if name == 'get_agent_result':
            task = self.owned_task(self.text(args, 'taskId'), caller_id)
            wait = args.get('waitSeconds', 0)
            if type(wait) is not int or not 0 <= wait <= 30:
                raise ValueError('waitSeconds 必须为 0–30 的整数')
            deadline = time.monotonic() + wait
            # 等待时不持有管理器锁，其他 Agent 调用与页面仍可正常响应。
            while True:
                result = self.snapshot(self.task(task['id']))
                remaining = deadline - time.monotonic()
                if result['status'] not in ('pending', 'running') or remaining <= 0:
                    task_lifecycle.record_check(self,caller_id,result)
                    return result
                if self.stopping.wait(min(0.2, remaining)):
                    raise ValueError('服务正在停止')
        if name == 'send_agent_message':
            task = self.owned_task(self.text(args, 'taskId'), caller_id)
            parent = self.secretary if caller_id == 'secretary' else self.sessions.get(caller_id)
            if not parent or task['caller_thread_id'] != parent.thread_id:
                raise ValueError('原调用会话已变化，不能续跑')
            with self.lock:
                task = self.owned_task(task['id'], caller_id)
                if task['completion']:
                    raise ValueError('事项已完成，需要本人重新接管后才能续跑')
                tool = self.task_tool(task)
                self.check_subscription(tool, caller_id, task_id=task['id'])
                if tool.get('subscriptionOnly') and 'requestId' in args:
                    raise PermissionError('受限工具的待确认问题由本人在任务面板处理')
                session = self.session(task)
                if 'requestId' in args:
                    if 'message' in args or 'requestKey' in args:
                        raise ValueError('回答问题与发送新消息不能同时进行')
                    self.answer_question(session, self.text(args, 'requestId'), args.get('answers'))
                else:
                    if 'answers' in args:
                        raise ValueError('回答问题需要 requestId')
                    message, request_key = self.text(args, 'message'), self.text(args, 'requestKey')
                    with session.db() as db:
                        existing = db.execute('SELECT event FROM jobs WHERE id=?', (key_hash('reply:' + request_key),)).fetchone()
                    if existing:
                        if json.loads(existing['event'])['data']['message'] != message:
                            raise ValueError('相同 requestKey 不能用于不同消息')
                        return self.snapshot(task)
                    if session.snapshot()['counts'].get('uncertain'):
                        raise ValueError('原会话结果待确认，请先核对；待确认业务问题使用 requestId 回答')
                    self.enqueue(session, 'reply:' + request_key, message, task)
                return self.snapshot(task)
        tool = next((item for item in self.available_tools(caller_id) if item['name'] == name), None)
        if tool is None:
            raise ValueError('Agent 工具不存在、未配置给当前调用方或已停用')
        self.check_subscription(tool, caller_id)
        message, request_key = (self.text(args, key) for key in ('message', 'requestKey'))
        project_id = self.text(args, 'project') if 'project' in args else ''
        caller_thread_id = self.text(args, 'callerThreadId')
        if self.text(args, 'callerTaskId') != caller_id:
            raise ValueError('callerTaskId 与当前调用身份不一致')
        caller_session = self.secretary if caller_id == 'secretary' else self.session(self.task(caller_id))
        if not caller_session or caller_session.thread_id != caller_thread_id:
            raise ValueError('callerThreadId 与当前发起会话不一致，请读取自己的运行身份')
        with caller_session.db() as db:
            row = db.execute('SELECT id FROM jobs WHERE status="running" ORDER BY rowid DESC LIMIT 1').fetchone()
            caller_job_id = row['id'] if row else None
        # 旧任务保留原去重键；子调用按调用方隔离同名请求。
        stored_key = request_key if caller_id == 'secretary' else key_hash(caller_id + ':' + request_key)
        if (caller_id == 'secretary' and caller_job_id and hasattr(self.config, 'journal')
                and self.config.journal.policy(caller_job_id) == 'group'):
            # 每个原事件每个工具只委派一次，重试换键也不会多开会话。
            stored_key = 'group:' + caller_job_id
        # 旧队列保留原键。其他助手的整条委派链继承秘书身份，切换偏好不迁移在途任务。
        chats = getattr(self.secretary, 'conversations', None)
        role = role_of(self.secretary)
        provider = getattr(self.secretary, 'provider', None)
        if provider == getattr(chats, 'primary_key', None) or getattr(self.secretary, 'target', 'secretary') == 'secretary':
            provider = None
        if provider:
            stored_key = key_hash(json.dumps([provider, caller_id, stored_key]))
        if role != DEFAULT:
            stored_key = key_hash(json.dumps([role, provider, caller_id, stored_key]))
        project = next((p for p in tool['projects'] if p['id'] == project_id), None)
        if project_id and project is None:
            raise ValueError('请选择工具已配置的项目')
        with self.lock:
            if self.stopping.is_set() or (caller_id!='secretary' and caller_id not in self.sessions):
                raise ValueError('发起会话已关闭，无法创建新任务')
            if (caller_session.thread_id != caller_thread_id
                    or caller_session.rebuild_state['state'] in ('pending', 'running')):
                raise ValueError('发起会话正在重建或已切换，不能创建新任务')
            doc = self.config.read()
            if 'team' in doc:
                # 同一资源排队期间可能已经撤权或切换处理轮次。
                with caller_session.db() as queue:
                    running = queue.execute("SELECT 1 FROM jobs WHERE id=? AND status='running'", (caller_job_id,)).fetchone()
                if not running or tool not in self.available_tools(caller_id):
                    raise PermissionError('原轮次或工具已变化，无法继续委派')
                self.check_subscription(tool, caller_id, origin=caller_job_id)
            with self.db() as db:
                old = db.execute('SELECT * FROM tasks WHERE tool_id=? AND request_key=?', (tool['id'], stored_key)).fetchone()
                if old:
                    previous = self.owned_task(old['id'], caller_id)
                    if (old['message'] != message or old['project'] != project_id
                            or old['caller_thread_id'] and old['caller_thread_id'] != caller_thread_id):
                        raise ValueError('相同 requestKey 不能用于不同任务')
                    return self.snapshot(previous)
                task_id = uuid4().hex
                if project:
                    workdir = project['cwd']
                    task_lifecycle.check_project(self, db, role, workdir)
                else:
                    workdir = str((self.directory / task_id / 'workspace').resolve())
                    Path(workdir).mkdir(parents=True, exist_ok=True)
                settings = defaults()
                if provider:
                    settings['_provider'] = provider
                if 'team' in doc:
                    settings['_role'] = role
                for key in session_defaults():
                    settings[key] = deepcopy(tool[key])
                if tool.get('subscriptionOnly'):
                    settings['_subscriptionOnly'] = True
                settings.update(enabled=True, cwd=workdir, eventInstructions='',
                                mcpServers=configured_mcp_servers(doc, tool['availableTools']))
                db.execute('INSERT INTO tasks (id,tool_id,request_key,project,message,settings,tool_name,title,created_at,caller_id,caller_thread_id,caller_job_id,creating_queue) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)', (task_id, tool['id'], stored_key,
                           project_id, message, json.dumps(settings, ensure_ascii=False), name,
                           tool['displayName'] + (' · ' + project_id if project_id else '') + ' · ' + message[:40], now(), caller_id, caller_thread_id, caller_job_id))
            return self.snapshot(self.task(task_id))

    def report_to_caller(self, caller_id, target_thread_id, message, request_key, reply_parts=None, meta=None):
        if caller_id == 'secretary':
            raise ValueError('秘书没有上级调用方，不能调用回报工具')
        task = self.bound_task(caller_id)
        if not task['caller_thread_id']:
            raise ValueError('此历史任务未保存发起会话，不能猜测回报目标；请由发起方查询结果')
        if target_thread_id != task['caller_thread_id']:
            raise ValueError('targetThreadId 不是本任务的发起会话')
        source = self.session(task)
        with source.db() as db:
            job = db.execute('SELECT id,turn_id,status,event FROM jobs ORDER BY CASE status WHEN "running" THEN 0 ELSE 1 END,rowid DESC LIMIT 1').fetchone()
        if reply_parts is not None and (not isinstance(reply_parts, list) or not 1 <= len(reply_parts) <= 20 or
                any(not isinstance(part, str) or not part.strip() or len(part.encode()) > 256 * 1024 for part in reply_parts)):
            raise ValueError('群回复需要 1 至 20 条非空正文，每条不超过 256 KiB')
        journal = getattr(self.config, 'journal', None)
        if journal and task['caller_job_id'] and journal.policy(task['caller_job_id']) == 'group':
            original, matches = self.group_origin(task, job)
            _, target = dingtalk_notices.authorize(self.config, original, matches, task=task, require_evidence=True)
            if reply_parts:
                raise PermissionError('只读委派仅接受内部文字回报')
            dingtalk_notices.require_sections(target, message)
            request_key = 'result'
        report_id = key_hash('agent-report:' + caller_id + ':' + request_key)
        stamp = now()
        context = self.job_context(task, job) if job else {}
        event = AgentReport(report_id, self.config.agent_source_id, stamp, stamp, {
            'taskId': task['id'], 'tool': task['tool_name'], 'project': task['project'],
            'threadId': source.thread_id, 'jobId': job['id'] if job else None,
            'turnId': job['turn_id'] if job else None, 'callerJobId': context.get('callerJobId',task['caller_job_id']),
            **({'ownerReplyTo':context['ownerReplyTo']} if context.get('ownerReplyTo') else {}),
            **(meta or {}),
            'targetThreadId': task['caller_thread_id'], 'result': message,
        })
        if reply_parts and job and job['status'] == 'running':
            if context.get('replyOrigin'):
                event.data['replyParts'] = reply_parts
        # 重试沿用首次发布回执，订阅变更只作用于新的回报。
        with self.lock, self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM report_receipts WHERE id=?', (report_id,)).fetchone()
            digest = key_hash(json.dumps([message, reply_parts]) if reply_parts else message)
            if hasattr(self.config,'journal'):
                digest = self.report_digest(event.data)
            if previous:
                if previous['message_hash'] != digest:
                    raise ValueError('相同 requestKey 不能用于不同回报')
                receipt = stored_receipt(previous, report_id, target_thread_id)
                if not receipt:
                    raise ValueError('原回报的回执不完整，请核对接收记录，不要更换 requestKey 补发')
                return {**receipt, 'deduplicated': True}
            receipt = self.publish_report(event, task)
            db.execute('INSERT INTO report_receipts VALUES (?,?,?)',
                       (report_id, digest, json.dumps(receipt, ensure_ascii=False)))
            return receipt

    @staticmethod
    def report_digest(data):
        return key_hash(json.dumps(data, sort_keys=True, ensure_ascii=False))

    def verified_origin(self, report_id, retry=False):
        with self.secretary.db() as db:
            row = db.execute("SELECT status,event FROM jobs WHERE id=?", (report_id,)).fetchone()
            if not row or row['status'] not in (('completed','failed') if retry else ('running',)):
                raise PermissionError('仅允许本轮已核对的回报')
            report = json.loads(row['event'])
            data = report['data']
            original = db.execute("SELECT event FROM jobs WHERE id=? AND status='completed'", (data.get('callerJobId'),)).fetchone()
        with self.lock, self.db() as db:
            ack = db.execute('SELECT * FROM report_receipts WHERE id=?', (report_id,)).fetchone()
        if (self.config.journal.delivery_policy(report_id, report, self.event_chain(report)) != 'origin'
                or not original or not valid_receipt(self, ack, report) or not data.get('replyParts')
                or report['type']!='agent.report' or report['sourceId']!=self.config.agent_source_id
                or data['targetThreadId'] != self.secretary.thread_id):
            raise PermissionError('回执、正文或发起会话不匹配')
        task = self.owned_task(data['taskId'], 'secretary')
        event = json.loads(original['event'])
        session = self.session(task,inspect_only=True)
        with session.db() as db:
            job = db.execute('SELECT event FROM jobs WHERE id=?', (data['jobId'],)).fetchone()
        grant = self.grant(data['callerJobId'], task['tool_name'], event)
        if (not grant or not job or task['caller_thread_id'] != self.secretary.thread_id
                or session.thread_id != data['threadId'] or event['data']['conversation']['type']!='group'
                or json.loads(job[0])['data'].get('replyOrigin') != grant):
            raise PermissionError('本轮来源不匹配或原群授权已撤销')
        return grant, event['data']['messageId'], data['replyParts']

    def publish_report(self, event, task):
        # 工具请求在独立线程中执行，使用发布时的订阅快照。多条命中只投递一次。
        inserted = None

        def deliver(report):
            nonlocal inserted
            if inserted is not None:
                return
            inserted = False
            target = self.secretary if task['caller_id'] == 'secretary' else self.session(self.bound_task(task['caller_id']))
            if target is None:
                raise ValueError('发起会话未连接，回报未入队')
            inserted = target.enqueue_report(report, task['caller_thread_id'])

        subscriptions = (item for item in self.config.read()['subscriptions']
                         if item['match']['sourceId'] == event.sourceId)
        if hasattr(self.config, 'journal'):
            target = task['caller_id']
            if target == 'secretary':
                target = getattr(self.secretary, 'target', 'secretary')
            ids, state = self.config.journal.route(self.config.read(), event, deliver, target,
                                                  role_id=self.role_for_task(task), origin_id=self.report_origin(task))
            results = dict.fromkeys(ids)
            if state == 'expired':
                raise ValueError('回报已过保留期')
        else:
            results = EventBus.from_subscriptions(subscriptions, deliver).publish(event)
        receipt = {'reportId': event.id, 'targetThreadId': task['caller_thread_id'],
                   'published': True, 'matchedSubscriptions': list(results)}
        if not results:
            return {**receipt, 'status': 'unmatched', 'deduplicated': False,
                    'notice': '事件已发布，无启用且匹配的订阅，未投递。无需重试。'}
        for error in results.values():
            if error is not None:
                raise error
        return {**receipt, 'status': 'queued', 'deduplicated': not inserted,
                'notice': '回报已持久化入队；调用方空闲后处理，入队不代表已阅读或业务已完成'}

    @staticmethod
    def answer_question(session, request_id, answers):
        with session.lock:
            request = session.requests.get(str(request_id))
            if not request or request['method'] != 'item/tool/requestUserInput':
                raise ValueError('仅可回答当前业务问题；操作审批须由用户在页面处理')
            ids = {q['id'] for q in request['params'].get('questions', [])}
            if not isinstance(answers, dict) or set(answers) != ids or any(not isinstance(v, str) or not v.strip() for v in answers.values()):
                raise ValueError('请回答请求中的全部 questionId')
            session.respond(request_id, {'answers': {key: {'answers': [value]} for key, value in answers.items()}})

    def cold(self, task, include_pending=False, *, brief=False):
        path = self.queue_path(task['id'])
        if not path.exists():
            return None
        with database(path, live=True) as db:
            db.row_factory = sqlite3.Row
            settings = json.loads(task['settings']) if 'settings' in task else {'_provider': task['provider']}
            if task.get('role'):
                settings['_role'] = task['role']
            creating = task.get('creating_queue') == 1 and task['cycle'] == 1 and not task.get('completion')
            if self._verify_queue(db, task, settings, creating) is None:
                return None
            meta = {} if brief else dict(db.execute('SELECT key,value FROM meta'))
            index = 'queue_version' if any(r[1]=='queue_version' for r in db.execute('PRAGMA table_info(jobs)')) else '0 AS queue_version'
            columns = 'id,status,turn_id,' if brief else 'id,status,answer,error,turn_id,'
            rows = db.execute("SELECT " + columns + index + " FROM jobs ORDER BY status IN ('uncertain','running') DESC,rowid DESC LIMIT 1").fetchall()
            if not include_pending and (not rows or db.execute("SELECT 1 FROM jobs WHERE status IN ('running','pending')").fetchone()):
                return None
            jobs = [dict(r) for r in rows]
            # 只读历史视图没有执行进程。和会话恢复时保持相同的中断语义。
            for job in jobs:
                if job['status'] == 'running':
                    job.update(status='uncertain', error='服务在处理时退出，请查看原会话确认结果')
            return dict(threadId=meta.get('threadId'), jobs=jobs, requests=[], error='',
                        configuration=dict(state='dormant'))

    @staticmethod
    def waiting_job(session, db):
        key = getattr(session, 'waiting_delegation', None)
        if key:
            return db.execute("""SELECT id,status,turn_id,queue_version FROM jobs
                                 WHERE id=? AND queue_version=? AND status='pending'""", key).fetchone()

    def attention(self, *, all_roles=False):
        """只返回请求标识、当前授权状态和阻塞轮次，不展示原文或启动休眠会话。"""
        from .dispatch import approval_current
        chats = getattr(self.secretary, 'conversations', None)
        with self.db() as db:
            tasks = [dict(r) for r in db.execute("""
                SELECT t.id,t.cycle,t.creating_queue,t.created_at,json_extract(t.settings,'$._provider') AS provider,
                       json_extract(t.settings,'$._role') AS role
                FROM tasks t LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle
                WHERE c.receipt IS NULL ORDER BY t.rowid DESC""")]
        for task in tasks:
            role = task['role'] or DEFAULT
            if not all_roles and role != role_of(self.secretary):
                continue
            with self.lock:
                session = self.sessions.get(task['id'])
                if session and session.task_cycle != task['cycle']:
                    continue
            waiting = None
            if session:
                with session.lock, session.db() as db:
                    pending = list(session.requests.items())
                    columns = 'SELECT id,status,turn_id,queue_version FROM jobs '
                    row = db.execute(columns + "WHERE status='uncertain' ORDER BY rowid LIMIT 1").fetchone()
                    if not row and not pending:
                        waiting = self.waiting_job(session, db)
                    row = row or waiting or db.execute(columns + 'ORDER BY rowid DESC LIMIT 1').fetchone()
                    job = dict(row) if row else {}
                requests = []
                for key, request in pending:
                    item = dict(id=key, method=request['method'])
                    if not approval_current(self.config, session, request):
                        item['revoked'] = True
                    requests.append(item)
            else:
                state = self.cold(task, True, brief=True)
                requests = []
                job = state['jobs'][0] if state and state['jobs'] else {}
            if waiting or requests or job.get('status') in ('failed', 'uncertain'):
                yield dict(taskId=task['id'], cycle=task['cycle'], updated=task['created_at'], roleId=role,
                           provider=task['provider'] or (chats.primary_key if chats else None),
                           requests=requests, status='waiting' if requests else job['status'],
                           **({'blockedReason': 'delegation'} if waiting else {}),
                           jobId=job.get('id'), turnId=job.get('turn_id'), queueVersion=job.get('queue_version'))

    def snapshot(self, task, read_only=False):
        from .dispatch import approval_current
        with self.lock:
            session = self.sessions.get(task['id'])
            if not session or session.task_cycle!=task.get('cycle'):
                task = self.task(task['id'])
            self.require_role(task)
            receipt = json.loads(task['completion']) if task['completion'] else None
            blocked = self.blocked_projects.get(task['id'])
            if not session and not receipt and not read_only and not blocked:
                session = self.session(task)
            waiting = None
            if session:
                state = session.snapshot()
                state['requests'] = [r if approval_current(self.config, session, r) else dict(r, revoked=True)
                                     for r in state['requests']]
                if (getattr(session, 'waiting_delegation', None) and not state.get('blockedJob')
                        and not state['requests'] and not blocked and not receipt):
                    with session.lock, session.db() as db:
                        waiting = self.waiting_job(session, db)
            else:
                state = self.cold(task, True) or dict(threadId=None,jobs=[],requests=[],error='',
                                                      configuration={'state':'notCreated'})
            # 状态反映原生会话是否已连接，不能只因存在 threadId 就声称持有写锁。
            process = getattr(session,'process',None)
            connected = bool(getattr(session, 'owns_lock', False) or
                             (process and process.poll() is None and session.active_settings))
            connection = 'released' if receipt or blocked else 'connected' if connected else 'restoring' if state['threadId'] else 'pending'
        if waiting:
            blocked = ('原委派授权或回报凭据已变化，本轮仍在排队。恢复原授权并核对通过后会自动继续。'
                       '如不再需要，可取消本轮排队。请在事项详情中核对整项完成后释放会话。')
        job = dict(waiting) if waiting else state.get('blockedJob') or (state['jobs'][0] if state['jobs'] else {})
        current = next((item for item in self.config.read().get('agentTools', []) if item['id'] == task['tool_id']), None)
        return {'taskId': task['id'], 'provider': getattr(self.for_task(task).secretary, 'provider', None),
                'roleId': self.role_for_task(task),
                'tool': current['name'] if current else task['tool_name'], 'project': task['project'],
                'callerThreadId': task['caller_thread_id'],
                'cycle': task['cycle'], 'completion': receipt, 'connection': connection,
                'taskStatus': 'confirmed' if receipt else 'open',
                **({'blockedReason': 'delegation'} if waiting else {}),
                'threadId': state['threadId'], 'status': 'waiting' if state['requests'] else job.get('status', 'pending'),
                'result': job.get('answer', ''), 'error': blocked or job.get('error', '') or state['error'],
                'turnId': job.get('turn_id'), 'queueVersion': job.get('queue_version'),
                'requests': state['requests'], 'jobId': job.get('id'), 'title': task['title'],
                'configuration': state['configuration'],
                'templateDifferences': self.template_differences(task)}

    def template_differences(self, task):
        template = next((tool for tool in self.config.read().get('agentTools', []) if tool['id'] == task['tool_id']), None)
        saved = json.loads(task['settings'])
        if template is None:
            return ['工具模板已移除']
        changed = [key for key in session_defaults() if saved.get(key) != template.get(key)]
        project = next((p for p in template['projects'] if p['id'] == task['project']), None)
        if task['project'] and (not project or project['cwd'] != saved['cwd']):
            changed.append('cwd')
        return changed

    def runtime_details(self, task_id, job_id=None):
        task = self.task(task_id)
        self.require_role(task)
        result = self.session(task,inspect_only=True).runtime_details(job_id)
        if task['completion']:
            result['configuration']['state']='dormant'
        result.update(taskId=task_id, creationSettings=json.loads(task['settings']),
                      templateDifferences=self.template_differences(task))
        return result

    def require_role(self, task):
        if self.role_for_task(task) != role_of(self.secretary):
            raise PermissionError('请回到负责秘书查看原事项')

    def list(self, *, open_only=False, provider=None, all_roles=False):
        condition = ' WHERE c.receipt IS NULL' if open_only else ''
        with self.db() as db:
            tasks = [dict(row) for row in db.execute(task_lifecycle.TASKS+condition+' ORDER BY t.rowid DESC')]
        if not all_roles:
            tasks = [t for t in tasks if self.role_for_task(t) == role_of(self.secretary)]
        if provider:
            default = self.secretary.conversations.primary_key
            tasks = [t for t in tasks if (json.loads(t['settings']).get('_provider') or default)==provider]
        return [self.for_task(task).snapshot(task, read_only=True) for task in tasks]

    def start(self):
        # 即使最近一轮已经完成，也要恢复未确认的原会话。已有请求不再次提交。
        with self.db() as db:
            tasks = [dict(row) for row in db.execute(task_lifecycle.TASKS+' WHERE c.receipt IS NULL ORDER BY t.rowid')]
        for task in tasks:
            try:
                self.for_task(task).session(task)
            except task_lifecycle.ProjectOverlap as exc:
                # 迁入位置可能正好位于原项目下。保留项目占用和队列，只展示历史，不启动助手。
                self.blocked_projects[task['id']] = str(exc)
        journal = getattr(self.config,'journal',None)
        if journal:
            with journal.db() as db:
                rows = db.execute("SELECT id FROM inbox WHERE type='agent.report' AND state IN ('failed','pending','queued','unmatched')").fetchall()
            with self.db() as db:
                acknowledged = {r[0] for r in db.execute('SELECT id FROM report_receipts')}
            for row in rows:
                if row[0] not in acknowledged:
                    try:
                        self.recover_report(row[0])
                    except (ValueError, RuntimeError, task_lifecycle.ProjectOverlap):
                        continue

    def recover_report(self, ident):
        # 只恢复有明确发布凭据的回报。跨库中断时可以补齐回执，不重复投递。
        with self.lock, self.db() as db:
            if db.execute('SELECT 1 FROM report_receipts WHERE id=?',(ident,)).fetchone():
                return
            with self.config.journal.db() as journal:
                row = journal.execute("SELECT * FROM inbox JOIN reports USING(id) WHERE id=? AND type='agent.report'",(ident,)).fetchone()
            if not row:
                raise ValueError('回报记录不存在')
            task = self.task(row['task'])
            manager = self.for_task(task)
            if not manager.report_belongs(task, ident):
                raise ValueError('回报与原秘书或收件会话不匹配')
            if row['state'] in ('queued','unmatched'):
                receipt = dict(reportId=ident,targetThreadId=task['caller_thread_id'],published=True,
                               status=row['state'],matchedSubscriptions=json.loads(row['matches']),deduplicated=True)
            elif row['state'] in ('pending','failed'):
                receipt = manager.publish_report(Event(**json.loads(row['payload'])), task)
            else:
                raise ValueError('无法恢复此回报')
            db.execute('INSERT INTO report_receipts VALUES (?,?,?)',
                       (ident,row['fingerprint'],json.dumps(receipt)))

    def report_belongs(self, task, ident):
        if 'team' not in self.config.read():
            return True
        journal = self.config.journal
        target = task['caller_id']
        if target == 'secretary':
            target = getattr(self.secretary, 'target', 'secretary')
        try:
            return (journal.role_for(ident) == self.role_for_task(task) == role_of(self.secretary)
                    and journal.target_for(ident) == target)
        except ValueError:
            return False

    def close(self):
        with self.lock:
            self.stopping.set()
            sessions=list(self.sessions.values())
        for session in sessions:
            session.close()
