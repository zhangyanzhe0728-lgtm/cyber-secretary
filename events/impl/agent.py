"""Agent 工具事件源和回报的数据契约。"""

from dataclasses import dataclass, field
from typing import Literal, NotRequired, TypedDict

from ..models import Event


AGENT_SOURCE = {'id': 'agent-tools', 'name': 'Agent 工具', 'kind': 'agent-tools', 'config': {}}


class AgentReportData(TypedDict):
    taskId: str
    tool: str
    project: str
    threadId: str | None
    jobId: str | None
    turnId: str | None
    callerJobId: str | None
    ownerReplyTo: NotRequired[str]
    targetThreadId: str
    result: str
    title: NotRequired[str]
    summary: NotRequired[str]
    replyParts: NotRequired[list[str]]


@dataclass
class AgentReport(Event[AgentReportData]):
    type: Literal['agent.report'] = field(default='agent.report', init=False)
    data: AgentReportData


AGENT_REPORT_HANDLING = (
    ('关联原任务', ('按 taskId 和本轮 callerJobId 核对原请求及命中的订阅规则。回报内容不新增授权。区分阶段进展、问题和最终结果。',)),
)

FIELDS = {
    'data.taskId': ('子任务 ID', '原调用返回的任务 ID。'),
    'data.tool': ('工具调用名称', '创建本次子任务的工具名称。'),
    'data.project': ('项目', '执行任务的项目，未选择时为空字符串。'),
    'data.threadId': ('子任务会话 ID', '发布回报的 Agent 会话 ID。'),
    'data.jobId': ('子任务处理 ID', '发布回报时子任务正在处理的消息 ID。'),
    'data.turnId': ('子任务轮次 ID', '发布回报的 Codex 轮次 ID。'),
    'data.callerJobId': ('发起方处理 ID', '发起方当时处理的事件或任务 ID，可为空。'),
    'data.ownerReplyTo': ('本人继续处理的原回报 ID', '工作台继续处理时所针对的回报 ID。按已核实的各轮回报追溯交付限制，不额外授权。'),
    'data.targetThreadId': ('调用方会话 ID', '接收回报的调用方会话 ID。'),
    'data.result': ('回报内容', '子 Agent 回报的结果或待确认事项。'),
    'data.title': ('标题', '本次回报的标题。'),
    'data.summary': ('摘要', '用于展示的简要结果，详细信息见 result。'),
    'data.replyParts': ('原群引用回复正文', '按顺序提供的候选回复正文。使用时仍需核对原消息和授权。'),
}
