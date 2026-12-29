"""在目标平台构建自带解释器的安装包。只放入 Git 跟踪且列入清单的程序文件。"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop import VERSION
from desktop.releases import PROTOCOL, asset, interpreter, prefix, target

PYTHON = '3.12.16'
STAMP = '20261215'
NOTICES = '05b0f102c23732e11ebeab2a65e5e16c378cd786eaf59c4337772ec15f023fb0'
BUILDS = {
    'windows-x64': ('x86_64-pc-windows-msvc', '51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da'),
    'macos-arm64': ('aarch64-apple-darwin', '608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255'),
    'macos-x64': ('x86_64-apple-darwin', 'c6383b7e07bfda82bde259e716b1a66b57e794601bc883c4a60a14d5685fa995'),
}
SOURCES = {'main.py', 'configuration.py', 'desktop_host.py', 'guide.py', 'LICENSE', 'THIRD_PARTY.md',
           'CAPABILITIES.md', 'AGENTS.md', 'AGENT_SETUP.md', 'ARCHITECTURE.md', 'README.md', 'SECURITY.md',
           'CONTRIBUTING.md', 'EXTENDING.md', 'distribution/README.md', 'distribution/check.py',
           'distribution/windows.txt', 'distribution/macos.txt', 'distribution/macos-intel-build.txt'}
PACKAGES = {'desktop', 'web', 'events', 'guides', 'examples', 'integrations', 'sessions', 'vendor', 'inbox'}
ALLOWED = {'.py', '.css', '.js', '.json', '.html', '.md'}


def unpack(runtime, system, bundle):
    triple, expected = BUILDS[system]
    archive = f'cpython-{PYTHON}+{STAMP}-{triple}-install_only_stripped.tar.gz'
    if runtime is None:
        remote = f'https://github.com/astral-sh/python-build-standalone/releases/download/{STAMP}/{archive}'
        with urlopen(remote, timeout=180) as source, tempfile.TemporaryFile() as cached:
            shutil.copyfileobj(source, cached)
            cached.seek(0)
            extract(cached, expected, bundle)
    else:
        with runtime.open('rb') as cached:
            extract(cached, expected, bundle)


def extract(stream, expected, bundle):
    if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
        raise ValueError('解释器与构建清单不符')
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode='r:gz') as package:
        package.extractall(path=bundle, filter='data')


def licenses(runtime):
    """精简版解释器未附带全部依赖声明，补齐同一上游标签的许可文件。"""
    remote = 'https://codeload.github.com/astral-sh/python-build-standalone/tar.gz/refs/tags/' + STAMP
    with urlopen(remote, timeout=60) as response:
        raw = response.read(4 << 20)
    if hashlib.sha256(raw).hexdigest() != NOTICES:
        raise ValueError('请核对上游许可文件归档')
    directory = runtime / 'third-party-notices'
    directory.mkdir()
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tar:
        for item in tar:
            name = item.name.split('/')
            if len(name) != 2 or not item.isfile() or not (name[1].startswith('LICENSE') or name[1] == 'python-licenses.rst'):
                continue
            with tar.extractfile(item) as source:
                (directory / name[1]).write_bytes(source.read())
    for notice in ('LICENSE', 'LICENSE.openssl-3.txt', 'LICENSE.cpython.txt', 'python-licenses.rst'):
        if not (directory / notice).stat().st_size:
            raise ValueError('发行包缺少上游许可')


def prepare(bundle, system, archive):
    # 安装只发生在临时目录，不使用系统解释器的 site-packages 或开发机的虚拟环境。
    unpack(archive, system, bundle)
    licenses(bundle / 'python')
    python = interpreter(bundle)
    lockfile = ROOT / 'distribution' / (system.split('-')[0] + '.txt')
    pip = [str(python), '-I', '-B', '-m', 'pip', '--disable-pip-version-check']
    install = [*pip, 'install', '--require-hashes', '--only-binary=:all:', '--no-compile', '--no-warn-script-location']
    env = os.environ.copy()
    if system == 'macos-x64':
        # 上游不再提供 Intel wheel。只允许这个包使用锁定的源码，在临时解释器中静态链接。
        openssl = subprocess.check_output(['brew', '--prefix', 'openssl@3'], text=True).strip()
        env.update(OPENSSL_STATIC='1', OPENSSL_DIR=openssl, MACOSX_DEPLOYMENT_TARGET='13.0',
                   PATH=str(python.parent) + os.pathsep + env['PATH'])
        subprocess.run([*install, '-r', str(ROOT / 'distribution/macos-intel-build.txt')],
                       check=True, cwd=bundle, env=env)
        install.extend(['--no-binary=cryptography', '--no-cache-dir', '--no-build-isolation'])
    subprocess.run([*install, '-r', str(lockfile)], check=True, cwd=bundle, env=env)
    if system == 'macos-x64':
        subprocess.run([*pip, 'uninstall', '-y', 'maturin', 'setuptools'], check=True, cwd=bundle)
    subprocess.run([*pip, 'check'], check=True, cwd=bundle)


def sources(app):
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode('utf-8').split('\0')
    for name in filter(None, tracked):
        rel = Path(name)
        if name not in SOURCES and rel.parts[0] not in PACKAGES:
            continue
        if name not in SOURCES and name != 'inbox/notify.ps1' and rel.suffix not in ALLOWED:
            raise ValueError('请先核对新增的程序资源 ' + name)
        if (any(part.startswith('.') or part in ('__pycache__', 'data', 'secrets') for part in rel.parts)
                or rel.name in ('config.json', 'credentials.json') or (ROOT / rel).is_symlink()):
            raise ValueError('禁止打包本机文件 ' + name)
        (app / rel).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / rel, app / rel)
    if not all((app / name).is_file() for name in SOURCES):
        raise ValueError('程序清单不完整，请先核对 Git 文件。')


def launcher(staging, system):
    if system == 'windows-x64':
        path = staging / 'CyberSecretary/启动赛博秘书.cmd'
        path.write_text('@echo off\nsetlocal DisableDelayedExpansion\ncd /d "%~dp0"\n'
                        '"%~dp0python\\python.exe" -I -B -X utf8 "%~dp0app\\desktop_host.py"\n'
                        'if errorlevel 1 pause\n', encoding='ascii', newline='\r\n')
        return
    app = staging / 'CyberSecretary.app'
    root = app / 'Contents'
    executable = root / 'MacOS/CyberSecretary'
    executable.parent.mkdir()
    metadata = dict(CFBundleName='CyberSecretary', CFBundleDisplayName='赛博秘书',
                    CFBundleExecutable=executable.name, CFBundlePackageType='APPL',
                    CFBundleIdentifier='io.github.zhangyanzhe0728-lgtm.cyber-secretary',
                    CFBundleInfoDictionaryVersion='6.0', CFBundleVersion=VERSION,
                    CFBundleShortVersionString=VERSION, LSUIElement=True, LSMinimumSystemVersion='13.0')
    (root / 'Info.plist').write_bytes(plistlib.dumps(metadata))
    subprocess.run(['/usr/bin/clang', '-Wall', '-Werror', '-mmacosx-version-min=13.0',
                    str(ROOT / 'distribution/macos.c'), '-o', str(executable)], check=True)


def package(staging, output, system):
    bundle = staging / prefix(system)
    runtime = bundle / 'python'
    with zipfile.ZipFile(output, 'x', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(staging.rglob('*')):
            if not path.is_file():
                continue
            if path.is_relative_to(runtime):
                rel = path.relative_to(runtime)
                # 不分发写有构建机解释器绝对路径的 pip 入口或开发文件。
                if (rel.parts[0] in ('Scripts', 'include', 'libs', 'share')
                        or rel.parts[0] == 'bin' and rel.as_posix() != 'bin/python3.12'
                        or '__pycache__' in rel.parts or rel.suffix in ('.pyc', '.pyo', '.a')):
                    continue
                if not path.resolve().is_relative_to(runtime.resolve()):
                    raise ValueError('解释器链接超出安装包目录')
            # 普通文件也用于运行时库的内部别名。客户端更新无需创建符号链接。
            archive.write(path, path.relative_to(staging).as_posix())


def build(output, archive=None):
    system = target()
    output.mkdir(exist_ok=True, parents=True)
    destination = output / asset(VERSION, system)
    with tempfile.TemporaryDirectory(prefix='cs-') as temp:
        staging = Path(temp)
        bundle = staging / prefix(system)
        bundle.mkdir(parents=True)
        prepare(bundle, system, archive)
        sources(bundle / 'app')
        (bundle / 'bundle.json').write_text(json.dumps(dict(version=VERSION, platform=system, protocol=PROTOCOL)), 'utf-8')
        launcher(staging, system)
        package(staging, destination, system)
    with destination.open('rb') as built:
        print(destination.name, hashlib.file_digest(built, 'sha256').hexdigest())


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path, help='可选，使用已下载的同一份官方解释器归档')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.output.resolve(), args.runtime.resolve() if args.runtime else None)
