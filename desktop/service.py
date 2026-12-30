"""本机维护协议。浏览器只能确认先前看过的选择，不能指定路径、命令、包地址或更新公钥。"""
from contextlib import nullcontext
from pathlib import Path
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from . import VERSION, work
from .launcher import version_path, await_activation, require_compatible
from . import releases
from .storage import check_idle, ensure_empty, inspect_old, check_origin, summary


def choose_folder():
    if sys.platform == 'win32':
        powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        command = [str(powershell), '-NoProfile', '-NonInteractive', '-STA', '-Command', r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()
Add-Type -AssemblyName System.Windows.Forms
$picker = New-Object System.Windows.Forms.FolderBrowserDialog
$picker.Description = '请选择旧版赛博秘书的文件夹（包含 main.py 和 data）'
$picker.ShowNewFolderButton = $false
if ($picker.ShowDialog() -eq 'OK') { [Console]::Write($picker.SelectedPath) }
$picker.Dispose()
"""]
    elif sys.platform == 'darwin':
        command = ['/usr/bin/osascript', '-e', 'try',
                   '-e', 'POSIX path of (choose folder with prompt "请选择旧版赛博秘书的文件夹（包含 main.py 和 data）")',
                   '-e', 'on error number -128', '-e', 'return ""', '-e', 'end try']
    else:
        raise ValueError('不支持此系统的文件夹选择器。')
    try:
        output = subprocess.run(command, capture_output=True, encoding='utf-8', timeout=300, check=True,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError('未能打开文件夹选择窗口，请再试一次。') from exc
    selected = output.stdout.rstrip('\r\n')
    return Path(selected) if selected else None


def allowed_while_paused(path, data):
    if path == '/api/secretary/first-use':
        return True
    if path == '/api/model-api':
        return data.get('action') in ('info', 'test', 'save', 'cancel', 'limit')
    if path != '/api/workspace':
        return False
    op = data.get('op')
    if op == 'team':
        return data.get('action', 'list') == 'list'
    if op == 'inbox':
        if data.get('action') == 'open':
            data['action'] = 'view'
        return (data.get('action') in ('list', 'counts', 'view', 'attachment')
                or data.get('action') == 'notifications' and 'enabled' not in data)
    return op in ('connections', 'catalog', 'activity', 'taskDetail', 'trace', 'deliveryCheck', 'versions', 'version')


class Maintenance:
    def __init__(self, home, state, control):
        self.home, self.state, self.control = home, state, control
        self.paused = state['paused']
        self.instance = secrets.token_hex(16)
        self.command = None
        self.gate = threading.Lock()
        self.operations = threading.Lock()
        self.requests = 0
        self.resuming = False
        self.ticket = None
        self.verified = set()

    def requirements(self):
        return {key: (adapter, accounts) for key, adapter, accounts in
                self.config.setup.connections.required(self.config.read())}

    def connections(self):
        return [dict(id=key, name=adapter.presentation['name'], consent=adapter.presentation['consent'],
                     accounts=[a.name for a in accounts], installed=adapter.available(),
                     verified=key in self.verified) for key, (adapter, accounts) in self.requirements().items()]

    def prepare_connection(self, data):
        action, key = data.get('action'), data.get('connector')
        if not self.paused or not isinstance(key, str) or key not in self.requirements():
            raise ValueError('当前迁入记录不需要这项接入。')
        adapter, accounts = self.requirements()[key]
        if action == 'prepareConnection':
            if (set(data) != {'action', 'connector', 'login', 'consent'} or type(data['login']) is not bool
                    or data['consent'] is not True):
                raise PermissionError('请先核对账号和授权范围。')
            self.verified.discard(key)
            self.ticket = None
            adapter.start(self.instance, lambda: self.command is None, login=data['login'])
        elif set(data) != {'action', 'connector'}:
            raise ValueError('接入参数无效。')
        elif action == 'cancelConnection':
            adapter.cancel(self.instance)
            self.verified.discard(key)
            return dict(stage='cancelled')
        state = adapter.status(self.instance)
        if state['stage'] == 'ready':
            try:
                adapter.verify_resume(accounts)
                self.verified.add(key)
            except ValueError as exc:
                return dict(stage='error', message=str(exc))
        # 适配器的原始目录和授权会话只在本机持有，不交给浏览器或其他助手。
        return dict(stage=state['stage'], message=state.get('message'))

    def ready(self, server, config, chats, agents):
        self.server, self.config, self.chats, self.agents = server, config, chats, agents
        self.root = config.path.parent
        for hub in chats.roles.values():
            hub.processor()
        info = summary(self.root, live=True)
        if 'expected' in self.state and info != self.state['expected']:
            raise ValueError('新程序读取的数据与原记录不一致。')
        if self.state.get('source'):
            chats.models.store.inherit()
            # 只在已校验的独立副本内改写原版默认工作路径。用户指定的项目仍由本人核对。
            doc = config.read()
            if Path(doc['secretary']['cwd']) == Path(self.state['source']):
                doc['secretary']['cwd'] = str(work())
                config.save(doc)
        print(json.dumps(dict(status='ready', version=VERSION, port=server.server_port, instance=self.instance)),
              file=self.control, flush=True)
        if sys.stdin.readline() != 'start\n':
            raise ValueError('启动检查尚未完成，未接收任务。')
        before = (self.home / 'current.json').stat()
        print(json.dumps(dict(status='prepared', instance=self.instance)), file=self.control, flush=True)
        await_activation(self.home, self.instance, before)

    def status(self):
        state = self.state
        previous = None
        if state['previous']:
            try:
                previous = releases.bundle_info(version_path(self.home, state['previous']))['version']
            except (ValueError, KeyError, OSError, TypeError):
                pass
        info = summary(self.root, live=True) if self.paused else None
        empty = False
        if not self.paused:
            try:
                ensure_empty(self.root, live=True)
                empty = True
            except ValueError:
                pass
        return dict(desktop=True, version=VERSION, instance=self.instance, paused=self.paused, result=state['result'],
                    reason=state.get('reason'),
                    previous=previous, empty=empty, summary=info, backup=bool(state.get('backup')),
                    connections=self.connections() if self.paused else [],
                    directory=str(self.home), workspace=str(self.root),
                    provider='、'.join(dict.fromkeys(h.providers[h.processor().provider].label
                                                    for h in self.chats.roles.values())))

    def admit(self, path, data, instance):
        with self.gate:
            if self.command:
                raise ValueError('工作台正在关闭，稍后请刷新页面。')
            if self.resuming:
                raise ValueError('正在核对连接并恢复工作台，请稍后重试。')
            if path != '/api/agent-tools/call' and instance != self.instance:
                raise PermissionError('工作台已重启，请刷新页面再继续。')
            if self.paused and not allowed_while_paused(path, data):
                raise PermissionError('迁入后已暂停处理。请到「版本与更新」核对并恢复。')
            self.requests += 1

    def leave(self):
        with self.gate:
            self.requests -= 1

    def offer(self, action, **fields):
        token = secrets.token_hex(24)
        self.ticket = (action, token, time.monotonic() + 300, fields)
        return token

    def consume(self, action, token):
        if self.ticket:
            expected, key, expiry, fields = self.ticket
            if action == expected and token == key and time.monotonic() < expiry:
                self.ticket = None
                return fields
        raise ValueError('确认已过期或选择已变化，请重新核对。')

    def idle(self):
        if self.paused and any(a.worker and a.worker.is_alive() for a, _ in self.requirements().values()):
            raise ValueError('正在核对接入账号，请稍后重试。')
        if (any(h.models.pending for h in self.chats.roles.values()) or any(
                getattr(s, 'requests', None) or getattr(s, 'active', None) or getattr(s, 'turn_id', None)
                or getattr(s, 'rebuild_state', {}).get('state') in ('pending', 'running')
                or getattr(s.first_use, 'worker', None)
                for s in self.chats.all_sessions())):
            raise ValueError('正在连接、处理或等待确认，请先回到原助手处理。')
        check_idle(self.root, live=True)

    def previous_version(self):
        version = releases.bundle_info(version_path(self.home, self.state['previous']))['version']
        require_compatible(self.root, version)
        return version

    def switch(self, action, **fields):
        # 先挡住页面提交和新投递。已收到的消息仍按原目标落盘，服务退出后再次核对。
        with self.gate, self.config.journal.lock:
            if self.requests or self.command:
                raise ValueError('还有操作正在处理，请稍后重试。')
            if action == 'import':
                ensure_empty(self.root, live=True)
            self.idle()
            # 预览后配置仍可能变化，且本次监督进程可能来自旧版本。关闭接收前由当前服务再核对。
            with self.config.lock if action == 'rollback' else nullcontext():
                if action == 'rollback':
                    self.previous_version()
                self.config.journal.draining = True
                self.command = dict(action=action, **fields)
        threading.Thread(target=self.server.shutdown, daemon=True).start()
        return {'switching': True}

    def review_connection(self):
        check_origin(self.state)
        doc = self.config.read()
        sessions = {h.processor(doc).provider: h.processor(doc) for h in self.chats.roles.values()}
        reviewed = []
        for key, (adapter, accounts) in self.requirements().items():
            if key not in self.verified:
                raise ValueError('请先核对原有' + adapter.presentation['name'] + '账号。')
            try:
                adapter.verify_resume(accounts)
            except ValueError:
                self.verified.discard(key)
                raise
        for session in sessions.values() if doc['secretary']['enabled'] else ():
            access = session.first_use
            verify = getattr(access, 'check_for_resume', access.check_now)
            status = verify()
            if (status.get('phase') not in ('ready', 'chatgpt', 'apiKey', 'provider')
                    or status.get('quota') == 'limited' or status.get('disconnected')):
                raise ValueError('原自动任务助手未就绪，请先核对连接或额度。')
            reviewed.append((session.provider, status.get('phase'), status.get('attempt'),
                             status.get('plan'), status.get('identity')))
        return (doc['revision'], tuple(reviewed), bool(reviewed) and all(item[-1] for item in reviewed))

    def handle(self, data, instance):
        if instance != self.instance:
            raise PermissionError('请刷新页面后再操作。')
        if self.command or not self.operations.acquire(blocking=False):
            raise ValueError('另一项操作尚未完成，请稍后重试。')
        try:
            if self.command:
                raise ValueError('工作台正在关闭。')
            return self._act(data)
        finally:
            self.operations.release()

    def _act(self, data):
        action = data.get('action')
        if action in ('prepareConnection', 'connectionStatus', 'cancelConnection'):
            return self.prepare_connection(data)
        confirmed = action in ('import', 'install', 'activate', 'rollback', 'resume', 'undo')
        if set(data) != ({'action', 'ticket'} if confirmed else {'action'}):
            raise ValueError('维护请求无效。')
        if action == 'quit':
            return self.switch('quit')
        if self.paused:
            if action == 'cancelImport':
                return dict(ticket=self.offer('undo'))
            if action == 'undo':
                self.consume(action, data['ticket'])
                return self.switch('undo')
            if action == 'review':
                self.idle()
                connection = self.review_connection()
                rules = self.config.setup.connections.resume_plan(self.config.read())
                return dict(ticket=self.offer('resume', connection=connection), subscriptions=rules,
                            identityChecked=bool(connection[-1]))
            if action == 'resume':
                reviewed = self.consume(action, data['ticket'])
                # 最终核对和关闭接收之间，其他页面不能再换账号或写入凭据。
                with self.gate:
                    if self.requests:
                        raise ValueError('还有操作正在处理，请重新核对。')
                    self.resuming = True
                try:
                    if reviewed['connection'] != self.review_connection():
                        raise ValueError('连接已变化，请重新核对。')
                    self.config.setup.connections.resume_plan(self.config.read())
                    return self.switch('resume')
                finally:
                    with self.gate:
                        self.resuming = False
            raise ValueError('请先核对迁入的工作台。')
        if action == 'choose':
            self.ticket = None
            ensure_empty(self.root, live=True)
            folder = choose_folder()
            if not folder:
                return dict(cancelled=True)
            try:
                item = inspect_old(folder, self.home)
            except (KeyError, TypeError, OSError, sqlite3.Error, json.JSONDecodeError) as exc:
                raise ValueError('无法核对来源数据，请选择完整并已停机的旧版工作台。') from exc
            return dict(folder=str(folder), summary=item['summary'],
                        ticket=self.offer('import', root=item['root'], fingerprint=item['version']))
        if action == 'import':
            item = self.consume(action, data['ticket'])
            if inspect_old(Path(item['root']).parent, self.home)['version'] != item['fingerprint']:
                raise ValueError('旧版数据有变化，请重新选择并核对。')
            return self.switch('import', **item)
        if action == 'check':
            self.ticket = None
            try:
                release = releases.latest()
            except Exception as exc:
                raise ValueError('无法获取已签名的版本信息。请检查网络或稍后重试。') from exc
            if releases.version_tuple(release['version']) <= releases.version_tuple(VERSION):
                return dict(current=True)
            return dict(version=release['version'], size=release['size'], ticket=self.offer('install', release=release))
        if action == 'install':
            release = self.consume(action, data['ticket'])['release']
            self.idle()
            try:
                build = releases.download(self.home, release)
            except Exception as exc:
                raise ValueError('下载或校验未通过，请检查网络和磁盘空间。原版本仍在运行。') from exc
            self.idle()
            return dict(ticket=self.offer('activate', build=build))
        if action == 'activate':
            return self.switch('install', **self.consume('activate', data['ticket']))
        if action == 'previous' and self.state['previous']:
            self.idle()
            version = self.previous_version()
            return dict(version=version, ticket=self.offer('rollback'))
        if action == 'rollback':
            self.consume(action, data['ticket'])
            return self.switch('rollback')
        raise ValueError('维护操作无效。')
