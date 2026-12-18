"""本机 Codex CLI 的识别和按需安装。只接受锁定的官方原生发行包。"""
from base64 import b64decode
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import secrets
import sys
import tarfile
import tempfile
import time
from urllib.request import build_opener, HTTPRedirectHandler


VERSION = '0.179.0'
ROOT = Path(__file__).resolve().parents[1] / '.local' / 'codex'
CHUNK = 256 * 1024


class MissingCLI(RuntimeError):
    pass


@dataclass(frozen=True)
class Package:
    platform: str
    target: str
    size: int
    integrity: str

    @property
    def url(self):
        return f'https://registry.npmjs.org/@openai/codex/-/codex-{VERSION}-{self.platform}.tgz'

    @property
    def directory(self):
        return ROOT / f'{VERSION}-{self.platform}'

    @property
    def executable(self):
        name = 'codex.exe' if self.platform.startswith('win32') else 'codex'
        return Path('vendor') / self.target / 'bin' / name


# @openai/codex 的平台包。版本、字节数和 npm dist.integrity 一起更新。
PACKAGES = {
    ('win32', 'x64'): Package('win32-x64', 'x86_64-pc-windows-msvc', 171569812,
        '+5PWoSzczP4pq5IiBTSSyQme0kbpYBRYqKbpZ8lxkH3InEa93WlHhYEAJ/yWem1zE2/YboHeF4hgoSC8Aj+mdg=='),
    ('darwin', 'arm64'): Package('darwin-arm64', 'aarch64-apple-darwin', 146070789,
        'JOzMa/uSwC1HH4qnyNtWF9Mr5cwjF1ZEyC+JlahIja13aBw8K1rEKdSJhYSUddG2aprUwlaIPHAtjs8QSQjnMg=='),
    ('darwin', 'x64'): Package('darwin-x64', 'x86_64-apple-darwin', 157476698,
        'k0UcN5+YNcOD7MsRSP8mhhKRid82/rRrsIRgEmxRv2rm6pek7rOQVFe7uwWyCLpQPQt+H2xpKC+u1oYSHaNSkQ=='),
}


def current_package():
    cpu = platform.machine().lower()
    arch = {'x86_64': 'x64', 'amd64': 'x64', 'aarch64': 'arm64'}.get(cpu, cpu)
    return PACKAGES.get((sys.platform, arch))


def installed():
    package = current_package()
    if package:
        path = package.directory / package.executable
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _check(cancel):
    if cancel.is_set():
        raise InterruptedError('已取消安装')


def _download(package, archive, cancel, progress):
    digest = hashlib.sha512()
    total = 0
    deadline = time.monotonic() + 600
    with build_opener(_NoRedirect()).open(package.url, timeout=30) as response, archive.open('xb') as output:
        while True:
            _check(cancel)
            if time.monotonic() > deadline:
                raise TimeoutError('下载超时')
            chunk = response.read1(CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > package.size:
                raise ValueError('下载大小不符')
            digest.update(chunk)
            output.write(chunk)
            progress(total * 100 // package.size)
    if total != package.size or digest.digest() != b64decode(package.integrity, validate=True):
        raise ValueError('发行包校验失败')


def _unpack(archive, directory, package, cancel):
    # 已核对完整包摘要。保留原生辅助程序、相对布局及上游声明，不执行包内安装脚本。
    with tarfile.open(archive, 'r|gz') as tar:
        for item in tar:
            _check(cancel)
            parts = item.name.split('/')
            if (not item.isfile() or len(parts) < 2 or parts[0] != 'package'
                    or any(p in ('', '.', '..') or '\\' in p or ':' in p for p in parts)):
                raise ValueError('非预期的发行包文件')
            path = directory.joinpath(*parts[1:])
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as content, path.open('xb') as output:
                while chunk := content.read(CHUNK):
                    _check(cancel)
                    output.write(chunk)
            if os.name != 'nt':
                path.chmod(0o755 if item.mode & 0o111 else 0o644)
    program = directory / package.executable
    if not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError('未找到发行包的可执行文件')


def install(cancel, progress):
    package = current_package()
    if not package:
        raise ValueError('此系统请手动安装 Codex CLI')
    _check(cancel)
    if installed():
        return
    ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix='install-') as staging:
        archive = Path(staging) / 'codex.tgz'
        directory = Path(staging) / 'package'
        _download(package, archive, cancel, progress)
        _unpack(archive, directory, package, cancel)
        _check(cancel)
        # 同盘发布完整目录。已有有效副本时直接复用，不改 PATH 或系统安装。
        if installed():
            return
        if package.directory.exists():
            # 旧副本可能被部分清理。新包就绪后才保留旧目录并切换，绝不递归删除。
            backup = ROOT / (package.directory.name + '-incomplete-' + secrets.token_hex(6))
            package.directory.rename(backup)
        directory.rename(package.directory)
