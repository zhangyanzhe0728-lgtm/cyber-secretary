"""按操作系统和架构下载固定版本的钉钉 CLI，校验后只安装约定的三个普通文件。"""
import hashlib
from io import BytesIO
import os
from pathlib import Path
import platform
import sys
import tarfile
from tempfile import NamedTemporaryFile
from urllib.request import urlopen
from zipfile import ZipFile

from . import EXECUTABLE, VERSION

BASE = f'https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/download/v{VERSION}'
PACKAGES = {
    'dws-windows-amd64.zip': '8d9e0f00d7f58104bbf523bde55fa3517086b1396ce3412d4a6b86ddb895bd56',
    'dws-darwin-arm64.tar.gz': '9f6a33341bdcdeace1110c5067c0f54ab059037e26fd8b15258ce307c4ac7897',
    'dws-darwin-amd64.tar.gz': '15bdb5c6367ee4d61081d5162a2973e954193a6671f65596d16606ae72289796',
}


def asset(system, machine):
    arch = {'amd64':'amd64', 'x86_64':'amd64', 'arm64':'arm64', 'aarch64':'arm64'}.get(machine.lower())
    name = f'dws-windows-{arch}.zip' if system == 'win32' else f'dws-{system}-{arch}.tar.gz'
    if name not in PACKAGES:
        raise RuntimeError('钉钉 CLI 自动安装支持 Windows x64、macOS Apple 芯片和 Intel x64')
    return name


def install_archive(archive, name, target):
    if hashlib.sha256(archive).hexdigest() != PACKAGES[name]:
        raise ValueError('钉钉工具校验失败，未安装')
    names = ('LICENSE', 'NOTICE', target.name)
    payload = {}
    if name.endswith('.zip'):
        with ZipFile(BytesIO(archive)) as package:
            payload = {key: package.read(key) for key in names}
    else:
        with tarfile.open(fileobj=BytesIO(archive), mode='r:gz') as package:
            for member in package:
                key = member.name.removeprefix('./')
                if key in names:
                    if not member.isfile() or key in payload:
                        raise ValueError('安装包包含无效文件')
                    payload[key] = package.extractfile(member).read()
    if not all(payload.get(key) for key in names):
        raise ValueError('安装包缺少必要文件')
    for key in names:
        output = NamedTemporaryFile(dir=target.parent, delete=False)
        temp = Path(output.name)
        try:
            with output:
                output.write(payload[key])
            if os.name != 'nt':
                temp.chmod(0o755 if key == target.name else 0o644)
            os.replace(temp, target.with_name(key))
        finally:
            temp.unlink(missing_ok=True)


def install():
    EXECUTABLE.parent.mkdir(parents=True, exist_ok=True)
    name = asset(sys.platform, platform.machine())
    print(f'正在下载钉钉 CLI {VERSION} ({name})…', flush=True)
    with urlopen(f'{BASE}/{name}', timeout=60) as response:
        archive = response.read()
    install_archive(archive, name, EXECUTABLE)
    print(f'已安装到 {EXECUTABLE}')


if __name__ == '__main__':
    install()
