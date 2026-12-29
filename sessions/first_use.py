"""工作台本人首次使用 Codex。只检查接入和登录，不创建会话或投递事件。"""
from contextlib import contextmanager
import hashlib
import json
import queue
import threading
import time
from urllib.parse import urlsplit
import webbrowser

from vendor import codex as distribution
from .access import CancellationUnknown, SetupAttempt


READY = ('chatgpt', 'apiKey', 'provider')
LOGIN_SECONDS = 300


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


# 只向工作台返回已识别的套餐及粗粒度状态。无额度凭据时不推断可用或付费。
PLANS = {'free': 'Free', 'go': 'Go', 'plus': 'Plus', 'pro': 'Pro', 'prolite': 'Pro Lite',
         'team': 'Team', 'business': 'Business', 'enterprise': 'Enterprise', 'edu': 'Edu',
         'businessusagebased': 'Business', 'enterpriseusagebased': 'Enterprise'}


def account_details(account, limits):
    def plan(value):
        return PLANS.get(value.lower().replace('_', '')) if isinstance(value, str) else None

    buckets = limits.get('rateLimitsByLimitId')
    bucket = buckets.get('codex') if isinstance(buckets, dict) else None
    if not isinstance(bucket, dict):
        bucket = limits.get('rateLimits')
        if not isinstance(bucket, dict) or bucket.get('limitId') not in (None, 'codex'):
            bucket = {}
    label = plan(account.get('planType')) or plan(bucket.get('planType'))
    result = {'plan': label} if label else {}
    windows = [w for w in (bucket.get('primary'), bucket.get('secondary'))
               if isinstance(w, dict) and type(w.get('usedPercent')) in (int, float)
               and w['usedPercent'] >= 0 and (not w.get('resetsAt') or
               type(w['resetsAt']) in (int, float) and w['resetsAt'] > time.time())]
    credits = bucket.get('credits')
    extra = isinstance(credits, dict) and (credits.get('unlimited') is True or credits.get('hasCredits') is True)
    if bucket.get('rateLimitReachedType') or (not extra and any(w['usedPercent'] >= 100 for w in windows)):
        result['quota'] = 'limited'
    elif windows and all(w['usedPercent'] < 100 for w in windows):
        result['quota'] = 'available'
    return result


class FirstUse(SetupAttempt):
    can_reopen = True

    def __init__(self, client):
        super().__init__(client.stopping, distribution)
        self.client = client
        self.client.login_completed = self.completed
        self.connection = threading.Lock()
        self.results = None
        self._identity = None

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
        mode = account_mode(result, provider)
        if threading.current_thread() is self.worker:
            account = result['account'] if isinstance(result.get('account'), dict) else {}
            parts = [account.get(k) for k in ('accountId', 'id', 'email', 'workspaceId')]
            self._identity = (hashlib.sha256(json.dumps(parts).encode()).digest()
                              if mode == 'chatgpt' and any(parts) else None)
        if mode == 'chatgpt' and threading.current_thread() is self.worker:
            try:
                limits = self.client.rpc('account/rateLimits/read', {}, timeout=5)
            except Exception:
                limits = {}
            self.details = account_details(result['account'], limits if isinstance(limits, dict) else {})
        return mode

    def check_for_resume(self):
        # 只供本机两次核对比较，账号指纹不进入页面、磁盘或通用连接状态。
        state = self.check_now()
        with self.lock:
            if self.worker or state != self.state:
                raise ValueError('正在重新检测，请完成连接后再核对。')
            return dict(state, identity=self._identity)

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
