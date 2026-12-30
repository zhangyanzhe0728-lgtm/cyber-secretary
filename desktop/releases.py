"""只接受指定仓库发布的、由内置公钥验证的跨平台更新。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import sys
import tempfile
import time
from zipfile import BadZipFile, ZipFile

from . import REPOSITORY, VERSION
from .lease import plain

PUBLIC_KEY = 'c996ccd3631a0e56d11049d08bcc055fca4e3066ad440a98abb12b3523955783'
ORIGIN = f'https://github.com/{REPOSITORY}/releases'
MAX_DOWNLOAD = 256 << 20
PROTOCOL = 1


def target():
    machine = platform.machine().lower()
    platforms = {('win32', 'amd64'): 'windows-x64', ('win32', 'x86_64'): 'windows-x64',
                 ('darwin', 'x86_64'): 'macos-x64', ('darwin', 'arm64'): 'macos-arm64'}
    if (sys.platform, machine) not in platforms:
        raise ValueError('此系统请使用源码版。')
    return platforms[sys.platform, machine]


def asset(version, system):
    return f'cyber-secretary-{version}-{system}.zip'


def prefix(system):
    return 'CyberSecretary/' if system == 'windows-x64' else 'CyberSecretary.app/Contents/Resources/'


def interpreter(bundle):
    return bundle / 'python' / ('python.exe' if os.name == 'nt' else 'bin/python3.12')


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r'(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){2}', value):
        raise ValueError('版本格式无法识别。')
    return tuple(map(int, value.split('.')))


def verify(raw, system):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    try:
        envelope = json.loads(raw)
        info = envelope['release']
        payload = json.dumps(info, separators=(',', ':'), sort_keys=True).encode('ascii')
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY)).verify(
            bytes.fromhex(envelope['signature']), payload)
        version = info['version']
        version_tuple(version)
        entry = info['files'][system]
        if (info['repository'] != REPOSITORY or type(info['protocol']) is not int or info['protocol'] != PROTOCOL
                or set(entry) != {'file', 'sha256', 'size'}
                or entry['file'] != asset(version, system)
                or not re.fullmatch('[0-9a-f]{64}', entry['sha256'])
                or type(entry['size']) is not int or not 0 < entry['size'] <= MAX_DOWNLOAD):
            raise ValueError
        return dict(version=version, **entry)
    except (InvalidSignature, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError('无法核实更新签名、版本或平台。未安装任何文件。') from exc


@contextmanager
def fetch(url):
    import httpx
    with httpx.Client(timeout=30, max_redirects=5) as client:
        for _ in range(6):
            with client.stream('GET', url, headers={'Accept-Encoding': 'identity'}) as response:
                if response.is_redirect and response.next_request:
                    url = response.next_request.url
                    if url.scheme != 'https' or url.host not in (
                            'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'):
                        raise ValueError('更新地址不符合预期。')
                    continue
                response.raise_for_status()
                yield response.iter_bytes(256 << 10)
                return
        raise ValueError('更新地址重定向次数过多。')


def latest():
    raw = bytearray()
    with fetch(f'{ORIGIN}/latest/download/updates.json') as stream:
        for block in stream:
            raw.extend(block)
            if len(raw) > 65536:
                raise ValueError('版本说明过大。')
    return verify(raw, target())


def extract(archive, directory, system, *, files=None):
    """只解压包内程序和解释器，拒绝链接、特殊文件、路径别名与超量展开。"""
    root = prefix(system)
    unpacked = 0
    with ZipFile(archive) as package:
        for member in package.infolist():
            if member.orig_filename != member.filename:
                raise ValueError('更新包文件名不一致。')
            if not member.filename.startswith(root) or member.is_dir():
                continue
            name = member.filename[len(root):]
            if system == 'windows-x64' and name == '启动赛博秘书.cmd':
                # 首次入口始终位于用户解压的目录，更新只安装受管理的程序和运行时。
                continue
            parts = name.split('/')
            mode = member.external_attr >> 16
            unpacked += member.file_size
            if (unpacked > 1400 << 20 or len(parts) > 48 or parts[0] not in ('app', 'python', 'bundle.json')
                    or '\\' in name or ':' in name or PurePosixPath(name).is_absolute()
                    or any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in parts)
                    or stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
                raise ValueError('更新包目录异常。')
            path = directory.joinpath(*parts)
            if os.name == 'nt' and any(Path(p).is_reserved() for p in parts):
                raise ValueError('文件名无效。')
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with package.open(member) as source, path.open('xb') as out:
                # 直接记录已验签归档的内容，不能在解包后以目录里的现状作可信基线。
                if files is None:
                    shutil.copyfileobj(source, out, 1 << 20)
                else:
                    digest = hashlib.sha256()
                    while block := source.read(1 << 20):
                        digest.update(block)
                        out.write(block)
                    files[Path(*parts)] = (member.file_size, bool(mode & 0o111), digest.digest())
            path.chmod(0o700 if mode & 0o111 else 0o600)


def bundle_info(folder):
    meta = json.loads((folder / 'bundle.json').read_text('utf-8'))
    version_tuple(meta['version'])
    if (meta['protocol'] != PROTOCOL or meta['platform'] != target() or not interpreter(folder).is_file()
            or not (folder / 'app' / 'desktop_host.py').is_file()):
        raise ValueError('此版本与当前平台或工作台数据格式不兼容。')
    return meta


def verify_staged(folder, release, files):
    """校验进程内记录的原安装内容。拒绝新增文件、链接、缺失文件与平台变化。"""
    error = '待安装的程序已变化，请重新检查更新。'
    if not files or version_tuple(release['version']) <= version_tuple(VERSION):
        raise ValueError(error)
    plain(folder.parent.parent)
    device = plain(folder.parent).st_dev
    directories = {p for name in files for p in name.parents}
    seen = set()
    todo = [folder]
    while todo:
        current = todo.pop()
        if plain(current).st_dev != device or current.relative_to(folder) not in directories:
            raise ValueError(error)
        for path in current.iterdir():
            info = plain(path)
            if stat.S_ISDIR(info.st_mode):
                todo.append(path)
                continue
            relative = path.relative_to(folder)
            if info.st_dev != device or relative not in files:
                raise ValueError(error)
            size, executable, digest = files[relative]
            if (info.st_size != size or
                    os.name == 'posix' and stat.S_IMODE(info.st_mode) != (0o700 if executable else 0o600)):
                raise ValueError(error)
            with path.open('rb') as stream:
                if (not os.path.samestat(info, os.fstat(stream.fileno()))
                        or hashlib.file_digest(stream, 'sha256').digest() != digest):
                    raise ValueError(error)
            seen.add(relative)
    if seen != files.keys() or bundle_info(folder)['version'] != release['version']:
        raise ValueError(error)


def download(home, release, *, files=None):
    if version_tuple(release['version']) <= version_tuple(VERSION):
        raise ValueError('请先重新检查更新。')
    path = home / 'versions'
    plain(home)
    plain(path)
    with tempfile.TemporaryFile(dir=path) as archive:
        digest = hashlib.sha256()
        start = time.monotonic()
        with fetch(f"{ORIGIN}/download/v{release['version']}/{release['file']}") as stream:
            for block in stream:
                if archive.tell() + len(block) > release['size'] or time.monotonic() - start > 600:
                    raise ValueError('下载超时或包大小不匹配。')
                archive.write(block)
                digest.update(block)
        if archive.tell() != release['size'] or digest.hexdigest() != release['sha256']:
            raise ValueError('更新文件不完整，未安装。')
        if shutil.disk_usage(path).free < (500 << 20):
            raise ValueError('请为安装和备份留出足够的本机空间。')
        folder = Path(tempfile.mkdtemp(prefix='build-', dir=path))
        try:
            extract(archive, folder, target(), files=files)
            if bundle_info(folder)['version'] != release['version']:
                raise ValueError('程序版本与发布清单不一致。')
            return folder.name
        except (OSError, KeyError, BadZipFile, ValueError, TypeError):
            shutil.rmtree(folder, ignore_errors=True)
            raise
