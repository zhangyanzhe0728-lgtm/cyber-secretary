"""工作台会话选择。聊天选择与自动任务相互独立。回报与重投始终保留原目标。"""
import re
import secrets
import threading

from configuration import ConfigurationConflict
from events.impl.chat import CHAT_SUBSCRIPTION
from .agent_cli import Assistant, TextAssistant, ToolAssistant
from .model_setup import ModelConnections


class Conversations:
    """每个连接有自己的持久队列。连接偏好独立于业务配置版本，切换不使已有方案失效。"""

    def __init__(self, config, engines: list[Assistant]):
        self.config = config
        self.lock = config.journal.lock
        self.check_lock = threading.Lock()
        self.models = ModelConnections(self)
        self.services = None
        self.started = False
        self.providers = {}
        engines = list(engines) + self.models.registered()
        for engine in engines:
            if (not re.fullmatch('[a-z][a-z0-9_-]{0,39}', engine.key) or engine.key in self.providers
                    or engine.text_only != isinstance(engine, TextAssistant)):
                raise ValueError('对话助手的标识或能力声明无效')
            self.providers[engine.key] = engine
        primary_keys = [e.key for e in engines if e.primary_queue and not e.text_only]
        if len(primary_keys) != 1:
            raise ValueError('工作台需要且仅允许一个使用原始队列的助手')
        self.primary_key = primary_keys[0]
        directory = config.path.parent
        self.primary = primary = self.providers[self.primary_key].open_session(config, directory)
        self.sessions = {self.primary_key: primary}
        self.text = {}
        primary.conversations = self
        primary.provider, primary.target = self.primary_key, 'secretary'
        for engine in engines:
            if engine is not self.providers[self.primary_key]:
                self._open(engine)
        config.journal.automatic_target = lambda doc: self.processor(doc).target
        self._initial_revision = self._initial = None
        self.selection = primary.meta('ownerSelection')
        self.automatic = False
        if not self.selection:
            # 启动服务不连接模型。本人打开页面并完成检测后才依据登录方式与额度推荐。
            doc = self.config.read()
            # 命令行可在首次打开页面前配置执行助手。没有旧会话时从已配置的助手开始。
            self.selection = self.primary_key
            if doc.get('automationProvider') and not primary.thread_id:
                with primary.db() as db:
                    if not db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone():
                        self.selection = self.processor(doc).provider
            self.automatic = self.initial_processor(doc)
            if self.automatic and not self.providers[self.primary_key].installed():
                installed = [key for key in self.providers if key != self.primary_key and self.providers[key].installed()]
                if len(installed) == 1:
                    self.selection = installed[0]

    def _open(self, engine):
        key = engine.key
        session = engine.open_session(self.config, self.config.path.parent / 'conversations' / key)
        if getattr(engine, 'store', None) is self.models.store:
            self.models.store.queue_ready(key)
        session.conversations = self
        session.provider, session.target = key, 'chat/' + key
        if self.services and isinstance(engine, ToolAssistant):
            agents, messenger = self.services
            session.bind(agents.for_secretary(session), messenger)
        if self.started:
            session.start()
        # 使用新映射发布，会话历史、回报和审批查询可以继续遍历原快照。
        self.sessions = {**self.sessions, key: session}
        if engine.text_only:
            self.text = {**self.text, key: session}
        else:
            self.config.journal.secretary_targets.add(session.target)
        self.config.journal.destinations[session.target] = session.enqueue

    def add_assistant(self, engine):
        """只允许本机装配层在投递锁内注册，连接标识和原队列不可复用。"""
        if (engine.key in self.providers or engine.primary_queue or
                not re.fullmatch('[a-z][a-z0-9_-]{0,39}', engine.key)
                or engine.text_only != isinstance(engine, TextAssistant)):
            raise ValueError('助手标识或能力声明无效')
        self._open(engine)
        self.providers = {**self.providers, engine.key: engine}

    def bind(self, agents, messenger):
        self.services = agents, messenger
        agents.messenger = messenger
        for key, session in self.sessions.items():
            if isinstance(self.providers[key], ToolAssistant):
                session.bind(agents.for_secretary(session), messenger)

    def initial_processor(self, doc=None):
        """仅全新工作台允许首次发消息时自动绑定执行助手，旧版停用不等于从未启用。"""
        doc = doc or self.config.read()
        if ('automationProvider' in doc or doc['secretary']['enabled'] or self.primary.thread_id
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
        key = (doc or self.config.read()).get('automationProvider', self.primary_key)
        if key not in self.providers or self.providers[key].text_only:
            raise ConfigurationConflict('原任务助手不可用，请核对秘书配置')
        return self.sessions[key]

    def for_thread(self, thread):
        if thread:
            for key, session in self.sessions.items():
                if not self.providers[key].text_only and session.thread_id == thread:
                    return session
        raise ConfigurationConflict('原会话已变化，请刷新后核对')

    def backlog(self):
        counts = {}
        for key, session in self.sessions.items():
            if not self.providers[key].text_only:
                with session.db() as db:
                    for state, count in db.execute('SELECT status,count(*) FROM jobs GROUP BY status'):
                        counts[state] = counts.get(state, 0) + count
        return counts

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

    def for_job(self, ident):
        with self.config.journal.db() as db:
            row = db.execute('SELECT target FROM inbox WHERE id=?', (ident,)).fetchone()
        if row and row[0] and row[0].startswith('chat/'):
            session = self.sessions.get(row[0][5:])
            if session is None:
                raise ValueError('原助手不可用，不能更换处理目标')
            return session
        return self.primary

    def start(self):
        for session in self.sessions.values():
            if session is not self.primary:
                session.start()
        self.started = True

    def close(self):
        self.models.close()
        self.started = False
        for session in self.sessions.values():
            if session is not self.primary:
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
