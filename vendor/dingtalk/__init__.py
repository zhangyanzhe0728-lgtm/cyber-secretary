"""项目内固定版本的钉钉命令行工具。"""

import os
from pathlib import Path
import sys

VERSION = '1.0.71'
EXECUTABLE = Path(__file__).with_name('dws.exe' if sys.platform == 'win32' else 'dws')


def installed():
    return EXECUTABLE.is_file() and os.access(EXECUTABLE, os.X_OK)
