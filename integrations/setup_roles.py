"""在试配、调整和最终确认三个入口复用同一份分工约束。"""
from events.impl.chat import CHAT_SUBSCRIPTION
from sessions.roles import DEFAULT, assigned, profile, role_config, role_of


def inspect_document(context, doc):
    if 'team' not in doc:
        return doc
    rid = role_of(context.owner_session)
    if (context.role_id != rid or context.config.journal.role_for(context.event['id']) != rid
            or context.config.journal.target_for(context.event['id']) != context.owner_session.target):
        raise PermissionError('请回到原秘书会话核对本轮配置')
    view = role_config(doc, rid)
    accounts = {s['config'].get('accountId') for s in view['sources']}
    accounts.update(s.get(k, {}).get('accountId') for s in view['subscriptions'] for k in ('groupTarget', 'selfTarget'))
    view['dingtalk']['accounts'] = [a for a in doc['dingtalk']['accounts'] if a['id'] in accounts]
    return view


def check_request(context, doc, request):
    """模型只能引用本秘书已经可见的范围。新的账号和来源通过本机接入卡由本人选择。"""
    if 'team' not in doc or not isinstance(request, dict):
        return
    view = inspect_document(context, doc)
    private = {s['id'] for s in doc['subscriptions'] if s not in view['subscriptions']}
    hidden = {s['id'] for s in doc['sources'] if s not in view['sources']}
    accounts = {a['id'] for a in view['dingtalk']['accounts']}
    denied = '请只使用本秘书可见的订阅和来源，新增接入由本人核对'
    if isinstance(request.get('ids'), list) and any(i in private for i in request['ids']):
        raise PermissionError(denied)
    plan = request.get('plan')
    if not isinstance(plan, dict):
        return
    for source in plan.get('sources', []):
        if isinstance(source, dict) and source.get('id') in hidden:
            raise PermissionError(denied)
    for sub in plan.get('subscriptions', []):
        if not isinstance(sub, dict):
            continue
        if sub.get('id') in private or any(isinstance(sub.get(key), dict)
                and sub[key].get('sourceId') in hidden for key in ('match', 'caseBinding')):
            raise PermissionError(denied)
        if any(isinstance(sub.get(k), dict) and sub[k].get('accountId') not in accounts
               for k in ('groupTarget', 'selfTarget')):
            raise PermissionError(denied)


def bind(config, base, candidate, review, event):
    """给新增订阅绑定本人发起方案的会话。原订阅、共用来源和其他秘书的授权不可随方案移交。"""
    if 'team' not in base:
        return
    rid = config.journal.role_for(event)
    profile(base, rid)
    original = {s['id']: s for s in base['subscriptions']}
    other = {sid for sid in original if sid == CHAT_SUBSCRIPTION['id'] or assigned(base, sid) != rid}
    if any(s['id'] in other for s in review.get('subscriptions', [])):
        raise PermissionError('请由原秘书处理已有订阅，移交需要在分工设置中确认')
    if not candidate:
        return
    if candidate.get('team') != base['team']:
        raise PermissionError('配置提案不能修改原有分工')
    current = {s['id']: s for s in candidate['subscriptions']}
    if any(current.get(sid) != original[sid] for sid in other):
        raise PermissionError('配置不能影响其他秘书的订阅')
    used = {original[sid]['match']['sourceId'] for sid in other}
    used.update(original[sid].get('caseBinding', {}).get('sourceId') for sid in other)
    if any(s['id'] in used and s not in candidate['sources'] for s in base['sources']):
        raise PermissionError('请新增独立来源，不能修改其他秘书使用的来源')
    if rid != DEFAULT:
        candidate['team']['assignments'].update({sid: rid for sid in current.keys() - original.keys()})
    from configuration import validate_config
    validate_config(candidate)
