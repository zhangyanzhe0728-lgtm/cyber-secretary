"""仅限本机工作台使用的连接检测。模型、工具与事件不能发起或保存连接。"""
from collections import deque
from dataclasses import dataclass, field
import re
import secrets
import threading
import time

from configuration import ConfigurationConflict
from .agent_cli import ConnectionIssue
from .model_api import ModelAccess, adapter
from .model_protocol import Completion, probe
from .model_store import Endpoint, ModelStore, PRESETS, check_limit, check_secret


@dataclass(repr=False)
class Attempt:
    selection: str
    endpoint: Endpoint
    secret: str
    limit: int
    previous: int
    replace: str
    version: int | None
    cancel: threading.Event = field(default_factory=threading.Event)
    ticket: str = ''
    text_only: bool = True
    expires: float = 0
    timer: threading.Timer | None = None

    def stop(self):
        self.cancel.set()
        if self.timer:
            self.timer.cancel()


class ModelConnections:
    """检测不改选择和自动任务。只凭同一页面一次性确认票据保存已验证的参数。"""
    def __init__(self, hub, store=None):
        self.hub = hub
        self.store = store if store is not None else ModelStore(hub.config.path.with_suffix('.models.sqlite3'))
        self.lock = threading.RLock()
        self.pending = {}
        self.cancelled = deque(maxlen=128)  # 关闭请求可能先于对应的检测抵达。只保留随机标识。
        self.closed = False

    def snapshot(self):
        usage, states = self.store.snapshot()
        return usage, {key: ModelAccess.describe(state) for key, state in states.items()}

    def registered(self):
        return [adapter(self.store, key, endpoint) for key, endpoint in self.store.profiles().items()]

    def close(self):
        with self.lock:
            self.closed = True
            for item in self.pending.values():
                item.stop()
            self.pending.clear()

    def _cancel(self, ident, expected=None):
        with self.lock:
            if expected is None:
                self.cancelled.append(ident)
            item = self.pending.get(ident)
            if item and (not expected or expected == item.ticket):
                item.stop()
                del self.pending[ident]

    def _original(self, key, version):
        engine = self.hub.providers.get(key) if isinstance(key, str) else None
        if not engine or getattr(engine, 'store', None) is not self.store:
            raise ValueError('请核对模型连接')
        current = engine.status()['version']
        if str(current) != version:
            raise ConfigurationConflict('连接已变化，请重新核对')
        return engine, current

    def _test(self, ident, data):
        self.hub.check_selection(data['selection'])
        endpoint = Endpoint(data['service'], data['base'], data['model'])
        secret = check_secret(data['secret'])
        if secret in endpoint.base or secret in endpoint.model:
            raise ValueError('请勿在服务地址或模型名称中填写密钥')
        previous, limit = check_limit(data['previous']), check_limit(data['limit'])
        replace = data['replace']
        item = Attempt(data['selection'], endpoint, secret, limit, previous, replace, None)
        with self.lock:
            if ident in self.cancelled:
                raise ValueError('检测已取消')
            if self.closed or ident in self.pending or len(self.pending) >= 4:
                raise ConfigurationConflict('还有连接未确认，请关闭原窗口或稍后重试')
            self.pending[ident] = item
        try:
            if replace != '':
                engine, item.version = self._original(replace, data['version'])
                if engine.endpoint != endpoint:
                    raise ValueError('更新密钥时不能更换服务或模型')
            elif data['version'] != '':
                raise ValueError('请核对连接版本')
            usage = self.store.usage()
            if usage['limit'] != previous:
                raise ConfigurationConflict('每日上限已变化，请刷新后重试')
            if min(usage['limit'], limit) - usage['used'] < 3:
                raise ConnectionIssue('modelLimit')
            self.store.check_capacity(replace)
            self.hub.check_selection(item.selection)
            if item.cancel.is_set():
                raise ValueError('检测已取消')
            client = Completion(endpoint, secret, item.cancel, time.monotonic() + 90,
                                lambda: self.store.reserve(cap=limit))
            item.text_only = not probe(client)
            usage = self.store.usage()
            self.hub.check_selection(item.selection)
            if replace:
                self._original(replace, data['version'])
            with self.lock:
                if item.cancel.is_set() or self.closed:
                    raise ValueError('检测已取消')
                if replace and engine.text_only != item.text_only:
                    raise ValueError('工具能力与原连接不符，请核对密钥或新增连接')
                item.ticket = secrets.token_hex(24)
                item.expires = time.monotonic() + 180
                item.timer = expiry = threading.Timer(180, self._cancel, args=(ident, item.ticket))
                expiry.daemon = True
                expiry.start()
                return dict(ticket=item.ticket, textOnly=item.text_only, usage=usage)
        except Exception:
            with self.lock:
                if self.pending.get(ident) is item:
                    self.pending.pop(ident).stop()
            raise

    def _save(self, ident, data):
        with self.lock:
            item = self.pending.get(ident)
            if (not item or not item.ticket or data['ticket'] != item.ticket
                    or item.selection != data['selection'] or time.monotonic() >= item.expires):
                raise ConfigurationConflict('本次检测已失效，请重新检测')
            self.pending.pop(ident)
            item.stop()
        hub = self.hub
        if not hub.check_lock.acquire(blocking=False):
            raise ConfigurationConflict('正在切换助手，请稍后重新检测')
        try:
            with hub.lock:
                hub.check_selection(item.selection)
                if not item.replace and any(getattr(p, 'endpoint', None) == item.endpoint and
                                            p.text_only == item.text_only for p in hub.providers.values()):
                    raise ValueError('已保存该模型，请在秘书配置中选择原连接更新密钥')
            # 系统钥匙串可能需要本机交互，不占用事件和会话锁。
            key = self.store.save(item.endpoint, item.secret, item.text_only, item.limit, item.previous,
                                  replace=item.replace, version=item.version)
            with hub.lock:
                if not item.replace:
                    hub.add_assistant(adapter(self.store, key, item.endpoint))
                hub.check_selection(item.selection)
                hub.select(key)
                return hub.describe()
        finally:
            hub.check_lock.release()

    def handle(self, data):
        action = data.get('action')
        if self.closed:
            raise ValueError('工作台正在关闭')
        if action == 'info' and set(data) == {'action'}:
            return dict(presets=PRESETS, usage=self.store.usage())
        if action == 'limit' and set(data) == {'action', 'limit', 'previous'}:
            return dict(usage=self.store.set_limit(data['limit'], data['previous']))
        if action == 'forget' and set(data) == {'action', 'provider', 'version'}:
            engine, version = self._original(data['provider'], data['version'])
            self.store.unavailable(engine.key, version, forget=engine.endpoint)
            return {'ok': True}
        ident = data.get('id')
        if isinstance(ident, str) and re.fullmatch('[0-9a-f]{32}', ident):
            if action == 'cancel' and set(data) == {'action', 'id'}:
                self._cancel(ident)
                return {'ok': True}
            if action == 'test' and set(data) == {'action', 'id', 'selection', 'service', 'base', 'model',
                                                  'secret', 'limit', 'previous', 'replace', 'version'}:
                try:
                    return self._test(ident, data)
                except ConnectionIssue as exc:
                    if exc.phase == 'keyRequired':
                        raise ValueError('服务拒绝了 API Key，请核对密钥、地域和模型权限') from None
                    raise
            if action == 'save' and set(data) == {'action', 'id', 'selection', 'ticket'}:
                try:
                    return self._save(ident, data)
                except ConnectionIssue:
                    raise ValueError('系统凭据库不可用，请检查 Windows 凭据管理器或 macOS 钥匙串后重新检测') from None
        raise ValueError('模型连接操作无效')
