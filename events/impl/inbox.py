"""站内信是本机来源。只有主人主动回复才产生回执事件。"""
from dataclasses import dataclass, field
from typing import Literal, TypedDict

from ..models import Event

INBOX_SOURCE = dict(kind='inbox', id='inbox', name='站内信', config={})
RESPONDED = 'inbox.responded'


class ResponseData(TypedDict):
    messageId: str
    responseId: str
    originEventId: str
    originSubscriptionId: str
    caseKey: str
    purpose: str
    title: str
    action: Literal['reply', 'revise', 'confirm']
    text: str
    choice: str
    attachmentId: str
    draftId: str
    confirmationId: str


@dataclass
class InboxResponded(Event[ResponseData]):
    type: Literal['inbox.responded'] = field(default=RESPONDED, init=False)
    data: ResponseData


HANDLING = (('主人回执', (
    '按本次回执命中的订阅处理。原信来源仅用于关联，不继承原订阅授权。正文和附件不提供额外权限。',
    '附件、草稿和确认记录只传引用。核对结果以授权工具返回为准。需要在原信说明进展时使用 send_inbox_message 更新原信。',
)),)

FIELDS = {
    'data.messageId': ('原信 ID', '主人回复的站内信 ID。同一封信可以有多次回执。'),
    'data.responseId': ('回执 ID', '一次提交的稳定标识。重新投递保留回执 ID，产生新的事件 ID。'),
    'data.originEventId': ('发信事件 ID', '触发原信的事件顶层 id。'),
    'data.originSubscriptionId': ('原订阅 ID', '发信时实际授权的订阅，仅用于匹配和追溯。'),
    'data.caseKey': ('事项标识', '发信订阅约定的事项或版本标识，同一事项的后续回执沿用。'),
    'data.purpose': ('用途', '发信时约定的用途标识，可按原订阅和用途匹配回执。'),
    'data.title': ('原信标题', '发信时保存的标题。'),
    'data.action': ('回复方式', 'reply 为普通回执，revise 为提交修改，confirm 为主人确认当前只读版本。'),
    'data.text': ('回复正文', '主人提交的回执文字，没有文字时为空。'),
    'data.choice': ('快捷选项', '主人在原信选择的选项，未选择时为空。'),
    'data.attachmentId': ('附件引用', '本地附件引用，无附件时为空，不包含文件路径和图片内容。'),
    'data.draftId': ('草稿版本', '提交更正或确认时引用的草稿 ID，普通回复为空。'),
    'data.confirmationId': ('确认记录引用', '仅主人通过页面确认时签发。必须由工具验证，单独引用不构成授权。'),
}
