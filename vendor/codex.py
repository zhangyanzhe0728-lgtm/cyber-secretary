"""本机 Codex CLI 的识别和按需安装。只接受锁定的官方原生发行包。"""
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path
from urllib.request import build_opener

from . import native


VERSION = '0.179.0'
ROOT = Path(__file__).resolve().parents[1] / '.local' / 'codex'


MissingCLI = native.MissingCLI


@dataclass(frozen=True)
class Package:
    platform: str
    target: str
    size: int
    integrity: str
    algorithm = 'sha512'
    prefix = 'package/'

    @property
    def digest(self):
        return b64decode(self.integrity, validate=True)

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
    return native.current(PACKAGES)


def installed():
    return native.installed(current_package())


def install(cancel, progress):
    native.install(current_package(), cancel, progress, build_opener)
