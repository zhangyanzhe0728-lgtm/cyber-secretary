"""从实际 ZIP 启动。测试仅用临时用户目录、随机端口及本地合成记录。"""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import plistlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop import VERSION, launcher, releases, storage
from desktop.lease import exclusive, InUse


def request(ready, path, data=None, *, status=200, instance=None):
    host = '127.0.0.1:' + str(ready['port'])
    client = HTTPConnection(host, timeout=30)
    headers = {'Content-Type': 'application/json', 'X-Event-Config': '1', 'Origin': 'http://' + host,
               'Sec-Fetch-Site': 'same-origin', 'X-Workspace-Instance': instance or ready['instance']}
    try:
        if data is None:
            client.request('GET', path)
        else:
            client.request('POST', path, json.dumps(data).encode(), headers=headers)
        response = client.getresponse()
        raw = response.read()
        assert response.status == status, (response.status, path, raw[:160])
        return json.loads(raw) if path.startswith('/api/') else raw
    finally:
        client.close()


@contextmanager
def running(home, state):
    with launcher.candidate(home, state, 0) as (process, ready):
        launcher.activate(home, process, ready, state)
        try:
            assert ready['instance'].encode() in request(ready, '/')
            version = request(ready, '/api/version')
            assert version['paused'] == state['paused']
            yield ready, version
        finally:
            if process.poll() is None:
                request(ready, '/api/version', dict(action='quit'))
                assert launcher.read_message(process) == {'action': 'quit'}
                assert process.wait(timeout=60) == 0


def exercise(folder, bundle):
    home = folder / '本机工作台'
    old = folder / '旧版 工作台'
    with exclusive(home):
        state = launcher.initial(home, bundle)
        with running(home, state) as (ready, info):
            assert info['empty'] and info['desktop'] and info['version'] == VERSION
            assert request(ready, '/api/workflow-examples')
            assert request(ready, '/team.js') and request(ready, '/team.css')
            for entry in ('phone.js','speech.js','dictation.js','phone.css','dictation.css'):
                assert request(ready, '/' + entry)
            devices = request(ready, '/api/phone', dict(action='status'))
            assert not devices['active'] and not devices['devices'] and not devices['drafts']
            assert not devices['queries'] and not devices['pending']
            assert 'available' in request(ready, '/api/transcribe', dict(action='status'))
            request(ready, '/api/phone', dict(action='status'), status=403, instance='old')
            team = request(ready, '/api/workspace', dict(op='team'))
            assert team['current'] == 'default' and len(team['roles']) == 1
            assert team['assignments'] == {} and team['conflicts'] == []
            request(ready, '/api/version', dict(action='quit'), status=403, instance='old')
            request(ready, '/api/version', dict(action='install', ticket='invalid'), status=400)
            try:
                with exclusive(launcher.checked_data(home, state)):
                    raise AssertionError('工作目录未锁定')
            except InUse:
                pass
        state.pop('new')
        origin = launcher.checked_data(home, state)
        data = old / 'data'
        shutil.copytree(origin, data, ignore=shutil.ignore_patterns('.managed'))
        (old / 'main.py').touch()
        (data / 'records').mkdir()
        marker = 'records/旧版记录.md'
        (data / marker).write_text('已核对', encoding='utf-8')
        item = storage.inspect_old(old, home)
        migrated = launcher.plan(home, state, dict(action='import', root=item['root'], fingerprint=item['version']))
        assert migrated['paused']
        with running(home, migrated) as (ready, info):
            assert info['paused']
            request(ready, '/api/workspace', dict(op='ownerMessage'), status=403)
            request(ready, '/api/phone', dict(action='invite',origin='qwen'), status=403)
            request(ready, '/api/transcribe', dict(action='status'), status=403)
            request(ready, '/api/workspace', dict(op='inbox', action='list'))
            assert request(ready, '/api/version', dict(action='review'))['ticket']
        migrated.pop('source')
        migrated.pop('expected')
        with running(home, migrated) as (_, info):
            assert info['paused']
        resumed = launcher.plan(home, migrated, dict(action='resume'))
        with running(home, resumed) as (_, info):
            assert not info['empty']
        # 使用同一份已验证的程序验证数据切换协议。版本号、验签和失败恢复另有独立测试。
        updated = launcher.plan(home, resumed, dict(action='install', build=state['build']))
        with running(home, updated) as (_, info):
            assert info['previous'] == VERSION
        updated.pop('expected')
        latest = launcher.checked_data(home, updated)
        (latest / marker).write_text('更新后的记录', encoding='utf-8')
        previous = launcher.plan(home, updated, dict(action='rollback'))
        with running(home, previous) as (_, info):
            assert info['previous'] is None
        assert (launcher.checked_data(home, previous) / marker).read_text('utf-8') == '更新后的记录'
        assert (data / marker).read_text('utf-8') == '已核对'
        assert (launcher.checked_data(home, resumed) / marker).read_text('utf-8') == '已核对'
        assert (latest / marker).read_text('utf-8') == '更新后的记录'
        assert not (origin / marker).exists()


def verify_mac_links(commands):
    # otool -L 也会列出扩展自身的安装名。按加载命令核对每个真正的依赖，排除 LC_ID_DYLIB。
    command = ''
    libraries = []
    for raw in commands.splitlines():
        line = raw.strip()
        if line.startswith('cmd '):
            command = line[4:]
        elif line.startswith('name ') and command.endswith('_DYLIB') and command != 'LC_ID_DYLIB':
            libraries.append(line[5:].rsplit(' (offset ', 1)[0])
    assert libraries, '无法读取原生扩展依赖'
    for library in libraries:
        assert library.startswith(('/usr/lib/', '/System/Library/')), library


def verify(archive):
    system = releases.target()
    assert archive.name == releases.asset(VERSION, system)
    with ZipFile(archive) as package:
        package.getinfo(releases.prefix(system)+'python/third-party-notices/LICENSE.cpython.txt')
        for name in ('README.md', 'windows.txt', 'macos.txt', 'macos-intel-build.txt', 'check.py'):
            package.getinfo(releases.prefix(system)+'app/distribution/'+name)
        if system.startswith('macos-'):
            entry = 'CyberSecretary.app/Contents/MacOS/CyberSecretary'
            assert package.getinfo(entry).external_attr >> 16 & 0o111
            metadata = plistlib.loads(package.read('CyberSecretary.app/Contents/Info.plist'))
            assert metadata['CFBundleVersion'] == VERSION and metadata['CFBundleExecutable'] == Path(entry).name
        else:
            package.getinfo('CyberSecretary/启动赛博秘书.cmd')
    with tempfile.TemporaryDirectory(prefix='cs-') as temp:
        folder = Path(temp).resolve()
        bundle = folder / '安装 程序'
        if system.startswith('macos-'):
            with ZipFile(archive) as package:
                native = Path(package.extract(entry, bundle))
                native.chmod(0o700)
                package.extract('CyberSecretary.app/Contents/Info.plist', bundle)
            bundle = bundle / releases.prefix(system)
        releases.extract(archive, bundle, system)
        python = releases.interpreter(bundle)
        if system.startswith('macos-'):
            subprocess.run([str(native), '--check'], cwd=folder, check=True, timeout=60)
            # 安装包不能依赖构建机的 Homebrew、编译工具或临时路径。
            bindings = bundle / 'python/lib/python3.12/site-packages/cryptography/hazmat/bindings'
            modules = list(bindings.glob('_rust*.so'))
            assert len(modules) == 1
            verify_mac_links(subprocess.check_output(['/usr/bin/otool', '-l', str(modules[0])], text=True))
            assert not (bindings.parents[2] / 'maturin').exists()
        subprocess.run([str(python), '-I', '-B', '-X', 'utf8', str(bundle / 'app/desktop_host.py'),
                        '--check'], cwd=folder, check=True)
        subprocess.run([str(python), '-I', '-B', '-c', 'import mcp, httpx, regex, tzdata, PIL, segno; import ' +
                        ('win32cred' if sys.platform == 'win32' else 'keyring.backends.macOS')],
                       check=True, cwd=folder)
        tests = Path(__file__).resolve().parents[1] / 'tests'
        # 用压缩包内的程序及依赖验证分工和语音。Windows 托管机创建隔离工作台较慢，
        # 整组含回执、更新与设备保护，单项等待限制和外层构建时限不变。
        subprocess.run([str(python), '-I', '-B', '-X', 'utf8', '-c',
                        'import sys, unittest; sys.path[:0] = sys.argv[1:3]; '
                        'unittest.main(module=None, argv=["packaged-team", "test_team", '
                        '"test_team_inbox", "test_team_tools", "test_team_routing", "test_team_views", '
                        '"test_voice", "test_voice_submission", "test_dictation", "test_announcements", '
                        '"test_receipts", "test_maintenance_resume"])',
                        str(bundle / 'app'), str(tests)], check=True, cwd=folder, timeout=1200)
        exercise(folder, bundle)
    print('通过 · 安装包、独占、旧页面、迁入、暂停、恢复、备份与回退', system)


if __name__ == '__main__':
    verify(Path(sys.argv[1]).resolve())
