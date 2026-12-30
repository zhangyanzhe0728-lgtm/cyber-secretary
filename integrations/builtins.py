"""项目能力装配处。新增本地能力在这里注册，运行层通过注册信息调用。"""
from events.adapters import register_tool
from inbox import tools as inbox_tools
from . import dingtalk_notices, chat_setup, case_tools, voice_queries


def register():
    inbox_tools.register()
    case_tools.register()
    voice_queries.register()
    chat_setup.register()
    register_tool(dingtalk_notices.TOOL, dingtalk_notices.send, contextual=True, scoped=True)
    register_tool(dingtalk_notices.SELF_TOOL, dingtalk_notices.send_self, contextual=True, scoped=True)
