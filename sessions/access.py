"""本人首次接入。独立进程负责检查与授权，安装只能由工作台显式触发。"""
from contextlib import nullcontext
import secrets
import threading
import time

from vendor.native import MissingCLI
from .agent_cli import ConnectionIssue


NEXT_ACTION = {'missing':'install', 'installFailed':'install', 'login':'login',
               'timeout':'login', 'loginFailed':'login'}


class CancellationUnknown(Exception):
    pass


class SetupAttempt:
    """同一提供方只运行一次接入。状态接口只返回允许展示的结果。"""
    can_reopen = False

    def __init__(self, stopping, installer):
        self.stopping = stopping
        self.installer = installer
        self.details = {}
        self.lock = threading.Lock()
        self.worker = None
        self.fresh_until = 0
        self.generation = 0
        self.offered = self.deferred = None
        self.cancel = threading.Event()
        self.reopen = threading.Event()
        self.state = {'phase': 'idle', 'attempt': ''}

    def handle(self, data):
        action = data.get('action')
        if action in ('status', 'check'):
            if set(data) != {'action'}:
                raise ValueError('检测请求无效')
        elif action not in ('login', 'install', 'cancel', 'reopen') or set(data) != {'action', 'attempt'}:
            raise ValueError('不支持的接入操作')
        if action == 'reopen' and not self.can_reopen:
            raise ValueError('此连接需要重新发起登录')
        with self.lock:
            if self.stopping.is_set():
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
                elif action == self.offered and not self.deferred and not self.cancel.is_set():
                    # 预留本次点击自己的标识。检测完成后仍适用才执行，旧页不能接管另一页的授权。
                    self.deferred = action
                    self.state['attempt'] = secrets.token_hex(12)
                    return dict(self.state, started=True)
                return self.state.copy()
            if action in ('cancel', 'reopen'):
                return self.state.copy()
            if action != 'check' and action != NEXT_ACTION.get(phase):
                raise ValueError('请先重新检测连接')
            self._start(action)
            return dict(self.state, started=True) if action != 'check' else self.state.copy()

    def connection_lost(self, generation, phase):
        """自动轮次也会发现登录失效。并发检测或重新登录已经开始时，旧轮次不能覆盖新状态。"""
        with self.lock:
            if self.worker or generation != self.generation or phase not in ('login', 'missing'):
                return
            if phase == 'missing' and (not self.installer or not self.installer.current_package()):
                phase = 'unsupported'
            self.fresh_until = 0
            self.state = {'phase': phase, 'attempt': secrets.token_hex(12), 'disconnected': True}

    def consume_check(self, attempt):
        """仅复用一次刚完成的握手。过期时由工作台发起可撤回的复查。"""
        with self.lock:
            if (self.stopping.is_set() or self.worker or not attempt or attempt != self.state['attempt']
                    or self.state['phase'] != 'ready' or time.monotonic() >= self.fresh_until):
                return False
            self.fresh_until = 0
            return True

    def check_now(self):
        """未携带工作台检测结果的调用者需重新握手。"""
        with self.lock:
            if self.stopping.is_set():
                raise ValueError('服务正在停止')
            if not self.worker:
                self._start('check')
            worker = self.worker
            if self.state['phase'] != 'checking':
                return self.state.copy()
        worker.join(timeout=32)
        return self.handle({'action': 'status'})

    def _start(self, action, reserved=False):
        self.generation += 1
        self.fresh_until = 0
        self.cancel.clear()
        self.reopen.clear()
        self.deferred = None
        self.offered = NEXT_ACTION.get(self.state['phase']) if action == 'check' else None
        attempt = self.state['attempt'] if action == 'check' or reserved else ''
        self.state = {'phase': 'checking', 'attempt': attempt or secrets.token_hex(12)}
        self.worker = threading.Thread(target=self._run, args=(action,), daemon=True)
        self.worker.start()

    def _update(self, **changes):
        with self.lock:
            if self.cancel.is_set() or self.stopping.is_set():
                raise InterruptedError()
            if 'phase' in changes:
                self.state = {'attempt': self.state['attempt']}
            self.state.update(changes)

    def _run(self, action):
        self.details = {}
        phase = 'checkFailed'
        failure = 'checkFailed'
        try:
            with self._probe():
                try:
                    phase = self._account()
                except MissingCLI:
                    if not self.installer or not self.installer.current_package():
                        phase = 'unsupported'
                    elif action != 'install':
                        phase = 'missing'
                    else:
                        failure = 'installFailed'
                        self._update(phase='installing', progress=0)
                        self.installer.install(self.cancel, lambda n: self._update(progress=n))
                        failure = 'checkFailed'
                        self._update(phase='checking')
                        phase = self._account()
                if phase == 'login' and action in ('install', 'login') and self.installer:
                    failure = 'loginFailed'
                    phase = self._login()
        except CancellationUnknown:
            phase = 'cancelUnknown'
        except Exception:
            # 原生错误可能携带本机路径、授权地址等内容。页面只看对应阶段。
            phase = failure
        finally:
            with self.lock:
                if self.cancel.is_set() and phase not in ('chatgpt', 'provider', 'apiKey', 'ready', 'cancelUnknown'):
                    phase = 'cancelled'
                self.state = {'phase': phase, 'attempt': self.state['attempt']}
                if phase in ('chatgpt', 'ready'):
                    self.state.update(self.details)
                if phase == 'ready':
                    self.fresh_until = time.monotonic() + 5
                self.worker = None
                if self.deferred and NEXT_ACTION.get(phase) == self.deferred and not self.stopping.is_set():
                    self._start(self.deferred, reserved=True)

    def close(self):
        with self.lock:
            self.cancel.set()
            worker = self.worker
        if worker:
            worker.join(timeout=4)


class TextSetup(SetupAttempt):
    def __init__(self, engine, stopping):
        self.engine = engine
        super().__init__(stopping, engine.installer)

    def _probe(self):
        return nullcontext()

    def _account(self):
        if not self.engine.installed():
            raise MissingCLI()
        try:
            self.engine.check_access(self.cancel)
        except ConnectionIssue as exc:
            if exc.phase == 'missing':
                raise MissingCLI() from None
            return exc.phase
        return 'ready'

    def _login(self):
        self._update(phase='authorizing')
        try:
            self.engine.authorize(self.cancel)
            self._update(phase='checking')
            if self._account() == 'ready':
                return 'ready'
            if self.cancel.is_set() or self.stopping.is_set():
                raise CancellationUnknown()
            return 'loginFailed'
        except Exception:
            # 关闭进程不等于撤销授权。授权完成与复查之间取消时同样不能声称已退出。
            if self.cancel.is_set() or self.stopping.is_set():
                raise CancellationUnknown() from None
            raise
