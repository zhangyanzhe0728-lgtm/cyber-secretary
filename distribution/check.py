"""用可信源码内置的公钥验证下载文件，不执行下载包。"""
from pathlib import Path
import hashlib
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop.releases import verify


def check(path, manifest, system):
    if manifest.stat().st_size > 65536:
        raise ValueError('清单过大')
    entry = verify(manifest.read_bytes(), system)
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if (entry['file'], entry['size'], entry['sha256']) != (path.name, path.stat().st_size, actual):
        raise ValueError('文件名、大小或哈希与签名清单不符')
    print('通过', entry['version'], system, actual)


if __name__ == '__main__':
    if len(sys.argv) != 4 or sys.argv[1] not in ('windows-x64', 'macos-arm64', 'macos-x64'):
        sys.exit('check.py <平台> <ZIP> <updates.json>')
    check(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1])
