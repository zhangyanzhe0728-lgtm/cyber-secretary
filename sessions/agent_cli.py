"""工作台本地助手的适配契约。注册在启动装配处，网页只能选择已注册的标识。"""
from abc import ABC, abstractmethod
import threading
from typing import Callable

from .log import SessionLog


def registered():
    """本机可选适配器。构造实例不会连接模型、触发安装或读取当前账号。"""
    from .codex import CodexCLI
    from .codebuddy import CodeBuddy
    return [CodexCLI(), CodeBuddy()]


class AgentCLI(ABC):
    key: str
    label: str
    text_only: bool
    installer = None
    short_label = ''
    install_url = ''

    @abstractmethod
    def installed(self) -> bool:
        """只检查程序是否存在，不能启动、安装或授权。"""

    @abstractmethod
    def open_session(self, config, directory) -> SessionLog:
        """装配本机持久会话。程序与账号检测留给连接操作。"""

    def phase(self):
        # 支持工作台安装和登录的主助手先允许选择，再走原生首次接入。
        return 'installed' if self.installed() else 'missing'


class TextCLI(AgentCLI):
    """纯对话适配器。复用相同的规则、队列和回执，永不取得工作台的工具桥。"""
    text_only = True
    install_url: str
    login_hint: str

    def open_session(self, config, directory):
        from .text_session import TextSession
        return TextSession(config, directory, self)

    def check_access(self, cancel):
        self.check()

    def authorize(self, cancel):
        raise ConnectionIssue('login')

    @abstractmethod
    def check(self) -> None:
        """仅握手，不提交用户正文。失败抛出 ConnectionIssue。"""

    @abstractmethod
    def complete(self, prompt: str, before_send: Callable[[], None], cancel: threading.Event) -> str:
        """发送前调用一次 before_send。仅凭明确结束回执返回文本或抛出 Cancelled。"""


class Cancelled(Exception):
    """确定未发出或已收到原生取消回执。"""


class ConnectionIssue(RuntimeError):
    def __init__(self, phase):
        self.phase = phase
        super().__init__({
            'missing': '未找到命令行工具，请在连接设置中查看安装方式。',
            'login': '请在官方客户端完成登录后重新检测。',
            'launch': '程序启动失败，请检查本机安装和运行环境。',
            'protocol': '会话连接中断或版本不兼容，请核对连接设置。',
            'timeout': '等待会话回复超时。',
            'incomplete': '未收到完整的文字回复。',
            'restricted': '仅允许文字对话，已拒绝其他操作。',
        }[phase])
