"""已核对的钉钉目录如何绑定到来源、生成合成推送。这里不选择业务动作或交付规则。"""
from hashlib import sha256
import json

from events import EventBus
from events.impl.dingtalk import DingTalkAccount, DingTalkSource, MESSAGE_RECEIVED
from .dingtalk import DingTalkReceiver


def validate_options(values):
    if (not isinstance(values, dict) or values.keys()-{'onlyAtMe'}
            or not isinstance(values.get('onlyAtMe', False), bool)):
        raise ValueError('目录只能由本人选择。可选接收条件为 onlyAtMe。')


def bind(document, scope, options):
    validate_options(options)
    identity = scope['account']
    accounts = document['dingtalk']['accounts']
    existing = [a for a in accounts if a['profile'] == identity['profile']]
    if len(existing) > 1:
        raise ValueError('当前身份对应多个已有账号，请先在事件源中核对。')
    if existing:
        account = existing[0]
    else:
        account = dict(identity, id='account-' + identity['id'])
        accounts.append(account)
    senders = sorted(scope['senders'], key=lambda sender: sender['id'])
    only_at = options.get('onlyAtMe', False)
    chat = dict(scope['group'], type='group', onlyAtMe=only_at, senders=senders)
    ids = {sender['id'] for sender in senders}
    key = json.dumps([identity['id'], chat['id'], only_at, sorted(ids)])
    ident = 'chat-' + sha256(key.encode()).hexdigest()[:24]
    for item in document['sources']:
        if item['kind']=='dingtalk' and item['config']['accountId']==account['id']:
            rooms = item['config']['conversations']
            # 按身份、群、成员集合、通道判断范围，昵称和成员顺序不改变已有授权。
            if (len(rooms)==1 and rooms[0]['id']==chat['id'] and rooms[0]['type']=='group'
                    and rooms[0].get('onlyAtMe', False)==only_at
                    and {m['id'] for m in rooms[0].get('senders', [])}==ids):
                return item
        if item['id']==ident:
            raise ValueError('此来源接收范围已经改变，请先在事件源中核对。')
    source = dict(id=ident, kind='dingtalk', name=chat['name'],
                  config=dict(accountId=account['id'], conversations=[chat]))
    document['sources'].append(source)
    return source


def describe_source(source):
    """依据最终接入的通道说明数据范围，不信任模板中的选项名称。"""
    chat = source['config']['conversations'][0]
    who = '指定成员' if chat.get('senders') else '全部成员（包括新成员）'
    channel = '仅接收 @我的消息' if chat.get('onlyAtMe') else '也接收未 @我的消息'
    return f'{who}，{channel}。'


def samples(document, source, match):
    """仅模拟接收和匹配。每个选中的发送人和关键词均覆盖，不发布事件。"""
    chat = source['config']['conversations'][0]
    account = next(a for a in document['dingtalk']['accounts'] if a['id']==source['config']['accountId'])
    receiver = DingTalkReceiver(DingTalkSource(id=source['id'], name=source['name'], config=source['config']),
                                EventBus(), DingTalkAccount(**account), document['dingtalk']['global'], chat)
    at = bool(chat.get('onlyAtMe'))
    senders = chat.get('senders') or [dict(id='sample-user', name='示例成员')]
    condition = match.get('data.content', {})
    words = condition.get('keywords', [])
    every = condition.get('op')=='contains_all'
    examples = ['、'.join(words)] if every else words or ['明天开会']
    cases, events = [], []
    when = '2030-01-01T00:00:00+00:00'

    def check(*, mentioned=at, person=senders[0], content=examples[0], group=chat['id'],
              rejected='', ignore='', show=True):
        msg = dict(type='user_im_message_receive_at' if mentioned else 'user_im_message_receive_group_all',
                   message_id='example-' + str(len(events)), conversation_id=group, event_time=when,
                   sender=person['name'], sender_open_dingtalk_id=person['id'], content=content)
        event = receiver.from_push(msg, when)
        if (event is None) != bool(rejected):
            raise ValueError('示例接收范围与选择不一致，请重新试配。')
        if event:
            data = {k: v for k,v in event.data.items() if k!='raw'}
            events.append((dict(sourceId=source['id'], type=MESSAGE_RECEIVED, data=data), not ignore))
        if show:
            cases.append(dict(hit=not (rejected or ignore), label=person['name'],
                              text=('@我 ' if mentioned else '') + (content or '（没有文字）'), reason=rejected or ignore))

    for i in range(max(len(examples), len(senders))):
        check(person=senders[i % len(senders)], content=examples[i % len(examples)], show=i==0)
    if at:
        check(mentioned=False, rejected='未 @我')
    if words:
        other = next((text for text in ('收到，谢谢。','会议室已预订。','下午见。')
                      if not any(w.casefold() in text.casefold() for w in words)), '')
        check(content=other, ignore='没有关键词')
        if every and len(words)>1:
            text = next((a for a in words if any(b.casefold() not in a.casefold() for b in words)), None)
            if text:
                check(content=text, ignore='关键词不全')
    if chat.get('senders'):
        uid = 'sample-other'
        while any(m['id']==uid for m in senders):
            uid += '-other'
        check(person=dict(id=uid, name='其他成员'), rejected='未选成员')
    if len(cases)==1:
        check(group=chat['id']+'-other', rejected='其他群')
    if not words:
        other = 'other'
        while any(s['id']==other for s in document['sources']):
            other += '-other'
        events.append((dict(sourceId=other, type=MESSAGE_RECEIVED, data={}), False))
    return events, cases
