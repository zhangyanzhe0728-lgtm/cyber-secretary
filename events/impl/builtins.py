"""内置事件契约。每种来源在自己的模块里声明字段和默认解释。"""
from . import agent, chat, dingtalk, inbox


def event_type(entry):
    return entry['model'].__dataclass_fields__['type'].default


EVENT_TYPES = (
    dict(model=chat.OwnerMessage, sourceKind=chat.CHAT_SOURCE['kind'], sourceName=chat.CHAT_SOURCE['name'],
         name='本人发来消息', fields=chat.FIELDS, handling=chat.HANDLING, immutable=True, restricted=True),
    dict(model=dingtalk.DingTalkMessageReceived, sourceKind='dingtalk', sourceName='钉钉聊天',
         name='收到消息', fields=dingtalk.FIELDS, handling=dingtalk.DINGTALK_HANDLING, validate_sample=dingtalk.validate_sample),
    dict(model=dingtalk.DingTalkMessageReaction, sourceKind='dingtalk', sourceName='钉钉聊天',
         name='消息表情回应', fields=dingtalk.REACTION_FIELDS, handling=dingtalk.REACTION_HANDLING,
         conversationScope='group', origin='originEventId', validate_sample=dingtalk.validate_sample),
    dict(model=agent.AgentReport, sourceKind=agent.AGENT_SOURCE['kind'], sourceName=agent.AGENT_SOURCE['name'],
         name='回复调用方', fields=agent.FIELDS, handling=agent.AGENT_REPORT_HANDLING,
         immutable=True, origin='callerJobId'),
    dict(model=inbox.InboxResponded, sourceKind=inbox.INBOX_SOURCE['kind'], sourceName=inbox.INBOX_SOURCE['name'],
         name='收到回执', fields=inbox.FIELDS, handling=inbox.HANDLING,
         immutable=True, origin='originEventId', restricted=True),
)
BUILTIN_EVENTS = {event_type(entry): entry for entry in EVENT_TYPES}
BUILTIN_KINDS = frozenset(entry['sourceKind'] for entry in EVENT_TYPES)
