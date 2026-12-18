"""工作台本人首次使用 Codex。只检查接入和登录，不创建会话或投递事件。"""
from contextlib import contextmanager
import queue
import secrets
import threading
import time
from urllib.parse import urlsplit
import webbrowser

from vendor import codex as distribution


READY = ('chatgpt', 'apiKey', 'provider')
LOGIN_SECONDS = 300
NEXT_ACTION = {'missing':'install', 'installFailed':'install', 'login':'login',
               'timeout':'login', 'loginFailed':'login'}


def account_mode(result, provider):
    """只返回连接方式。不能把未知状态推断成需要覆盖本机登录。"""
    account = result.get('account')
    kind = account.get('type') if isinstance(account, dict) else None
    if provider and provider != 'openai':
        # 工作台的显式 thread/modelProvider 可不同于 app-server 的默认服务。
        return 'provider'
    if kind in ('chatgpt', 'apiKey'):
        return kind
    if result.get('requiresOpenaiAuth') is False and not provider:
        return 'provider'
    if account is None and 'account' in result and (result.get('requiresOpenaiAuth') is True or provider == 'openai'):
        return 'login'
    raise ValueError('无法判断当前登录方式')


def _open(url):
    # 只在本机打开原生进程给出的官方地址，不把授权链接、回调或账号发给页面。
    target = urlsplit(url)
    if target.scheme != 'https' or target.netloc not in ('auth.openai.com', 'chatgpt.com'):
        raise ValueError('登录地址不受支持')
    return webbrowser.open(url, new=2)


def verify_mode(mode, expected):
    if mode not in READY:
        raise ValueError('请先登录 Codex，再确认发送')
    if mode != expected:
        raise ValueError('Codex 连接方式已变化，未向模型发送。请核对新方式后作为新消息发送。重试原消息只使用原方式。')


def needs_confirmation(thread_id, statuses, review, pending_mode):
    waiting = any(status in statuses for status in ('pending', 'running', 'uncertain'))
    return bool(review or (not thread_id or pending_mode) and not waiting)


class CancellationUnknown(Exception):
    pass


class FirstUse:
    def __init__(self, client):
        self.client = client
        self.client.login_completed = self.completed
        self.connection = threading.Lock()
        self.lock = threading.Lock()
        self.worker = None
        self.offered = self.deferred = None
        self.cancel = threading.Event()
        self.reopen = threading.Event()
        self.results = None
        self.state = {'phase': 'idle', 'attempt': ''}

    @contextmanager
    def _probe(self, *, wait=True):
        # 原生进程会缓存账号。每次单独探测并关闭，不能断开工作会话或取走它的通知。
        if not self.connection.acquire(blocking=wait):
            raise ValueError('正在检测 Codex')
        try:
            try:
                yield
            finally:
                self.client.disconnect()
        finally:
            self.connection.release()

    def _account(self):
        self.client.connect(timeout=15)
        provider = self.client.config.read()['secretary']['modelProvider']
        result = self.client.rpc('account/read', {'refreshToken': False}, timeout=10)
        return account_mode(result, provider)

    def require_ready(self, expected):
        """在配置锁之外再次核对，避免在不同计费方式下发送。"""
        with self.lock:
            if self.worker:
                raise ValueError('正在准备 Codex，请完成设置后再发送')
        try:
            with self._probe(wait=False):
                mode = self._account()
        except Exception:
            raise ValueError('无法核实 Codex 登录状态，请重新检测') from None
        verify_mode(mode, expected)

    def handle(self, data):
        action = data.get('action')
        if action in ('status', 'check'):
            if set(data) != {'action'}:
                raise ValueError('检测请求无效')
        elif action not in ('login', 'install', 'cancel', 'reopen') or set(data) != {'action', 'attempt'}:
            raise ValueError('不支持的接入操作')
        with self.lock:
            if self.client.stopping.is_set():
                raise ValueError('服务正在停止')
            if action == 'status' or data.get('attempt', self.state['attempt']) != self.state['attempt']:
                return self.state.copy()
            phase = self.state['phase']
            if self.worker:
                if action == 'cancel':
                    self.cancel.set()
                    self.state['phase'] = 'cancelling'
                elif action == 'reopen' and phase == 'authorizing':
                    self.reopen.set()
                elif action == self.offered:
                    # 另一页正在自动检测。保留原页面的一次点击，检测结果仍然适用才执行。
                    self.deferred = action
                return self.state.copy()
            if action in ('cancel', 'reopen'):
                return self.state.copy()
            if action != 'check' and action != NEXT_ACTION.get(phase):
                raise ValueError('请先重新检测 Codex')
            self._start(action)
            return self.state.copy()

    def _start(self, action):
        self.cancel.clear()
        self.reopen.clear()
        self.deferred = None
        self.offered = NEXT_ACTION.get(self.state['phase']) if action == 'check' else None
        attempt = self.state['attempt'] if action == 'check' else ''
        self.state = {'phase': 'checking', 'attempt': attempt or secrets.token_hex(12)}
        self.worker = threading.Thread(target=self._run, args=(action,), daemon=True)
        self.worker.start()

    def _update(self, **changes):
        with self.lock:
            if self.cancel.is_set() or self.client.stopping.is_set():
                raise InterruptedError()
            if 'phase' in changes:
                self.state = {'attempt': self.state['attempt']}
            self.state.update(changes)

    def _run(self, action):
        phase = 'checkFailed'
        failure = 'checkFailed'
        try:
            with self._probe():
                try:
                    phase = self._account()
                except distribution.MissingCLI:
                    if not distribution.current_package():
                        phase = 'unsupported'
                    elif action != 'install':
                        phase = 'missing'
                    else:
                        failure = 'installFailed'
                        self._update(phase='installing', progress=0)
                        distribution.install(self.cancel, lambda n: self._update(progress=n))
                        failure = 'checkFailed'
                        self._update(phase='checking')
                        phase = self._account()
                if phase == 'login' and action in ('install', 'login'):
                    failure = 'loginFailed'
                    phase = self._login()
        except CancellationUnknown:
            phase = 'cancelUnknown'
        except Exception:
            # 原生错误可能携带本机路径、授权地址等内容。页面只看对应阶段。
            phase = failure
        finally:
            with self.lock:
                if self.cancel.is_set() and phase not in (*READY, 'cancelUnknown'):
                    phase = 'cancelled'
                self.state = {'phase': phase, 'attempt': self.state['attempt']}
                self.worker = None
                if self.deferred and NEXT_ACTION.get(phase) == self.deferred and not self.client.stopping.is_set():
                    self._start(self.deferred)

    def completed(self, process, params):
        with self.lock:
            if self.results is not None and process is self.client.process:
                self.results.put((params.get('loginId'), params.get('success') is True))

    def _login(self):
        self._update(phase='checking')
        process = self.client.process
        results = queue.Queue()
        with self.lock:
            self.results = results
        login_id = None
        try:
            result = self.client.rpc('account/login/start', {'type': 'chatgpt'}, timeout=15)
            login_id = result.get('loginId')
            if not isinstance(login_id, str) or not login_id or result.get('type') != 'chatgpt':
                return 'loginFailed'
            deadline = time.monotonic() + LOGIN_SECONDS
            self.reopen.set()
            while time.monotonic() < deadline:
                if process is not self.client.process or process.poll() is not None:
                    return 'loginFailed'
                if self.cancel.is_set() or self.client.stopping.is_set():
                    return 'cancelled'
                if self.reopen.is_set():
                    self.reopen.clear()
                    opened = _open(result['authUrl'])
                    self._update(phase='authorizing', opened=bool(opened))
                try:
                    ident, success = results.get(timeout=0.25)
                except queue.Empty:
                    continue
                if ident != login_id:
                    continue
                login_id = None
                if success:
                    verified = self._account()
                    if verified in READY:
                        return verified
                return 'loginFailed'
            return 'timeout'
        finally:
            with self.lock:
                self.results = None
            if login_id:
                try:
                    if process is not self.client.process:
                        raise CancellationUnknown()
                    receipt = self.client.rpc('account/login/cancel', {'loginId': login_id}, timeout=3)
                    if receipt.get('status') != 'canceled':
                        raise CancellationUnknown()
                except Exception:
                    raise CancellationUnknown() from None

    def close(self):
        with self.lock:
            self.cancel.set()
            worker = self.worker
        if worker:
            worker.join(timeout=4)
