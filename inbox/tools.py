"""仅向本机主人发信。签发来源、投递对象和本次授权均从真实调用上下文取得。"""
from events import adapters
from events.impl.inbox import RESPONDED
from .storage import digest, field


NAME = 'send_inbox_message'
DESCRIPTION = dict(type='function', name=NAME, displayName='发送站内信', readOnlyHint=False, allowSubscriptionApproval=True,
    description='只向本机主人发信。新建时填写 kind、purpose、caseKey、title、body、requestKey；同一事项和用途只生成一封。'
                'notice 只需知悉，action 可收回执，可选 choices、带时区的 expiresAt。来源有已核验原文时沿用原文和时限。'
                '在 inbox.responded 轮仅可用 body、state、requestKey 追加进展到本封信。相同请求重试保持 key 和内容不变。',
    inputSchema=dict(type='object', additionalProperties=False, required=['requestKey','body'], properties={
        'kind': dict(type='string', enum=['notice','action']),
        'requestKey': dict(type='string', description='稳定业务请求标识'),
        'caseKey': dict(type='string', description='事项及版本标识'),
        'purpose': dict(type='string', description='订阅约定的用途标识'),
        'title': dict(type='string',maxLength=120), 'body': dict(type='string',maxLength=16000),
        'subscriptionId': dict(type='string', description='多个订阅同时授权时指定本次使用的命中订阅'),
        'relatedEventIds': dict(type='array', items=dict(type='string'),maxItems=20,
                                description='可选，同一订阅中需要回看的其他事件顶层 ID'),
        'choices': dict(type='array', items=dict(type='string'), maxItems=6),
        'expiresAt': dict(type='string',description='行动时段截止时间，过后仍可提交回执'),
        'state': dict(type='string',enum=['attention','done'],description='原信需补充或已处理'),
    }))


def send(context, args):
    if not isinstance(args, dict) or set(args) - DESCRIPTION['inputSchema']['properties'].keys():
        raise ValueError('发信参数无效')
    selected = [s for s in context.subscriptions if args.get('subscriptionId', s['id']) == s['id']]
    if len(selected) != 1:
        raise PermissionError('请指定一个已命中且获准发信的订阅')
    subscription = selected[0]
    event, config = context.event, context.config
    # 工具发现和本轮授权均可能早于改派。返回旧凭据前也要核对这次调用。
    from sessions.dispatch import approved
    with config.lock:
        doc = config.read()
        if subscription not in approved(config, event, NAME, document=doc, role_id=context.role_id):
            raise PermissionError('本轮站内信权限已变化，请核对原秘书与订阅')
        return _send(config, doc, subscription, event, args)


def _send(config, doc, subscription, event, args):
    if event['type'] == RESPONDED:
        if set(args) - {'requestKey','subscriptionId','body','state'}:
            raise ValueError('只能在当前原信内更新')
        return config.mailbox.follow_up(subscription['id'], event, args)
    if 'state' in args:
        raise ValueError('新来信不能预设处理状态')
    if subscription.get('noticePerEvent'):
        if args.get('kind') != 'notice':
            raise ValueError('该订阅每个事件只允许一封通知')
        # 用服务端收件身份约束去重。重试时模型换键或改写时区也不能重复通知。
        args = dict(args, requestKey=event['id'], caseKey=event['id'])
    ids = args.get('relatedEventIds', [])
    if not isinstance(ids, list) or len(ids)>20 or any(not isinstance(k, str) for k in ids):
        raise ValueError('请提供有效的关联事件')
    for key in ids:
        if (config.journal.target_for(key) != config.journal.target_for(event['id']) or
                not any(s['id'] == subscription['id'] and s['match']['sourceId'] == event['sourceId']
                        for s in config.journal.matched(key))):
            raise PermissionError('关联事件必须来自同一秘书、助手、来源和订阅')
    signature = digest(args)
    # 首次写入后的同请求重试只读回执，避免因时限或资源后续变化产生第二次写入。
    previous = config.mailbox.previous(subscription['id'], field(args.get('requestKey'),500), signature, origin=event['id'])
    if previous:
        return previous
    source = next(s for s in doc['sources'] if s['id']==event['sourceId'])
    adapter = adapters.sources.get(source['kind'])
    if adapter and adapter.resource:
        # 来源可提供只读原文和有效期。不可由外部事件数据或模型指定处理函数。
        resource = adapter.resource(config, event, args)
        if resource and resource.get('kind') == 'notice':
            # 仅注册的来源可以关联同一事项的后续通知，模型不能自选待更新的信件。
            if (args.get('kind') != 'notice' or args.get('caseKey') != resource['caseKey']
                    or args.get('purpose') != resource['purpose'] or args.get('requestKey') != event['id']
                    or ids or 'expiresAt' in args or 'choices' in args):
                raise ValueError('请以本轮事件 ID 作为 requestKey，按事件的事项和用途发送通知')
            return config.mailbox.send(subscription['id'], event['id'], subscription.get('name') or source['name'],
                                       args, signature, update_notice=resource['update'])
        if resource:
            if args.get('caseKey') != resource['caseKey'] or args.get('kind') != 'action':
                raise ValueError('请以本次资源标识创建待办')
            args = {**args, **resource}
    return config.mailbox.send(subscription['id'], event['id'], subscription.get('name') or source['name'], args, signature)


def register():
    adapters.register_tool(DESCRIPTION, send, contextual=True, scoped=True, public_name=NAME)
