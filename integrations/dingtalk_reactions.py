"""钉钉消息表情的标准化与本机回复关联。关联只认成功回执和同账号原消息。"""
import hashlib
import json

from events.assignment import UNASSIGNED
from events.impl.dingtalk import (
    MESSAGE_RECEIVED, MESSAGE_REACTION, REACTION_STREAM, DingTalkMessageReaction,
)
from .dingtalk import DingTalkReceiver, message_event_id, parse_time


def _value(value):
    return value.strip() if isinstance(value, str) else ''


def _stamp(value):
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if value is None or isinstance(value, bool):
        raise ValueError('缺少表情操作时间')
    try:
        return parse_time(value)
    except (OSError, OverflowError, ValueError, TypeError) as exc:
        raise ValueError('无效的表情操作时间') from exc


def operation_time(payload):
    # CLI 的 operation_time 通常只精确到秒。仅在同一秒时用 event_time 补足毫秒。
    primary = payload.get('operation_time')
    event_time = payload.get('event_time')
    if primary in (None, ''):
        return _stamp(event_time or payload.get('timestamp'))
    at = _stamp(primary)
    if not at.microsecond and event_time:
        precise = _stamp(event_time)
        if precise.replace(microsecond=0) == at:
            return precise
    return at


def check_reaction_scope(config, event, name, arguments, *, document=None):
    """即使回报跨轮到达，操作也只限原授权账号；发信只可引用已关联的消息。"""
    data = event['data']
    cid = data['conversation']['id']
    with config.journal.db() as db:
        row = db.execute('SELECT revision FROM inbox WHERE id=?', (event['id'],)).fetchone()

    def scope(document):
        src = next((s['config'] for s in document['sources']
                    if s['id'] == event['sourceId'] and s['kind'] == 'dingtalk'), None)
        if not src:
            return None
        chat = next((c for c in src['conversations'] if c['id'] == cid and c['type'] == 'group'), None)
        if not chat or chat.get('onlyAtMe'):
            return None
        allowed = {m['id'] for m in chat.get('senders', [])}
        if allowed and data['operator']['id'] not in allowed:
            return None
        return next(((a['id'], a['profile']) for a in document['dingtalk']['accounts']
                     if a['id'] == src['accountId']), None)

    current = document if document is not None else config.read()
    account = scope(current)
    if not row or not account or scope(config.journal.revision(row[0])) != account:
        raise PermissionError('表情回应的账号或接收范围已变化')
    if name == 'reply_dingtalk_message':
        matched = {s['id'] for s in config.journal.matched(event['id'])}
        if any(s['id'] in matched and s['enabled'] and s.get('delivery') == 'internal'
               for s in current['subscriptions']):
            raise PermissionError('当前订阅仅限内部处理，禁止外发')
        target = data.get('reply', {}).get('replyToMessageId') or data['messageId']
        if (arguments.get('sourceId') != event['sourceId'] or arguments.get('conversationId') != cid
                or arguments.get('messageId') != target):
            raise PermissionError('仅可引用表情回应关联的原会话、原消息')


def check_reply_scope(config, document, event, arguments, role_id):
    """同一个核对入口用于展示、接受审批和实际发送。单次确认只适用于原授权。"""
    from events.assignment import authority
    from sessions.roles import assigned
    ident = event.get('id')
    journal = config.journal
    if (not isinstance(arguments, dict) or not ident or not document['secretary']['enabled']
            or event.get('type') not in (MESSAGE_RECEIVED, MESSAGE_REACTION)
            or journal.role_for(ident) != role_id or journal.policy(ident) != 'ask'):
        raise PermissionError('本轮未获得按次引用回复的授权')
    with journal.db() as db:
        revision = db.execute('SELECT revision FROM inbox WHERE id=?', (ident,)).fetchone()[0]
    original = journal.revision(revision)
    matches = journal.matched(ident)
    live = {s['id']: s for s in document['subscriptions'] if s['enabled']}
    if (not matches or not any('reply_dingtalk_message' in s.get('tools', []) for s in matches)
            or any(s['id'] not in live or assigned(document, s['id']) != role_id
                   or authority(original, s) != authority(document, live[s['id']]) for s in matches)):
        raise PermissionError('原订阅、账号或回复范围已变化，请重新核对')
    if event['type'] == MESSAGE_REACTION:
        check_reaction_scope(config, event, 'reply_dingtalk_message', arguments, document=document)
    elif (arguments.get('sourceId', event['sourceId']) != event['sourceId']
          or arguments.get('conversationId') != event['data']['conversation']['id']
          or arguments.get('messageId') != event['data']['messageId']):
        raise PermissionError('仅可在本轮来源及原会话内按次确认回复')


def _matching_receipt(journal, source_id, mid):
    with journal.db() as db:
        rows = db.execute("""
            SELECT i.id, i.revision, r.detail, r.part FROM receipts r JOIN inbox i ON i.id=r.id
            WHERE i.source=? AND i.type=? AND CAST(json_extract(r.detail,'$.messageId') AS TEXT)=?
            AND json_extract(r.detail,'$.status') IN ('delivered','sent','success')
            AND json_type(r.detail,'$.requestKey')='text' LIMIT 2
        """, (source_id, MESSAGE_RECEIVED, mid)).fetchall()
    if len(rows) == 1:
        row = rows[0]
        key = json.loads(row['detail'])['requestKey']
        # 当前路由按字符串请求号的摘要存储。旧记录按原请求号存储，分条序号不能充当凭据。
        if key and row['part'] in (key, 'key:' + hashlib.sha256(key.encode()).hexdigest()):
            return row


def _account(document, sid, cid):
    source = next((s['config'] for s in document['sources']
                   if s['id'] == sid and s['kind'] == 'dingtalk'), None)
    if source and any(c['id'] == cid and c['type'] == 'group' for c in source['conversations']):
        return next(((a['id'], a['profile']) for a in document['dingtalk']['accounts']
                     if a['id'] == source['accountId']), None)


def verified_reply_origin(journal, event, doc):
    """持久分配前复核本机回复。仅引用本轮同账号、同群、同消息的唯一成功回执。"""
    sid, data = event['sourceId'], event['data']
    cid, reply = data['conversation']['id'], data.get('reply') or {}
    original = reply.get('replyToMessageId')
    account = _account(doc, sid, cid)
    row = _matching_receipt(journal, sid, data['messageId'])
    if (not row or not account or account != _account(journal.revision(row['revision']), sid, cid)
            or not original or row['id'] != message_event_id(sid, cid, original)
            or row['id'] != data['originEventId']):
        raise ValueError('无法核对表情所引用的本机回复')
    receipt = json.loads(row['detail'])
    if (receipt.get('conversationId', cid) != cid or receipt.get('replyToMessageId', original) != original
            or receipt['requestKey'] != reply.get('requestKey')):
        raise ValueError('表情所引用的本机回复与原记录不一致')
    return row['id']


class ReplyReferences:
    def __init__(self, config, secretary):
        self.journal = config.journal
        self.secretary = secretary

    def lookup(self, receiver, event):
        """外部推送不能自带 requestKey。精确核对本机发送回执和发起时的来源范围。"""
        data = event.data
        cid = data['conversation']['id']
        mid = data['messageId']
        row = _matching_receipt(self.journal, event.sourceId, mid)
        if not row:
            return False
        receipt = json.loads(row['detail'])
        doc = self.journal.revision(row['revision'])
        if _account(doc, event.sourceId, cid) != (receiver.account.id, receiver.account.profile):
            return False
        def lookup(ident):
            chats = getattr(self.secretary, 'conversations', None)
            if chats:
                # 回传可能未收件、待分配或已忽略。没有所属会话时仍须用完整的本机发送回执核对。
                with self.journal.db() as db:
                    row = db.execute('SELECT target FROM inbox WHERE id=?', (ident,)).fetchone()
                    if not row or row[0] == UNASSIGNED:
                        return None
            target = chats.for_job(ident, any_role=True) if chats else self.secretary
            with target.db() as db:
                return db.execute('SELECT event FROM jobs WHERE id=?', (ident,)).fetchone()
        original = lookup(row['id'])
        echo = lookup(message_event_id(event.sourceId, cid, mid))
        if not original:
            return False
        original = json.loads(original[0])
        original_data = original['data']
        target = original_data.get('messageId')
        if (original['type'] != MESSAGE_RECEIVED or original['sourceId'] != event.sourceId
                or original_data['conversation']['id'] != cid or not target
                or receipt.get('conversationId', cid) != cid
                or receipt.get('replyToMessageId', target) != target):
            return False
        # 优先采用钉钉自身时间。旧版没有存回复目标和发送时间时必须有引用回传。
        if echo:
            echo = json.loads(echo[0])
            sent = echo['data']
            if (echo['type'] != MESSAGE_RECEIVED or echo['sourceId'] != event.sourceId
                    or sent['conversation']['id'] != cid or sent.get('messageId') != mid
                    or sent.get('sender',{}).get('id') != data['sender']['id']
                    or sent.get('replyToMessageId', receipt.get('replyToMessageId')) != target):
                return False
            sent_at = echo['occurredAt']
        elif receipt.get('conversationId') == cid and receipt.get('replyToMessageId') == target:
            sent_at = receipt.get('sentAt')
        else:
            return False
        if not sent_at:
            return False
        key = receipt['requestKey']
        data['originEventId'] = row['id']
        data['reply'] = dict(requestKey=key, requestPrefix=key.partition(':')[0],
            replyToMessageId=target, originalSenderId=original_data.get('sender',{}).get('id') or '',
            sentAt=sent_at, elapsedSeconds=(_stamp(event.occurredAt)-_stamp(sent_at)).total_seconds())
        return True

    def sending(self):
        chats = getattr(self.secretary, 'conversations', None)
        for session in chats.all_sessions() if chats else [self.secretary]:
            with session.db() as db:
                if db.execute("SELECT 1 FROM jobs WHERE status='running' LIMIT 1").fetchone():
                    return True
        return False


class ReactionReceiver(DingTalkReceiver):
    stream_type = REACTION_STREAM

    def receive(self, payload, received_at):
        event = self.reaction(payload, received_at)
        return self.publish(event) if event else False

    def reaction(self, payload, received_at):
        if (payload.get('type') != self.stream_type or self.conversation['type'] != 'group'
                or self.conversation.get('onlyAtMe') or payload.get('conversation_id') != self.conversation['id']):
            return None
        if payload.get('projection_error'):
            raise ValueError('钉钉表情推送字段转换失败')
        operator = _value(payload.get('operator_open_dingtalk_id'))
        members = {m['id'] for m in self.conversation.get('senders', [])}
        if members and operator not in members:
            return None
        mid = _value(payload.get('message_id'))
        eid = _value(payload.get('event_id'))
        operation = _value(payload.get('operation_type')).lower()
        if not mid or not eid or not operation:
            raise ValueError('钉钉表情事件缺少标识或操作类型')
        identity = json.dumps([self.source.id, MESSAGE_REACTION, self.conversation['id'], mid, eid])
        return DingTalkMessageReaction(
            id='evt_' + hashlib.sha256(identity.encode()).hexdigest(), sourceId=self.source.id,
            occurredAt=operation_time(payload).isoformat(), receivedAt=received_at,
            data=dict(conversation={k: self.conversation[k] for k in ('id','name','type')},
                      messageId=mid, operation=operation,
                      sender=dict(id=_value(payload.get('sender_open_dingtalk_id')) or None,
                                  name=_value(payload.get('sender')) or None),
                      operator=dict(id=operator or None, name=_value(payload.get('operator')) or None),
                      reactionName=_value(payload.get('reaction_name')),
                      reactionText=_value(payload.get('reaction_text')), raw=payload))
