"""独立启动器。服务退出后才能复制。候选服务只完成本机装配，等指针原子提交后才开始工作。"""
from contextlib import contextmanager, nullcontext, suppress
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser

from . import VERSION
from .lease import exclusive, InUse, plain
from .releases import bundle_info, interpreter, version_tuple
from .storage import atomic_json, legacy, snapshot, ensure_empty, check_idle, check_origin, validate_history, origin_lease


# 启动器独立于工作台运行，仅按持久化配置中的能力标识判断最低可读版本。
CONFIG_FEATURES = (
    ((0, 15, 0), 'fields', 'team', '秘书分工'),
    ((0, 16, 0), 'sources', 'voice', '配对设备事件源'),
    ((0, 16, 0), 'local', 'voice_status', '语音状态查询工具'),
    ((0, 16, 0), 'events', 'voice.requested', '语音查询事件规则'),
)


def require_compatible(root, version):
    target = version_tuple(version)
    pending = [(section, key, label) for minimum, section, key, label in CONFIG_FEATURES if target < minimum]
    if not pending:
        return
    path = root / 'config.json'
    plain(path)
    doc = json.loads(path.read_text('utf-8'))
    # 旧版启动时校验完整配置，停用订阅不会移除来源、工具或自定义规则。
    selected = dict(fields=doc, sources={source['kind'] for source in doc['sources']},
                    local=doc.get('extensions', {}).get('local', ()), events=doc.get('eventHandlingRules', {}))
    missing = [label for section, key, label in pending if key in selected[section]]
    if missing:
        raise ValueError(f"目标版本 {version} 不支持当前配置中的{'、'.join(missing)}。已保留当前版本和全部数据。")


def user_home():
    if sys.platform == 'win32':
        directory = Path(os.environ['LOCALAPPDATA'])
    elif sys.platform == 'darwin':
        directory = Path.home() / 'Library' / 'Application Support'
    else:
        raise ValueError('请从源码目录启动。')
    return directory / 'CyberSecretary'


def version_path(home, key):
    if not re.fullmatch(r'build-[a-z0-9_]{8,48}', key):
        raise ValueError('程序目录标识无效。')
    directory = home / 'versions' / key
    plain(directory)
    return directory


def data_path(home, key):
    if not re.fullmatch(r'[a-f0-9]{24}', key):
        raise ValueError('工作台标识无效。')
    return home / 'workspaces' / key


def checked_data(home, state):
    if type(state.get('paused')) is not bool or state['paused'] != bool(state.get('legacy')):
        raise ValueError('工作台暂停状态不完整，已阻止启动。')
    if state.get('new') and (state.get('activation') or state.get('previous') or state['paused']):
        raise ValueError('工作台初始化标识与历史记录不符，已阻止启动。')
    directory = data_path(home, state['data'])
    plain(directory)
    plain(directory / '.managed')
    if not state.get('new'):
        validate_history(directory)
    return directory


def prepare_program(home, origin):
    if bundle_info(origin)['version'] != VERSION:
        raise ValueError('启动包版本不一致，请重新下载。')
    program = Path(tempfile.mkdtemp(prefix='build-', dir=home / 'versions'))
    for directory in ('app', 'python'):
        shutil.copytree(origin / directory, program / directory, ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(origin / 'bundle.json', program / 'bundle.json')
    try:
        result = subprocess.run([str(interpreter(program)), '-I', '-B', '-X', 'utf8',
                                 str(program / 'app' / 'desktop_host.py'), '--check'],
                                cwd=home / 'work', timeout=90, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('启动包检查超时，请重新打开。') from exc
    if result.returncode or not result.stdout.startswith((VERSION + ' ').encode('ascii')):
        raise ValueError('启动包不完整，请重新下载并完整解压。')
    return program


def prepare_empty(home, state):
    """先写下首个未激活的标识，再补建唯一的空目录。绝不推测已有历史目录的归属。"""
    data = data_path(home, state['data'])
    if any(path != data for path in data.parent.iterdir()):
        raise ValueError('已有其他工作台，无法继续首次启动。请核对 current.json。')
    if not os.path.lexists(data):
        data.mkdir(mode=0o700)
    plain(data)
    if not any(data.iterdir()):
        (data / '.managed').touch(mode=0o600, exist_ok=False)


def initial(home, origin):
    for name in ('versions', 'workspaces', 'tools', 'work'):
        folder = home / name
        folder.mkdir(exist_ok=True, mode=0o700)
        plain(folder)
    index = home / 'current.json'
    if index.exists():
        plain(index)
        state = json.loads(index.read_text('utf-8'))
        if state.get('new') is True and not state.get('activation') and not state.get('previous') and not state.get('paused'):
            prepare_empty(home, state)
        checked_data(home, state)
        if state.get('new') and not state.get('activation'):
            # 首次启动在激活前中断。允许重新解压后替换程序，继续使用同一份未激活数据。
            state.update(build=prepare_program(home, origin).name, version=VERSION)
            atomic_json(index, state)
        state.pop('reason', None)
        return dict(state, result='imported' if state['paused'] else 'idle')
    if any((home / 'workspaces').iterdir()):
        raise ValueError('工作台记录缺失。已保留已有数据，请先恢复 current.json，勿创建空工作台。')
    program = prepare_program(home, origin)
    data = data_path(home, secrets.token_hex(12))
    state = dict(build=program.name, version=VERSION, data=data.name,
                 previous=None, paused=False, result='new', new=True)
    atomic_json(index, state)
    prepare_empty(home, state)
    return state


def plan(home, current, request):
    action = request['action']
    active = checked_data(home, current)
    if action in ('resume', 'undo') and current['paused']:
        resumed = {k: v for k, v in current.items() if k not in ('legacy', 'legacyVersion')}
        resumed.update(paused=False, result='resumed')
        with exclusive(active):
            check_idle(active)
            if action == 'undo':
                resumed.update(result='undone', data=current['backup'], backup=current['data'])
                with exclusive(checked_data(home, resumed)) as original:
                    ensure_empty(original)
            else:
                check_origin(current)
                resumed['resumeCheck'] = {k: current[k] for k in ('legacy', 'legacyVersion')}
        return resumed
    if action not in ('import', 'install', 'rollback') or current['paused']:
        raise ValueError('这项操作当前不可用。')
    dest = data_path(home, secrets.token_hex(12))
    next_state = dict(current, data=dest.name, backup=current['data'])
    with exclusive(active):
        if action == 'import':
            ensure_empty(active)
            source = Path(request['root'])
            with legacy(source):
                info = snapshot(source, dest, request['fingerprint'])
            next_state.update(paused=True, result='imported', source=str(source.parent),
                              legacy=str(source), legacyVersion=request['fingerprint'])
        else:
            build = current['previous'] if action == 'rollback' else request['build']
            target = bundle_info(version_path(home, build))
            require_compatible(active, target['version'])
            info = snapshot(active, dest)
            next_state.update(build=build, version=target['version'], result='rolledBack' if action == 'rollback'
                              else 'updated', previous=None if action == 'rollback' else current['build'])
    next_state['expected'] = info
    return next_state


def reopen(home):
    """只打开经本地服务与实例随机标识双重核实的既有页面。"""
    try:
        data = json.loads((home / 'instance.json').read_text('utf-8'))
        conn = HTTPConnection('127.0.0.1', data['port'], timeout=2)
        try:
            conn.request('GET', '/api/version')
            state = json.loads(conn.getresponse().read(16384))
        finally:
            conn.close()
        if secrets.compare_digest(state['instance'], data['instance']):
            webbrowser.open(f"http://127.0.0.1:{data['port']}/")
            return True
    except (OSError, HTTPException, KeyError, TypeError, ValueError, OverflowError):
        pass
    return False


def read_message(proc):
    line = proc.stdout.readline(32768)
    if not line:
        return None
    return json.loads(line)


def wait_ready(proc, status='ready'):
    channel = queue.Queue()

    def read():
        try:
            channel.put(read_message(proc))
        except (OSError, ValueError):
            channel.put(None)
    threading.Thread(target=read, daemon=True).start()
    try:
        message = channel.get(timeout=90)
    except queue.Empty:
        message = None
    if not isinstance(message, dict) or message.get('status') != status:
        raise ValueError('没有通过启动检查。')
    return message


def activate(home, process, ready, state):
    """子进程确认收到了指令后才发布指针。唯一实例标识就是放行凭据。"""
    # 大工作台的最后一次来源复核可能很久。复核并持锁后才开始子进程的激活倒计时。
    with origin_lease(state['resumeCheck']) if state.get('resumeCheck') else nullcontext():
        process.stdin.write('start\n')
        process.stdin.flush()
        confirmed = wait_ready(process, 'prepared')
        if confirmed.get('instance') != ready['instance'] or process.poll() is not None:
            raise ValueError('候选程序未确认启动指令。')
        return commit_activation(home, process, ready, state)


def commit_activation(home, process, ready, state):
    active = {k: v for k, v in state.items() if k not in ('new', 'expected', 'source', 'resumeCheck')}
    active['activation'] = ready['instance']
    atomic_json(home / 'instance.json', dict(port=ready['port'], instance=ready['instance']))
    if process.poll() is not None:
        raise ValueError('程序在激活前已退出，未切换工作台。')
    try:
        atomic_json(home / 'current.json', active)
    except OSError:
        # 目录同步也可能在替换成功后报错。无法确定时保留现场，禁止将新任务退回旧数据。
        try:
            if json.loads((home / 'current.json').read_text('utf-8')).get('activation') != ready['instance']:
                raise ValueError('未能提交工作台切换。')
        except (OSError, json.JSONDecodeError):
            process._activated = True
            raise
    process._activated = True
    return active


def await_activation(home, instance, before):
    deadline = time.monotonic() + 90
    index = home / 'current.json'
    while time.monotonic() < deadline:
        time.sleep(.08)
        try:
            # 先等替换完成再打开文件，避免在 Windows 上阻止启动器提交指针。
            current = index.stat()
            if os.path.samestat(current, before) and current.st_mtime_ns == before.st_mtime_ns:
                continue
            if json.loads(index.read_text('utf-8')).get('activation') == instance:
                return
        except PermissionError:
            pass
    raise ValueError('未收到启动确认，尚未接收任务。')


@contextmanager
def candidate(home, state, port):
    program = version_path(home, state['build'])
    if bundle_info(program)['version'] != state['version']:
        raise ValueError('无法核对程序版本。')
    checked_data(home, state)
    process = subprocess.Popen([str(interpreter(program)), '-I', '-B', '-X', 'utf8',
                                str(program / 'app' / 'desktop_host.py'), '--service'],
                               cwd=home / 'work', stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, encoding='utf-8')
    try:
        process.stdin.write(json.dumps(dict(home=str(home), state=state, port=port)) + '\n')
        process.stdin.flush()
        ready = wait_ready(process)
        if ready.get('version') != state['version']:
            raise ValueError('实际启动的版本与更新包不符。')
        yield process, ready
    finally:
        # 超时读线程仍可能持有 stdout 锁。先回收未激活的进程，再关闭管道。
        if process.poll() is None and not getattr(process, '_activated', False):
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        with suppress(BrokenPipeError):
            process.stdin.close()
        process.stdout.close()
        if process.poll() is None:
            process.wait()


def supervise(home, origin, *, show=True, port=None):
    current = initial(home, origin)
    proposed = current
    while True:
        activated = False
        try:
            with candidate(home, proposed, port) as (process, ready):
                port = ready['port']
                try:
                    current = activate(home, process, ready, proposed)
                finally:
                    activated = getattr(process, '_activated', False) is True
                # 从这里起严禁自动恢复旧快照。新服务可能已接收真实事件。
                url = f'http://127.0.0.1:{port}/'
                print('赛博秘书 ' + url, flush=True)
                if show:
                    webbrowser.open(url + ('#version' if current['result'] not in ('new', 'idle') else ''))
                    show = False
                try:
                    command = read_message(process)
                    code = process.wait()
                except KeyboardInterrupt:
                    return
                if code:
                    raise RuntimeError('工作台未正常退出，本次未切换。请重新打开并核对任务。')
                if not command or command.get('action') == 'quit':
                    return
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
            if activated or proposed is current or proposed['result'] in ('recovered', 'unchanged'):
                raise
            reason = 'program' if isinstance(exc, (KeyError, OSError)) else 'start'
            proposed = dict(current, result='recovered', reason='records' if proposed.get('resumeCheck') else reason)
            continue
        try:
            proposed = plan(home, current, command)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            reason = 'disk' if isinstance(exc, OSError) else 'records'
            proposed = dict(current, result='unchanged', reason=reason)


def run(home, origin, **options):
    if os.path.lexists(home):
        plain(home)
    home = home.resolve()
    try:
        with exclusive(home):
            supervise(home, origin, **options)
    except InUse:
        if options.get('show', True) and reopen(home):
            return
        raise
