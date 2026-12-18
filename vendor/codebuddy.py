"""按需下载腾讯官方独立发行包。保留原生目录，无需另装 Node 或编辑 PATH。"""
from dataclasses import dataclass
from pathlib import Path
from urllib.request import build_opener

from . import native


VERSION = '2.191.3'
ROOT = Path(__file__).resolve().parents[1] / '.local' / 'codebuddy'
RELEASES = 'https://acc-1258344699.cos.accelerate.myqcloud.com/@tencent-ai/codebuddy-code/releases'


@dataclass(frozen=True)
class Package:
    platform: str
    size: int
    integrity: str
    algorithm = 'sha256'
    prefix = ''

    @property
    def digest(self):
        return bytes.fromhex(self.integrity)

    @property
    def url(self):
        ext = 'zip' if self.platform.startswith('Windows') else 'tar.gz'
        return f'{RELEASES}/download/{VERSION}/codebuddy-code_{self.platform}.{ext}'

    @property
    def directory(self):
        return ROOT / f'{VERSION}-{self.platform}'

    @property
    def executable(self):
        return Path('codebuddy.exe' if self.platform.startswith('Windows') else 'codebuddy')


# 完整版归档，SHA-256 取自同一版本的 checksums.txt。
PACKAGES = {
    ('win32', 'x64'): Package('Windows_x86_64', 103491631,
        'd3266ba736534c54efe33fa060c0efad254ede4455d0a7d87653d3153e45ab80'),
    ('darwin', 'arm64'): Package('Darwin_arm64', 86175904,
        '0e1167868c64173d06842ec3d689dae3b22d91fe77e12c7cdb773b75e9f55655'),
    ('darwin', 'x64'): Package('Darwin_x86_64', 89571898,
        'b916603845c91c5f00b2901b54745244283ae5ea488eaa66f38057fc420d9cc1'),
}


def current_package():
    return native.current(PACKAGES)


def installed():
    return native.installed(current_package())


def install(cancel, progress):
    native.install(current_package(), cancel, progress, build_opener)
