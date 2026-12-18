"""本机 CLI 共用的校验安装器。发行包、版本和摘要均由适配器固定。"""
import hashlib
import os
from pathlib import Path
import platform
import secrets
import stat
import sys
import tarfile
import tempfile
import time
from urllib.request import HTTPRedirectHandler
import zipfile


CHUNK = 256 * 1024


class MissingCLI(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def current(packages):
    cpu = platform.machine().lower()
    arch = {'x86_64': 'x64', 'amd64': 'x64', 'aarch64': 'arm64'}.get(cpu, cpu)
    return packages.get((sys.platform, arch))


def installed(package):
    if package:
        path = package.directory / package.executable
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _check(cancel):
    if cancel.is_set():
        raise InterruptedError('已取消安装')


def _download(package, archive, cancel, progress, opener):
    digest = hashlib.new(package.algorithm)
    total = 0
    deadline = time.monotonic() + 600
    with opener(_NoRedirect()).open(package.url, timeout=30) as response, archive.open('xb') as output:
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
    if total != package.size or digest.digest() != package.digest:
        raise ValueError('发行包校验失败')


def _write(directory, name, mode, content, cancel):
    parts = name.split('/')
    if any(p in ('', '.', '..') or '\\' in p or ':' in p for p in parts):
        raise ValueError('非预期的发行包文件')
    path = directory.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as output:
        while chunk := content.read(CHUNK):
            _check(cancel)
            output.write(chunk)
    if os.name != 'nt':
        path.chmod(0o755 if mode & 0o111 else 0o644)


def _unpack(archive, directory, package, cancel):
    # 核对完整包摘要后才解包。只还原普通文件，不跟随链接或执行安装脚本。
    if package.url.endswith('.zip'):
        with zipfile.ZipFile(archive) as contents:
            for item in contents.infolist():
                _check(cancel)
                mode = item.external_attr >> 16
                if item.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise ValueError('非预期的发行包文件')
                with contents.open(item) as content:
                    _write(directory, item.filename, mode, content, cancel)
    else:
        with tarfile.open(archive, 'r|gz') as contents:
            for item in contents:
                _check(cancel)
                if not item.isfile() or not item.name.startswith(package.prefix):
                    raise ValueError('非预期的发行包文件')
                with contents.extractfile(item) as content:
                    _write(directory, item.name[len(package.prefix):], item.mode, content, cancel)
    program = directory / package.executable
    if not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError('未找到发行包的可执行文件')


def install(package, cancel, progress, opener):
    if not package:
        raise ValueError('当前平台需要手动安装 CLI')
    _check(cancel)
    if installed(package):
        return
    root = package.directory.parent
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix='install-') as staging:
        archive = Path(staging) / 'download'
        directory = Path(staging) / 'package'
        _download(package, archive, cancel, progress, opener)
        _unpack(archive, directory, package, cancel)
        _check(cancel)
        if installed(package):
            return
        if package.directory.exists():
            backup = root / (package.directory.name + '-incomplete-' + secrets.token_hex(6))
            package.directory.rename(backup)
        directory.rename(package.directory)
