"""腾讯 CodeBuddy Code 的只对话适配器。每次在空目录建立独立的 ACP 轮次。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

from vendor import codebuddy as distribution
from .agent_cli import Cancelled, ConnectionIssue, TextCLI


def command():
    """只运行本机程序。Windows 的 npm 批处理包装器会丢空参数，直接用 Node 运行官方入口。"""
    folders = []
    if os.name == 'nt':
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
        folders.append(local / 'codebuddy/bin')
        if os.environ.get('APPDATA'):
            folders.append(Path(os.environ['APPDATA']) / 'npm')
    else:
        folders.extend([Path('/opt/homebrew/bin'), Path('/usr/local/bin'), Path.home() / '.local/bin'])
    for name in ('codebuddy', 'codebuddy-code'):
        path = shutil.which(name)
        if not path:
            continue
        if os.name != 'nt' or path.lower().endswith('.exe'):
            return [path]
        folders.insert(0, Path(path).parent)
    for folder in folders:
        if os.name == 'nt':
            program = folder / 'codebuddy.exe'
            if program.is_file():
                return [str(program)]
            modules = folder.parent if folder.name == '.bin' else folder / 'node_modules'
            main = modules / '@tencent-ai/codebuddy-code/bin/codebuddy'
            node = folder / 'node.exe'
            runtime = str(node) if node.is_file() else shutil.which('node.exe')
            if main.is_file() and runtime:
                return [runtime, str(main)]
        else:
            for name in ('codebuddy', 'codebuddy-code'):
                executable = folder / name
                if executable.is_file() and os.access(executable, os.X_OK):
                    return [str(executable)]
    native = distribution.installed()
    return [native] if native else []


def environment():
    # CLI 自行验证本机登录。不要继承其他模型、工具桥或工作台的环境变量。
    keep = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'HOME', 'USERPROFILE',
            'APPDATA', 'LOCALAPPDATA', 'TMP', 'TEMP', 'TMPDIR', 'LANG', 'LC_ALL', 'USER',
            'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY', 'NODE_EXTRA_CA_CERTS',
            'CODEBUDDY_CONFIG_DIR', 'CODEBUDDY_INTERNET_ENVIRONMENT',
            'CODEBUDDY_AUTH_TOKEN', 'CODEBUDDY_API_KEY', 'CODEBUDDY_BASE_URL'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    if os.name != 'nt':
        env['PATH'] = os.pathsep.join([env.get('PATH', ''), '/opt/homebrew/bin', '/usr/local/bin'])
    env.update(CODEBUDDY_DISABLE_PARENT_MEMORY='1', CODEBUDDY_DISABLE_AUTO_MEMORY='1',
               CODEBUDDY_CODE_DISABLE_AUTO_MEMORY='1', CODEBUDDY_DISABLE_NONESSENTIAL_TRAFFIC='1',
               CODEBUDDY_ENABLE_HTTP_GATEWAY='0', DISABLE_AUTOUPDATER='1', CI='1')
    return env


# 只将固定的能力约束放在启动参数中，正文和按轮查询的规则都经 stdin 传递。
ARGS = ['--acp', '--agent', 'cli', '--tools', '', '--strict-mcp-config',
        '--setting-sources', 'project', '--settings', '{"disableAllHooks":true}',
        '--permission-mode', 'dontAsk', '--no-session-persistence',
        '--system-prompt', '你是赛博秘书的纯文本对话助手。遵守本轮 handlingRules。'
        '只回答当前消息，history 仅作上下文。没有任何可执行工具。禁止访问文件、命令、其他会话或外部服务。'
        '需要工具时说明限制并给简短建议，不能声称已执行、发送或配置。不要索取凭据。']


class Exchange:
    """一进程一会话，只认同一 sessionId 的回复和该次 prompt 的结束凭据。"""

    def __init__(self, process, cancel):
        self.process = process
        self.cancel = cancel
        self.session = None
        self.submitting = False
        self.sent = threading.Event()
        self.done = threading.Event()
        self.timed_out = False
        self.answer = []
        self.size = 0

    def send(self, message):
        raw = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False).encode() + b'\n'
        self.process.stdin.write(raw)
        self.process.stdin.flush()

    def watch(self, timeout):
        # 读写都可能阻塞。取消时给原生进程机会返回明确的结束原因，不能用进程退出推断完成。
        deadline = time.monotonic() + timeout
        while not self.done.wait(.1):
            if self.cancel.is_set():
                if self.sent.is_set():
                    try:
                        self.send(dict(method='session/cancel', params=dict(sessionId=self.session)))
                    except (ValueError, OSError):
                        pass
                    if self.done.wait(4):
                        return
                break
            if time.monotonic() >= deadline:
                self.timed_out = True
                break
        else:
            return
        if self.process.poll() is None:
            self.process.kill()

    def update(self, msg):
        if msg.get('method') != 'session/update':
            return
        params = msg['params']
        change = params['update']
        kind = change['sessionUpdate']
        if kind in ('tool_call', 'tool_call_update'):
            raise ConnectionIssue('restricted')
        if kind != 'agent_message_chunk':
            return
        part = change['content']
        if not self.sent.is_set() or params['sessionId'] != self.session or part['type'] != 'text':
            raise ConnectionIssue('protocol')
        self.size += len(part['text'])
        if self.size > 256000:
            raise ConnectionIssue('protocol')
        self.answer.append(part['text'])

    def rpc(self, number, method, params):
        if self.cancel.is_set():
            raise Cancelled()
        if method == 'session/prompt':
            self.submitting = True
        self.send(dict(id=number, method=method, params=params))
        if method == 'session/prompt':
            self.sent.set()
        while True:
            raw = self.process.stdout.readline(2**21)
            if not raw or not raw.endswith(b'\n'):
                raise ConnectionIssue('protocol')
            msg = json.loads(raw)
            if msg.get('jsonrpc') != '2.0':
                raise ConnectionIssue('protocol')
            if 'method' in msg:
                if 'id' in msg:
                    # 不向 CLI 提供审批、文件系统、命令、MCP 或其他客户端能力。
                    self.send(dict(id=msg['id'], error=dict(code=-32601, message='Not available')))
                    raise ConnectionIssue('restricted')
                self.update(msg)
                continue
            if type(msg.get('id')) is not int or msg['id'] != number:
                raise ConnectionIssue('protocol')
            if 'error' in msg:
                if msg['error'].get('code') == -32000:
                    raise ConnectionIssue('login')
                raise ConnectionIssue('protocol')
            return msg['result']

    def exchange(self, directory, prompt, before_send, *, authorize=False):
        info = self.rpc(1, 'initialize', dict(protocolVersion=1, clientCapabilities={},
                        clientInfo=dict(name='cyber-secretary', version='0.5.0')))
        if type(info.get('protocolVersion')) is not int or info['protocolVersion'] != 1:
            raise ConnectionIssue('protocol')
        if authorize:
            # 国内版微信登录。只请求 CLI 明确提供的方式，浏览器、回调和凭据均归 CLI。
            if not any(isinstance(method, dict) and method.get('id') == 'internal'
                       for method in info.get('authMethods', [])):
                raise ConnectionIssue('login')
            self.rpc(2, 'authenticate', {'methodId': 'internal'})
            return
        self.session = self.rpc(2, 'session/new', dict(cwd=directory, mcpServers=[]))['sessionId']
        if not isinstance(self.session, str) or not self.session or len(self.session) > 256:
            raise ConnectionIssue('protocol')
        if prompt is None:
            return
        before_send()
        final = self.rpc(3, 'session/prompt', dict(sessionId=self.session,
                         prompt=[dict(type='text', text=prompt)]))
        if final.get('stopReason') == 'cancelled':
            raise Cancelled()
        # JS 端可能在同一个非 BMP 字符的两个 UTF-16 码元之间拆块。
        try:
            answer = ''.join(self.answer).encode('utf-16-le', 'surrogatepass').decode('utf-16-le').strip()
        except UnicodeError:
            raise ConnectionIssue('protocol') from None
        if final.get('stopReason') != 'end_turn' or not answer:
            raise ConnectionIssue('incomplete')
        return answer


class CodeBuddy(TextCLI):
    key = 'codebuddy'
    label = 'CodeBuddy Code'
    short_label = 'CodeBuddy'
    installer = distribution
    install_url = 'https://www.workbuddy.cn/docs/cli/installation'
    login_hint = '在腾讯官方页面用微信登录。其他账号可在 CodeBuddy Code 中登录后重新检测。'

    @staticmethod
    def installed():
        return bool(command())

    def check(self):
        self.check_access(threading.Event())

    def check_access(self, cancel):
        self._run(None, None, cancel, 30)

    def authorize(self, cancel):
        self._run(None, None, cancel, 300, authorize=True)

    def complete(self, prompt, before_send, cancel):
        return self._run(prompt, before_send, cancel, 180)

    def _run(self, prompt, before_send, cancel, timeout, *, authorize=False):
        program = command()
        if not program:
            raise ConnectionIssue('missing')
        with tempfile.TemporaryDirectory(prefix='secretary-chat-', ignore_cleanup_errors=True) as folder:
            try:
                process = subprocess.Popen([*program, *ARGS], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, cwd=folder, env=environment(),
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except OSError:
                raise ConnectionIssue('launch') from None
            exchange = Exchange(process, cancel)
            watcher = threading.Thread(target=exchange.watch, args=(timeout,), daemon=True)
            watcher.start()
            try:
                return exchange.exchange(folder, prompt, before_send, authorize=authorize)
            except (ConnectionIssue, ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError) as exc:
                if exchange.timed_out:
                    raise ConnectionIssue('timeout') from None
                if cancel.is_set() and not exchange.submitting:
                    raise Cancelled() from None
                if isinstance(exc, ConnectionIssue):
                    raise
                raise ConnectionIssue('protocol') from None
            finally:
                exchange.done.set()
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                watcher.join(timeout=5)
                process.stdout.close()
                try:
                    process.stdin.close()
                except OSError:
                    pass
