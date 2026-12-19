"""工作台助手的适配契约。注册在启动装配处，网页只能选择已注册的标识。"""
from abc import ABC, abstractmethod
import threading
from typing import Callable

from .log import SessionLog


def registered():
    """本机可选适配器。构造实例不会连接模型、触发安装或读取当前账号。"""
    from .codex import CodexCLI
    from .codebuddy import CodeBuddy
    return [CodexCLI(), CodeBuddy()]


class Assistant(ABC):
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

    def profile(self):
        return {}

    def phase(self):
        # 支持工作台安装和登录的主助手先允许选择，再走原生首次接入。
        return 'installed' if self.installed() else 'missing'


class AgentCLI(Assistant):
    """本机程序，包括常驻原生线程和按轮调用的 CLI。"""


class TurnAssistant(Assistant):
    """单轮推理只消费本次工作台提供的上下文与授权。"""

    @abstractmethod
    def access(self, stopping):
        """检测接入状态。仅显式操作允许安装、登录或付费探测。"""

    def paused(self):
        return False


class LocalCLI(AgentCLI, TurnAssistant):
    """按轮启动的本机 CLI，登录检测与是否可执行工具分开声明。"""
    install_url: str
    login_hint: str

    def access(self, stopping):
        from .access import TextSetup
        return TextSetup(self, stopping)

    def check_access(self, cancel):
        self.check()

    def authorize(self, cancel):
        raise ConnectionIssue('login')

    @abstractmethod
    def check(self) -> None:
        """仅握手，不提交用户正文。失败抛出 ConnectionIssue。"""


class ToolAssistant(TurnAssistant):
    """只连接工作台提供的工具，调用校验、持久队列和事项归属由工作台维护。"""
    text_only = False
    output_types = ('text', 'image')

    def open_session(self, config, directory):
        from .tool_session import ToolSession
        return ToolSession(config, directory, self)

    @abstractmethod
    def run_turn(self, prompt, before_send, cancel, timeout, tools):
        """工具授权仅当轮有效。提交前调用 before_send，收到明确结束后返回。"""


class TextAssistant(TurnAssistant):
    """纯对话适配器。复用相同的规则、队列和回执，永不取得工作台的工具桥。"""
    text_only = True

    def open_session(self, config, directory):
        from .text_session import TextSession
        return TextSession(config, directory, self)

    @abstractmethod
    def complete(self, prompt: str, before_send: Callable[..., None], cancel: threading.Event) -> str:
        """发送前调用一次 before_send。仅凭明确结束回执返回文本或抛出 Cancelled。"""


class ToolCLI(LocalCLI, ToolAssistant):
    """通过独立进程调用工作台工具。"""


class TextCLI(LocalCLI, TextAssistant):
    """通过独立进程进行纯对话。"""


class Cancelled(Exception):
    """确定未发出或已收到原生取消回执。"""


class ConnectionIssue(RuntimeError):
    generation = None  # 适配器可在实际发起请求时绑定本次使用的凭据版本。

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
            'keyRequired': '模型密钥不可用，请在连接设置中重新验证。',
            'modelLimit': '模型 API 已达本机每日请求上限，已暂停调用。',
            'modelQuota': '模型服务限流或额度不足，请核对用量和余额。',
            'modelRequest': '模型服务未接受请求，请核对服务地址、模型和工具支持情况。',
            'modelNetwork': '模型服务连接失败，请检查地址、网络或服务状态。',
            'modelReply': '模型未按约定返回完整结果，请核对连接和工具调用记录。',
            'modelRounds': '本轮已达调用上限，请核对已执行的步骤。',
            'disabled': '秘书已停用，未发送。',
        }[phase])


class RejectedRequest(ConnectionIssue):
    """首个模型请求未建立连接或被明确拒绝，可由本人决定是否重试。"""
