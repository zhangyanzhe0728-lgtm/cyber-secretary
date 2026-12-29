"""发行包入口。只在本机固定用户目录启动，工作进程的参数经父进程管道下发。"""
import json
import re
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))

import desktop
from desktop.launcher import checked_data, run, user_home
from desktop.lease import exclusive
from desktop.releases import bundle_info, target
from desktop.storage import validate_workspace


def check():
    if sqlite3.sqlite_version_info < (3, 38) or bundle_info(APP.parent)['version'] != desktop.VERSION:
        raise ValueError('程序包与运行环境不匹配。')
    # 延后导入。工作进程必须先确定可写的工作目录和工具目录。
    import main
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from desktop.releases import PUBLIC_KEY
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY))
    from web.server import STATIC
    from integrations.workflows import examples
    examples()
    html = (STATIC / 'index.html').read_text('utf-8')
    assets = set(re.findall(r'(?:src|href)="/([^"/]+\.(?:js|css))"', html))
    if not {'app.js', 'connectors.js', 'version.js', 'version.css', 'team.js', 'team.css'} <= assets:
        raise ValueError('页面入口不完整。')
    for name in assets:
        if not (STATIC / name).is_file() or not (STATIC / name).stat().st_size:
            raise ValueError('页面文件不完整。')
    return main


def serve():
    control, sys.stdout = sys.stdout, sys.stderr
    setup = json.loads(sys.stdin.readline(65536))
    desktop.HOME = home = Path(setup['home']).resolve(strict=True)
    data = checked_data(home, setup['state'])
    port = setup['port']
    with exclusive(data):
        validate_workspace(data)
        main = check()
        from desktop.service import Maintenance
        maintenance = Maintenance(home, setup['state'], control)
        try:
            server = main.WorkspaceServer(('127.0.0.1', 8876 if port is None else port), None)
        except OSError:
            if port is not None:
                raise
            server = main.WorkspaceServer(('127.0.0.1', 0), None)
        with server:
            args = SimpleNamespace(config=data / 'config.json', open=False)
            main.serve(args, server, maintenance)
    print(json.dumps(maintenance.command or {'action': 'quit'}), file=control, flush=True)


def launch():
    if sys.argv[1:] == ['--service']:
        serve()
    elif sys.argv[1:] == ['--check']:
        check()
        print(desktop.VERSION, target())
    elif not sys.argv[1:]:
        run(user_home(), APP.parent)
    else:
        raise ValueError('请选择随包提供的启动程序。')


if __name__ == '__main__':
    try:
        launch()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError, TypeError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else '请核对原数据、目录权限、磁盘空间和程序完整性。'
        print('启动未完成。' + message, file=sys.stderr)
        if sys.platform == 'darwin' and not sys.argv[1:]:
            import subprocess
            subprocess.run(['/usr/bin/osascript', '-e', 'on run argv',
                            '-e', 'display alert "赛博秘书未启动" message (item 1 of argv)',
                            '-e', 'end run', '--', message[:300]], check=False)
        sys.exit(1)
