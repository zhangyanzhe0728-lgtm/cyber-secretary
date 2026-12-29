"""项目内固定版本的钉钉命令行工具。"""

import os
from pathlib import Path
import sys
import desktop

VERSION = '1.0.71'
DIRECTORY = desktop.tools() / 'dingtalk' if desktop.HOME else Path(__file__).parent
EXECUTABLE = DIRECTORY / ('dws.exe' if sys.platform == 'win32' else 'dws')


def installed():
    return EXECUTABLE.is_file() and os.access(EXECUTABLE, os.X_OK)
