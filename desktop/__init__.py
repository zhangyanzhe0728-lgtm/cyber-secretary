"""本机启动、工作区保护和发布包管理。与业务事件和助手实现分离。"""
from pathlib import Path

VERSION = '0.16.1'
REPOSITORY = 'zhangyanzhe0728-lgtm/cyber-secretary'
HOME = None


def tools():
    return HOME / 'tools' if HOME else Path(__file__).resolve().parents[1] / '.local'


def work():
    return HOME / 'work' if HOME else Path(__file__).resolve().parents[1]
