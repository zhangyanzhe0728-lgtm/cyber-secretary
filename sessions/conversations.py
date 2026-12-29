"""工作台会话选择。聊天选择与自动任务相互独立。回报与重投始终保留原目标。"""
from collections import OrderedDict
from contextvars import ContextVar
import re
import secrets
import threading

from configuration import ConfigurationConflict
from events.impl.chat import CHAT_SUBSCRIPTION
from .agent_cli import Assistant, TextAssistant, ToolAssistant
from .model_setup import ModelConnections
from .queues import open_queue
from .roles import DEFAULT, profile, profiles, target_role, target_provider


browser_tab = ContextVar('secretary_browser_tab', default=None)


class Conversations:
    """每个连接有自己的持久队列。连接偏好独立于业务配置版本，切换不使已有方案失效。"""

    def __init__(self, config, engines: list[Assistant], *, root=None, role_id=DEFAULT, proposed=None):
        self.config = config
        self.lock = config.journal.lock
        self.root = root or self
        self.role_id = role_id
        self.check_lock = root.check_lock if root else threading.Lock()
        self.models = ModelConnections(self, root.models.store if root else None)
        doc = proposed if proposed is not None else self.config.read()
        self.protect_history = 'team' in doc
        if root is None:
            self.roles = {DEFAULT: self}
        self.services = None
        self.started = False
        self.providers = {}
        engines = list(engines) + ([] if root else self.models.registered())
        for engine in engines:
            if (not re.fullmatch('[a-z][a-z0-9_-]{0,39}', engine.key) or engine.key in self.providers
                    or engine.text_only != isinstance(engine, TextAssistant)):
                raise ValueError('对话助手的标识或能力声明无效')
            self.providers[engine.key] = engine
        primary_keys = [e.key for e in engines if e.primary_queue and not e.text_only]
        if len(primary_keys) != 1:
            raise ValueError('工作台需要且仅允许一个使用原始队列的助手')
        self.primary_key = primary_keys[0]
        self.primary = primary = open_queue(self, self.providers[self.primary_key], fresh=proposed is not None)
        self.sessions = {self.primary_key: primary}
        self.text = {}
        if proposed is None and (root or self.protect_history):
            self._register(primary)
        for engine in engines:
            if engine is not self.providers[self.primary_key]:
                session = self._prepare(engine, fresh=proposed is not None)
                self._attach(engine, session, publish=proposed is None)
        self._initial_revision = self._initial = None
        self._tabs = OrderedDict()
        self._tab_lock = threading.Lock()
        self._selection = primary.meta('ownerSelection')
        self.automatic = False
        if not self.selection:
            # 启动服务不连接模型。本人打开页面并完成检测后才依据登录方式与额度推荐。
            # 命令行可在首次打开页面前配置执行助手。没有旧会话时从已配置的助手开始。
            self.selection = self.primary_key
            if (root or doc.get('automationProvider')) and not primary.thread_id:
                with primary.db() as db:
                    if not db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone():
                        self.selection = self.processor(doc).provider
            self.automatic = self.initial_processor(doc)
            if self.automatic and not self.providers[self.primary_key].installed():
                installed = [key for key in self.providers if key != self.primary_key and self.providers[key].installed()]
                if len(installed) == 1:
                    self.selection = installed[0]
            if root:
                self.selection = primary.meta('ownerSelection', self.selection + ':' + secrets.token_hex(12))
        if not root:
            config.journal.automatic_target = lambda doc: self.processor(doc).target
            config.journal.role_target = lambda doc, rid: self.for_role(rid).processor(doc).target
            for item in profiles(doc)[1:]:
                rid = item['id']
                self.roles[rid] = Conversations(config, engines, root=self, role_id=rid)
            for engine in engines:
                if getattr(engine, 'store', None) is self.models.store:
                    self.models.store.queue_ready(engine.key)

    def for_role(self, role_id):
        if not isinstance(role_id, str) or role_id not in self.root.roles:
            raise ConfigurationConflict('该秘书不可用，请刷新工作台')
        return self.root.roles[role_id]

    def all_sessions(self):
        return tuple(session for hub in self.root.roles.values() for session in hub.sessions.values())

    def _register(self, session):
        if session.provider not in self.text:
            self.config.journal.secretary_targets.add(session.target)
        self.config.journal.destinations[session.target] = session.enqueue

    def _publish_role(self, child):
        self.roles = {**self.roles, child.role_id: child}
        for session in child.sessions.values():
            child._register(session)
        self._register(self.primary)
        self.protect_history = True

    def create_role(self, rid, doc):
        """先建独立空队列。配置持久化前不接任务，失败的目录不能复用于别的身份。"""
        root = self.root
        with root.lock:
            if rid in root.roles:
                raise ConfigurationConflict('秘书已存在，请刷新工作台')
            child = Conversations(self.config, root.providers.values(), root=root, role_id=rid, proposed=doc)
            gate = threading.Event()
            # 在同一把投递锁内确认新角色已建好的工具队列。配置校验需要它们，
            # 实际的投递入口只在保存分工后注册，失败时不保留任何候选。
            targets = {s.target for k, s in child.sessions.items() if k not in child.text}
            try:
                if root.services:
                    child.bind(*root.services)
                if root.started:
                    for session in child.sessions.values():
                        session.startup_gate = gate
                    child.start()
                self.config.journal.secretary_targets.update(targets)
                self.config.save(doc, team_change=True)
            except Exception:
                if self.config._pending_version is not None:
                    root._publish_role(child)
                    gate.set()
                else:
                    self.config.journal.secretary_targets.difference_update(targets)
                    for session in child.sessions.values():
                        session.stopping.set()
                    gate.set()
                    child.close()
                raise
            root._publish_role(child)
            gate.set()
            return child

    def _prepare(self, engine, fresh=False):
        session = open_queue(self, engine, fresh=fresh)
        try:
            if self.services and isinstance(engine, ToolAssistant):
                agents, messenger = self.services
                session.agent_manager = agents.for_secretary(session)
                session.bind(session.agent_manager, messenger)
            if self.started:
                session.start()
            return session
        except Exception:
            session.close()
            raise

    def _attach(self, engine, session, *, publish=True):
        key = engine.key
        # 使用新映射发布，会话历史、回报和审批查询可以继续遍历原快照。
        self.sessions = {**self.sessions, key: session}
        if engine.text_only:
            self.text = {**self.text, key: session}
        if publish:
            self._register(session)

    def add_assistant(self, engine):
        """只允许本机装配层在投递锁内注册，连接标识和原队列不可复用。"""
        if (engine.key in self.providers or engine.primary_queue or
                not re.fullmatch('[a-z][a-z0-9_-]{0,39}', engine.key)
                or engine.text_only != isinstance(engine, TextAssistant)):
            raise ValueError('助手标识或能力声明无效')
        with self.lock:
            prepared = []
            try:
                for hub in self.root.roles.values():
                    prepared.append((hub, hub._prepare(engine)))
                if getattr(engine, 'store', None) is self.models.store:
                    self.models.store.queue_ready(engine.key)
            except Exception:
                for _, session in prepared:
                    session.close()
                raise
            # 任意一个角色未就绪时都不能选择该连接或把订阅交给它。
            for hub, session in prepared:
                hub._attach(engine, session)
                hub.providers = {**hub.providers, engine.key: engine}

    def bind(self, agents, messenger):
        self.services = agents, messenger
        agents.messenger = messenger
        if self is not self.root:
            self.primary.agent_bridge = dict(url=agents.bridge_url, token=secrets.token_urlsafe(32))
        for key, session in self.sessions.items():
            session.agent_manager = agents.for_secretary(session)
            if isinstance(self.providers[key], ToolAssistant):
                session.bind(session.agent_manager, messenger)
        if self is self.root:
            for child in self.roles.values():
                if child is not self:
                    child.bind(agents, messenger)

    def initial_processor(self, doc=None):
        """仅全新工作台允许首次发消息时自动绑定执行助手，旧版停用不等于从未启用。"""
        doc = doc or self.config.read()
        if ('team' in doc or 'automationProvider' in doc or doc['secretary']['enabled'] or self.primary.thread_id
                or any(s['id'] != CHAT_SUBSCRIPTION['id'] for s in doc['subscriptions'])):
            return False
        if self._initial_revision != doc['revision']:
            with self.primary.db() as db, self.config.journal.db() as journal:
                used = db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone()
                enabled = journal.execute("""SELECT 1 FROM versions
                    WHERE json_extract(document,'$.secretary.enabled')=1
                       OR json_extract(document,'$.automationProvider') IS NOT NULL LIMIT 1""").fetchone()
            self._initial = not (used or enabled)
            self._initial_revision = doc['revision']
        return self._initial

    def processor(self, doc=None):
        """旧配置沿用原队列，只有本人明确改变配置后才切换。"""
        doc = doc or self.config.read()
        key = (profile(doc, self.role_id)['automationProvider'] if 'team' in doc
               else doc.get('automationProvider', self.primary_key))
        if key not in self.providers or self.providers[key].text_only:
            raise ConfigurationConflict('原任务助手不可用，请核对秘书配置')
        return self.sessions[key]

    def for_thread(self, thread):
        if thread:
            for key, session in self.sessions.items():
                if not self.providers[key].text_only and session.thread_id == thread:
                    return session
        raise ConfigurationConflict('原会话已变化，请刷新后核对')

    def backlog(self, *, active_only=False):
        counts = {}
        where = "WHERE status IN ('pending','running','uncertain')" if active_only else ''
        for key, session in self.sessions.items():
            if not self.providers[key].text_only:
                with session.db() as db:
                    for state, count in db.execute(f'SELECT status,count(*) FROM jobs {where} GROUP BY status'):
                        counts[state] = counts.get(state, 0) + count
        return counts

    def has_unfinished_work(self):
        """首条消息只能直接开启没有积压的整个工作台，不能顺带唤醒其他秘书。"""
        for hub in self.root.roles.values():
            for key, session in hub.sessions.items():
                if hub.providers[key].text_only:
                    continue
                with session.db() as db:
                    if db.execute("SELECT 1 FROM jobs WHERE status IN ('pending','running','uncertain') LIMIT 1").fetchone():
                        return True
        if self.root.services:
            manager = self.root.services[0]
            from .task_lifecycle import TASKS
            with manager.db() as db:
                if db.execute(TASKS + ' WHERE c.receipt IS NULL LIMIT 1').fetchone():
                    return True
        with self.config.journal.db() as db:
            return bool(db.execute("SELECT 1 FROM inbox WHERE state IN ('pending','paused') LIMIT 1").fetchone())

    @property
    def selection(self):
        # 工作台保存下次打开的偏好。已打开的标签页保留自己的选择与版本。
        tab = browser_tab.get()
        if not tab:
            return self._selection
        with self._tab_lock:
            # 单秘书仍跟随工作台选择，同时记住各页最后看到的助手。首次新增秘书
            # 会立即离开原会话，切回时不能从其他页面后来写入的偏好初始化。
            if len(self.root.roles) < 2:
                self._tabs[tab] = self._selection
            value = self._tabs.setdefault(tab, self._selection)
            self._tabs.move_to_end(tab)
            if len(self._tabs) > 256:
                self._tabs.popitem(last=False)
            return value

    @selection.setter
    def selection(self, value):
        tab = browser_tab.get()
        with self._tab_lock:
            self._selection = value
            if tab:
                self._tabs[tab] = value

    @property
    def key(self):
        return self.selection.split(':', 1)[0]

    def check_selection(self, selection):
        if selection != self.selection:
            raise ConfigurationConflict('对话助手已变化，消息没有发送。请核对当前会话。')

    def session(self, key):
        if not isinstance(key, str) or key not in self.sessions:
            raise ValueError('未注册的会话助手')
        return self.sessions[key]

    def remember(self):
        # 仅本人主动选择或确认发送才固定偏好。探测失败不能替换已有选择。
        if self.automatic or not self.primary.meta('ownerSelection'):
            self.primary.meta('ownerSelection', self.selection)
            self.automatic = False

    def current(self, selection):
        self.check_selection(selection)
        if self.key not in self.sessions:
            raise ConfigurationConflict('原助手不可用，请在秘书配置中重新选择')
        return self.sessions[self.key]

    def for_target(self, target, *, any_role=False):
        hub = self.for_role(target_role(target))
        if hub is not self and not any_role:
            raise ConfigurationConflict('请回到负责秘书的原会话操作')
        return hub.primary if target == 'secretary' else hub.session(target_provider(target))

    def for_job(self, ident, *, any_role=False):
        with self.config.journal.db() as db:
            row = db.execute('SELECT target FROM inbox WHERE id=?', (ident,)).fetchone()
        if row and row[0]:
            return self.for_target(row[0], any_role=any_role)
        if 'team' in self.config.read():
            raise ValueError('未找到原会话，不能切换负责人')
        return self.primary

    def start(self):
        for session in self.sessions.values():
            if session is not self.root.primary:
                session.start()
        if self is self.root:
            for child in self.roles.values():
                if child is not self:
                    child.start()
        self.started = True

    def close(self):
        if self is self.root:
            for child in self.roles.values():
                if child is not self:
                    child.close()
        self.models.close()
        self.started = False
        for session in self.sessions.values():
            if session is not self.root.primary:
                session.close()

    def _profiles(self, states):
        entries = []
        for key, engine in self.providers.items():
            details = engine.profile()
            if details:
                session = self.session(key)
                details.update(states.get(key) or session.first_use.handle({'action': 'status'}))
                if details.get('disconnected'):
                    details['historyRevision'] = session.history_revision
            entries.append(dict(id=key, name=engine.label, shortName=engine.short_label or engine.label,
                                textOnly=engine.text_only, nativeThreads=engine.native_threads,
                                installUrl=engine.install_url, loginHint=getattr(engine, 'login_hint', ''),
                                managed=bool(engine.installer), **details))
        return entries

    def describe(self):
        usage, states = self.models.snapshot()
        entries = []
        for entry in self._profiles(states):
            key = entry['id']
            engine = self.providers[key]
            if 'phase' in entry:
                entries.append(entry)
                continue
            state = self.session(key).first_use.handle({'action': 'status'})
            if state['phase'] == 'idle':
                state['phase'] = engine.phase()
            entry.update(state)
            entries.append(entry)
        return dict(selection=self.selection, current=self.key, automatic=self.automatic, providers=entries,
                    automationProvider=self.processor().provider, initialProcessor=self.initial_processor(),
                    modelUsage=usage)

    def _recommend(self):
        if not self.automatic or self.check_lock.locked():
            return
        doc = self.config.read()
        if not self.initial_processor(doc):
            return
        def rank(item):
            if item.get('quota') == 'limited' or item['phase'] not in ('ready', 'chatgpt', 'apiKey', 'provider'):
                return 0
            return 2 if item.get('quota') == 'available' else 1
        entries = self.describe()['providers']
        best = max(entries, key=lambda item: (rank(item), item['id'] == self.primary_key))
        if rank(best) and best['id'] != self.key:
            self.selection = best['id'] + ':' + secrets.token_hex(12)

    def select(self, key):
        if self.key != key:
            self.selection = self.primary.meta('ownerSelection', key + ':' + secrets.token_hex(12))
        self.remember()

    def configure(self, data):
        action = data.get('action')
        if action == 'list' and set(data) == {'op', 'action'}:
            with self.lock:
                return self.describe()
        if action == 'recommend' and set(data) == {'op', 'action', 'selection'}:
            with self.lock:
                self.check_selection(data['selection'])
                self._recommend()
                return self.describe()
        key = data.get('provider')
        fields = {'op','action','provider','selection'}
        if action == 'select' and isinstance(key, str) and key in self.sessions and key != self.primary_key and isinstance(data.get('verified'), str):
            fields.add('verified')
        if (action not in ('check', 'select', 'review') or set(data) != fields
                or not isinstance(key, str) or key not in self.providers):
            raise ValueError('连接操作无效')
        with self.lock:
            self.check_selection(data['selection'])
        if not self.check_lock.acquire(blocking=False):
            raise ConfigurationConflict('正在检查连接，请稍后再试')
        try:
            # 独立进程握手不持有任何任务锁。选择时重新核对，未登录不改变偏好。
            engine = self.providers[key]
            session = self.session(key)
            if 'verified' in data:
                if not engine.installed() or not session.first_use.consume_check(data['verified']):
                    return {'recheck': True}
            elif action == 'check' or action == 'select' and not engine.native_threads:
                session.first_use.check_now()
            with self.lock:
                self.check_selection(data['selection'])
                phase = session.first_use.handle({'action': 'status'})['phase']
                if action == 'review' and engine.text_only:
                    # 离线也能查看原队列并核对旧回执。新消息仍受连接状态约束。
                    with session.db() as db:
                        if not db.execute("SELECT 1 FROM jobs WHERE status IN ('failed','uncertain') LIMIT 1").fetchone():
                            raise ConfigurationConflict('该助手已没有需要核对的结果，请刷新')
                if action == 'review' or action == 'select' and (engine.native_threads or phase == 'ready'):
                    self.select(key)
                return self.describe()
        finally:
            self.check_lock.release()

    def snapshot(self):
        with self.lock:
            if self.key not in self.providers:
                # 保留旧偏好，仍可看到并重新选择当前版本注册的助手。
                session = self.primary
            else:
                session = self.current(self.selection)
            state = session.snapshot()
            engine = self.providers.get(self.key, self.providers[self.primary_key])
            if not engine.text_only:
                state['setupReview'] = self.config.setup.visible(session)
            # 不把其他会话的问题、审批正文或回报交给新会话。
            waiting = []
            pending = self.config.setup.pending_threads()
            for key, other in self.sessions.items():
                if other is session or self.providers[key].text_only:
                    continue
                review = self.config.setup.visible(other) if other.thread_id in pending else None
                if other.requests or review and review['state'] in ('ready', 'recheck'):
                    waiting.append(key)
            usage, states = self.models.snapshot()
            state['disconnected'] = [
                dict(status, id=key) for key, other in self.sessions.items()
                if not self.providers[key].native_threads
                and (status := states.get(key) or other.first_use.handle({'action': 'status'})).get('disconnected')]
            state['primaryWaiting'] = self.primary_key in waiting
            state['waitingProviders'] = waiting
            state['runs'] = [dict(run, provider=k, name=e.label) for k, e in self.providers.items()
                             if (run := self.session(k).running_job())]
            state['conversation'] = dict(selection=self.selection, provider=self.key,
                                         name=engine.label, textOnly=engine.text_only, automatic=self.automatic,
                                         nativeThreads=engine.native_threads, automationProvider=self.processor().provider,
                                         primaryThreadId=self.primary.thread_id, initialProcessor=self.initial_processor(),
                                         providers=self._profiles(states), modelUsage=usage)
            return state
