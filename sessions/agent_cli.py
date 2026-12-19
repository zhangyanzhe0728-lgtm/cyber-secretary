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
    primary_queue = False  # 保留旧安装的目录与投递标识，和新事件由谁处理相互独立。
    native_threads = False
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


class LocalCLI(AgentCLI):
    """按轮启动的本机 CLI，登录检测与是否可执行工具分开声明。"""
    install_url: str
    login_hint: str

    def check_access(self, cancel):
        self.check()

    def authorize(self, cancel):
        raise ConnectionIssue('login')

    @abstractmethod
    def check(self) -> None:
        """仅握手，不提交用户正文。失败抛出 ConnectionIssue。"""


class ToolCLI(LocalCLI):
    """只连接工作台提供的工具，调用校验、持久队列和事项归属由工作台维护。"""
    text_only = False

    def open_session(self, config, directory):
        from .tool_session import ToolSession
        return ToolSession(config, directory, self)

    @abstractmethod
    def run_turn(self, prompt, before_send, cancel, timeout, tools):
        """工具授权仅当轮有效。提交前调用 before_send，收到明确结束后返回。"""


class TextCLI(LocalCLI):
    """纯对话适配器。复用相同的规则、队列和回执，永不取得工作台的工具桥。"""
    text_only = True

    def open_session(self, config, directory):
        from .text_session import TextSession
        return TextSession(config, directory, self)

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
            'restricted': '本轮未授权该操作，已拒绝。',
            'tools': '未完成本轮规则查询或工具请求，请核对工具记录和连接。',
            'disabled': '秘书已停用，未发送。',
        }[phase])
