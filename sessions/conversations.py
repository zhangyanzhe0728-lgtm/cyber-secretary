"""工作台会话选择。只影响本人的新消息，订阅、回报与受托任务始终保留原目标。"""
import re
import secrets
import threading

from configuration import ConfigurationConflict
from events.impl.chat import has_active_automations
from .agent_cli import AgentCLI, TextCLI


class Conversations:
    """每个连接有自己的持久队列。连接偏好独立于业务配置版本，切换不使已有方案失效。"""

    def __init__(self, config, engines: list[AgentCLI]):
        self.config = config
        self.lock = config.journal.lock
        self.check_lock = threading.Lock()
        self.providers = {}
        for engine in engines:
            if (not re.fullmatch('[a-z][a-z0-9_-]{0,39}', engine.key) or engine.key in self.providers
                    or engine.text_only != isinstance(engine, TextCLI)):
                raise ValueError('对话助手的标识或能力声明无效')
            self.providers[engine.key] = engine
        primary_keys = [e.key for e in engines if not e.text_only]
        if len(primary_keys) != 1:
            raise ValueError('工作台需要且仅允许一个自动任务执行助手')
        self.primary_key = primary_keys[0]
        directory = config.path.parent
        self.primary = primary = self.providers[self.primary_key].open_session(config, directory)
        self.text = {}
        for key, engine in self.providers.items():
            if engine.text_only:
                session = engine.open_session(config, directory / 'conversations' / key)
                self.text[key] = session
                config.journal.destinations['chat/' + key] = session.enqueue
        self.selection = primary.meta('ownerSelection')
        self.automatic = False
        if not self.selection:
            # 启动服务不连接模型。本人打开页面并完成检测后才依据登录方式与额度推荐。
            doc = self.config.read()
            with primary.db() as db:
                existing = db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone()
            self.selection = self.primary_key
            self.automatic = (not primary.thread_id and not existing and not doc['secretary']['enabled']
                              and not has_active_automations(doc))
            if self.automatic and not self.providers[self.primary_key].installed():
                installed = [key for key in self.text if self.providers[key].installed()]
                if len(installed) == 1:
                    self.selection = installed[0]
        self.primary.conversations = self

    @property
    def key(self):
        return self.selection.split(':', 1)[0]

    def check_selection(self, selection):
        if selection != self.selection:
            raise ConfigurationConflict('对话助手已变化，消息没有发送。请核对当前会话。')

    def session(self, key):
        if key == self.primary_key:
            return self.primary
        if key not in self.text:
            raise ValueError('未注册的会话助手')
        return self.text[key]

    def remember(self):
        # 仅本人主动选择或确认发送才固定偏好。探测失败不能替换已有选择。
        if self.automatic:
            self.primary.meta('ownerSelection', self.selection)
            self.automatic = False

    def current(self, selection):
        self.check_selection(selection)
        if self.key == self.primary_key:
            return self.primary
        if self.key not in self.text:
            raise ConfigurationConflict('原助手不可用，请在秘书配置中重新选择')
        return self.text[self.key]

    def for_job(self, ident):
        with self.config.journal.db() as db:
            row = db.execute('SELECT target FROM inbox WHERE id=?', (ident,)).fetchone()
        if row and row[0] and row[0].startswith('chat/'):
            session = self.text.get(row[0][5:])
            if session is None:
                raise ValueError('原助手不可用，不能更换处理目标')
            return session
        return self.primary

    def start(self):
        for session in self.text.values():
            session.start()

    def close(self):
        for session in self.text.values():
            session.close()

    def _profiles(self):
        return [dict(id=key, name=engine.label, shortName=engine.short_label or engine.label,
                     textOnly=engine.text_only, installUrl=engine.install_url,
                     loginHint=getattr(engine, 'login_hint', ''), managed=bool(engine.installer))
                for key, engine in self.providers.items()]

    def describe(self):
        entries = []
        for entry in self._profiles():
            key = entry['id']
            engine = self.providers[key]
            state = self.session(key).first_use.handle({'action': 'status'})
            if state['phase'] == 'idle':
                state['phase'] = engine.phase()
            entry.update(state)
            entries.append(entry)
        return dict(selection=self.selection, current=self.key, automatic=self.automatic, providers=entries)

    def _recommend(self):
        if not self.automatic:
            return
        doc = self.config.read()
        if doc['secretary']['enabled'] or has_active_automations(doc) or self.primary.thread_id:
            return
        def rank(item):
            if item.get('quota') == 'limited' or item['phase'] not in ('ready', 'chatgpt', 'apiKey', 'provider'):
                return 0
            return 2 if item.get('quota') == 'available' else 1
        entries = self.describe()['providers']
        best = max(entries, key=lambda item: (rank(item), item['id'] == self.primary_key))
        if rank(best) and best['id'] != self.key:
            self.selection = best['id'] + ':' + secrets.token_hex(12)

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
        if action == 'select' and isinstance(key, str) and key in self.text and isinstance(data.get('verified'), str):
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
            elif action == 'check' or action == 'select' and engine.text_only:
                session.first_use.check_now()
            with self.lock:
                self.check_selection(data['selection'])
                phase = session.first_use.handle({'action': 'status'})['phase']
                if action == 'review' and engine.text_only:
                    # 离线也能查看原队列并核对旧回执。新消息仍受连接状态约束。
                    with session.db() as db:
                        if not db.execute("SELECT 1 FROM jobs WHERE status IN ('failed','uncertain') LIMIT 1").fetchone():
                            raise ConfigurationConflict('该助手已没有需要核对的结果，请刷新')
                if action == 'review' or action == 'select' and (not engine.text_only or phase == 'ready'):
                    if self.key != key:
                        self.selection = self.primary.meta('ownerSelection', key + ':' + secrets.token_hex(12))
                    self.remember()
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
            if session is self.primary:
                state['setupReview'] = self.config.setup.visible(session)
            else:
                # 不把原会话的问题、审批正文或回报交给新会话。
                review = self.config.setup.visible(self.primary)
                state['primaryWaiting'] = bool(self.primary.requests or review and review['state'] in ('ready', 'recheck'))
            engine = self.providers.get(self.key, self.providers[self.primary_key])
            state['runs'] = [dict(run, provider=k, name=e.label) for k, e in self.providers.items()
                             if (run := self.session(k).running_job())]
            state['conversation'] = dict(selection=self.selection, provider=self.key,
                                         name=engine.label, textOnly=engine.text_only, automatic=self.automatic,
                                         primaryThreadId=self.primary.thread_id,
                                         providers=self._profiles())
            return state
