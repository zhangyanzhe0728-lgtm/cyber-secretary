"""把主人会话里的最小变更编译为待确认方案。此模块不写配置、不连接外部服务。"""
from copy import deepcopy
from datetime import datetime, timezone
import os

from events import adapters
from events.impl.chat import OWNER_MESSAGE, CHAT_SUBSCRIPTION, SETUP_TOOLS
from events.impl.feeds import next_tick
from events.routing import evaluate
from guide import prepare, inspect_plan
from vendor.dingtalk import installed
from . import dingtalk_notices as notices
from . import case_tools, setup_schedule

CONNECTORS = ('gitlab', 'dingtalk', 'mcp', 'tools', 'subscriptions')
LOCAL = {'send_inbox_message': 'send_inbox_message', notices.SELF_PUBLIC: notices.SELF_NAME,
         notices.PUBLIC: notices.NAME, **dict(zip(case_tools.NAMES, case_tools.LOCAL))}
PROTECTED = CHAT_SUBSCRIPTION['id']


def safe_source(source):
    item = {key: source[key] for key in ('id', 'name', 'kind')}
    cfg = source['config']
    if source['kind'] in ('timer', 'manual'):
        item['config'] = cfg
    if source['kind'] == 'gitlab':
        item.update(project=cfg['project'], feed=cfg['feed'], credentialPresent=bool(os.getenv(cfg['tokenEnv'])))
    if source['kind'] == 'dingtalk':
        item.update(accountId=cfg['accountId'], conversations=[
            dict({key: c[key] for key in ('id', 'name', 'type', 'onlyAtMe') if key in c},
                 senderRestricted=bool(c.get('senders')))
            for c in cfg['conversations']])
    return item


def safe_subscription(sub):
    item = {k: deepcopy(sub[k]) for k in ('id','name','match','tools','rules','delivery','enabled','autoTools','noticePerEvent','caseBinding') if k in sub}
    for key in ('groupTarget','selfTarget'):
        if key in sub:
            item[key] = {k:v for k,v in sub[key].items() if k != 'profile'}
    return item


def public_tools(doc):
    """配置入口自身、凭据与各个 Agent 的项目目录均不进入候选工具列表。"""
    from .external import exposed
    settings = doc['secretary']
    events = settings['mcpServers']['events']
    names = set(settings['availableTools'])
    active = {t['name'] for t in events['tools'] if events['enabled'] and t['name'] in names}
    active.update(t['name'] for t, _ in exposed(doc) if not t.get('ownerOnly'))
    active.update(t['name'] for t in doc['agentTools'] if t['enabled'] and t['id'] in names)
    return active


def _bind_targets(sub, base):
    """通知账号取自已连接的本机身份，禁止模型提供或改写 profile。"""
    delivery = sub.get('delivery')
    if delivery not in ('internal','ask','self','group'):
        raise ValueError('请使用内部处理、按次确认或已绑定的本人/群通知。原群自动授权需在事件订阅中单独核对')
    if delivery in ('self', 'group'):
        key = 'selfTarget' if delivery == 'self' else 'groupTarget'
        target = sub.get(key)
        if not isinstance(target, dict) or 'profile' in target:
            raise ValueError('请用已绑定的 accountId 指定通知目标，不传 profile')
        account = next((a for a in base['dingtalk']['accounts'] if a['id']==target.get('accountId')), None)
        if not account:
            raise ValueError('请先在工作台接入并核实钉钉账号')
        target['profile'] = account['profile']
    if notices.PUBLIC in sub.get('tools', []) and delivery != 'group':
        raise ValueError('群通知工具只允许绑定明确的群通知目标')
    if 'reply_dingtalk_message' in sub.get('tools', []) and delivery != 'ask':
        raise ValueError('需要回复消息时仅可使用按次确认')


def _pause(base, ids):
    if (not isinstance(ids, list) or not ids or not all(isinstance(i,str) for i in ids)
            or len(ids)!=len(set(ids)) or PROTECTED in ids):
        raise ValueError('请选择不重复的业务订阅标识')
    candidate = deepcopy(base)
    selected = [s for s in candidate['subscriptions'] if s['id'] in ids]
    if len(selected) != len(ids):
        raise ValueError('有订阅不存在，请先查看当前配置')
    for sub in selected:
        sub['enabled'] = False
    return candidate, dict(mode='pause', subscriptions=[safe_subscription(s) for s in selected],
                           sources=[], samples=[], additions=[], external=[], blockers=[])


def _build(base, raw, mode, *, bindings=False, config=None):
    if not isinstance(raw,dict) or set(raw) - {'subscriptions','sources','local','samples'}:
        raise ValueError('只提交 sources、subscriptions、samples 和需要的 local。登录、MCP 服务和新增执行权限由主人单独接入')
    plan = deepcopy(raw)
    if (not all(isinstance(value,list) for value in plan.values()) or not plan.get('subscriptions')
            or not plan.get('samples') or not all(isinstance(i,dict) for k in ('sources','subscriptions','samples')
                                                 for i in plan.get(k, []))):
        raise ValueError('请提供订阅和合成试配样本，各项必须是数组')
    working = deepcopy(base)
    sources = {s['id']:s for s in working['sources']}
    existing = {s['id']:s for s in working['subscriptions']}
    changed = {s['id'] for s in plan['subscriptions']}
    referenced = set()
    selected_tools = set()
    if PROTECTED in changed or any(not isinstance(key,str) or not key.strip() for key in changed):
        raise ValueError('只能配置有明确标识的业务订阅')
    fields = {'id','name','match','tools','rules','delivery','selfTarget','groupTarget','autoTools','noticePerEvent'}
    if bindings:
        fields.update(('caseBinding','workflowDefaults'))
    for sub in plan['subscriptions']:
        if (set(sub) - fields
                or not isinstance(sub.get('match'), dict) or not sub.get('name')
                or not isinstance(sub.get('tools', []), list)
                or not all(isinstance(t, str) for t in sub.get('tools', []))):
            raise ValueError('订阅需写明名称、事件条件、工具、交付与规则。不能传 enabled、grants 或其他授权字段')
        match = sub['match']
        if match.get('type') == OWNER_MESSAGE or set(sub.get('tools', [])).intersection(SETUP_TOOLS):
            raise ValueError('本人对话与配置工具不能绑定业务')
        referenced.add(match['sourceId'])
        _bind_targets(sub, base)
        old = existing.get(sub['id'])
        if not bindings and ((old and old.get('caseBinding')) or set(sub.get('tools', ())).intersection(case_tools.NAMES)):
            raise ValueError('关联事项请使用流程模板试配，已有规则请在事件订阅中调整')
        if sub.get('delivery') == 'internal' and 'send_inbox_message' in sub.get('tools', []):
            if not old or 'send_inbox_message' not in old.get('tools', []):
                sub.setdefault('autoTools', ['send_inbox_message'])
            elif 'autoTools' in old:
                sub.setdefault('autoTools', deepcopy(old['autoTools']))
            if old and old.get('noticePerEvent'):
                sub['noticePerEvent'] = True
        selected_tools.update(sub.get('tools', []))
        if old and mode=='update':
            if old.get('grants') or old.get('delivery') == 'origin' or 'replyMode' in old:
                raise ValueError('订阅带有原群授权，请在事件订阅页面核对')
            # 订阅编辑器的空授权字段不改变权限，也不应使等价试配变成修改。
            if old.get('grants') == []:
                sub['grants'] = []
            if (old['match']['type'],old['match']['sourceId']) != (match['type'],match['sourceId']):
                raise ValueError('不能借修改订阅更换事件类型或来源，请新增独立订阅，按需暂停旧订阅')
            working['subscriptions'].remove(old)
        elif old and not old['enabled']:
            raise ValueError('恢复已暂停订阅请明确使用 update 并重新试配')
    if mode=='update' and not changed.intersection(existing):
        raise ValueError('修改时需使用已有订阅标识。新方案使用 create')
    for source in plan.get('sources', []):
        if source.get('kind') not in ('timer','manual') or source.get('id') not in referenced:
            raise ValueError('仅可直接新增所需的定时或手动来源。其他来源请先用 connect 接入，随后仅引用其 sourceId')
        previous = sources.get(source['id'])
        if previous and mode=='update' and previous != source:
            users = {s['id'] for s in base['subscriptions'] if s['match']['sourceId']==previous['id']}
            if previous['kind'] != source['kind'] or not users or users - changed:
                raise ValueError('不能修改其他订阅共用的来源，请保留原来源并新增专用来源')
            working['sources'].remove(previous)
    if not referenced <= set(sources).union(s['id'] for s in plan.get('sources', [])):
        raise ValueError('来源不存在，请先接入或一同提交来源配置')
    allowed_local = {LOCAL[name] for name in selected_tools if name in LOCAL}
    if set(plan.get('local', [])) - allowed_local:
        raise ValueError('不能额外启用与本方案无关的本地工具')
    plan['local'] = sorted(allowed_local)
    available = public_tools(base)
    restored = selected_tools.intersection(LOCAL) - available
    if any(s['enabled'] and s['id'] not in changed and restored.intersection(s.get('tools', []))
           for s in base['subscriptions']):
        raise ValueError('启用工具还会恢复其他订阅的权限，请先在工具与授权中核对')
    missing = selected_tools - available - LOCAL.keys()
    if missing:
        raise ValueError('先由本人接入并授权缺少的工具，再重试。未授权工具 ' + ', '.join(sorted(missing)))
    candidate = prepare(working, plan, config=config)
    from configuration import check_schedule_changes
    check_schedule_changes(base, candidate)
    # 修改只替换目标，保持其余配置和原有顺序。
    if mode == 'update':
        for name in ('sources','subscriptions'):
            order = {s['id']:idx for idx,s in enumerate(base[name])}
            candidate[name].sort(key=lambda x: order.get(x['id'], len(order)))
    return candidate, plan, selected_tools


def delivery_summary(doc, sub):
    """试配和迁入核对共用真实目标，不携带登录标识或凭据。"""
    delivery = sub.get('delivery', 'ask')
    if delivery == 'ask':
        return '按次确认交付，执行前核对目标和内容'
    if delivery not in ('self', 'group'):
        return ''
    target = sub['selfTarget'] if delivery == 'self' else sub['groupTarget']
    account = next(a['name'] for a in doc['dingtalk']['accounts'] if a['id'] == target['accountId'])
    account += '（'+target['accountId']+'）'
    if delivery == 'self':
        return '自动发送钉钉本人通知 · '+account
    source = next(s for s in doc['sources'] if s['id'] == target['sourceId'])
    conv = next(c for c in source['config']['conversations'] if c['id'] == target['conversationId'])
    return ('自动发送到钉钉群 '+conv.get('name','')+'（'+conv['id']+'） · '+account+
            (' · @所有人' if target['atAll'] else ' · 不 @所有人'))


def case_scope(sources, sub):
    """核对时说明实际读取的范围。只取项目和资源类型，不带凭据。"""
    binding = sub.get('caseBinding') or {}
    if binding.get('kind') == 'gitlab':
        project = sources[binding['sourceId']]['config']
        resource = ('合并请求的代码差异' if project['feed'] == 'merge_requests' else
                    '失败任务及脱敏日志片段' if binding.get('includeLogs') else '流水线和任务状态，不读取日志')
        yield f"允许将 {project['url'].rstrip('/')}/{project['project']} 的{resource}交给执行助手。"
        if binding.get('includeLogs'):
            yield '自动脱敏无法识别所有敏感信息，请核实日志可交给所选模型。'
    elif binding.get('kind') == 'event':
        source = sources[sub['match']['sourceId']]
        if source['kind'] == 'manual':
            yield '手动提交的正文和对应的本人反馈将交给执行助手。'
        else:
            yield f"「{source['name']}」自动触发时，匹配的事件正文和对应的本人反馈将交给执行助手。"
    elif binding.get('kind') == 'response':
        yield '对应的站内信回复和原事项内容将交给执行助手。'


def _review(base, candidate, plan, tools, mode):
    checked = inspect_plan(candidate, plan)
    event_ids = {s['id'] for s in plan['subscriptions']}
    subs = [s for s in candidate['subscriptions'] if s['id'] in event_ids]
    sources = {s['id']:s for s in candidate['sources']}
    source_ids = {s['match']['sourceId'] for s in subs}
    projects = {s['caseBinding']['sourceId'] for s in subs if s.get('caseBinding', {}).get('kind') == 'gitlab'}
    source_ids.update(projects)
    items = [safe_source(s) for s in candidate['sources'] if s['id'] in source_ids]
    blockers, external = [], []
    for item in items:
        if item['kind'] == 'timer':
            item['nextTick'] = next_tick(item['config'], datetime.now(timezone.utc))
        if item['kind'] == 'gitlab':
            if item['id'] not in projects:
                external.append('读取已绑定的 GitLab 项目 ' + item['project'])
            if not item['credentialPresent']:
                blockers.append('工作台未读到已绑定的 GitLab 令牌环境变量。请在本机配置后重启，勿把值发到会话')
        if item['kind'] == 'dingtalk':
            if projects:
                for chat in sources[item['id']]['config']['conversations']:
                    members = '、'.join((m.get('name') or m['id']) + ' (' + m['id'] + ')' for m in chat.get('senders', []))
                    channel = '仅 @我' if chat.get('onlyAtMe') else '包括未 @我'
                    external.append(f"接收钉钉群 {chat.get('name','')} ({chat['id']}) · {channel} · {members or '全部成员（含新成员）'}")
            else:
                external.append('接收钉钉事件，范围以已接入的会话和发送人为准')
    uses_ding = any(i['kind']=='dingtalk' for i in items)
    # 同一组内部事项的读写授权完全一致时，只说明一次。权限不同时仍逐条列出。
    shared = (len(subs)>1 and all(s.get('caseBinding', {}).get('kind') in ('event','response') for s in subs)
              and len({frozenset(s.get('autoTools', [])) for s in subs}) == 1)
    for sub in subs:
        delivery = sub['delivery']
        binding = sub.get('caseBinding')
        if binding:
            read, write = case_tools.NAMES
            auto = sub.get('autoTools', [])
            check = '自动核对事项' if read in auto else '每次核对事项需确认'
            deliver = '自动更新本人站内信' if write in auto else '每次更新本人站内信需确认'
            who = f'这 {len(subs)} 项订阅均' if shared else '「' + (sub.get('name') or sub['id']) + '」'
            external.append(who + check + '，' + deliver + '。处理可能消耗模型用量。')
            external.extend(case_scope(sources, sub))
        if delivery in ('self','group'):
            uses_ding = True
        if note := delivery_summary(candidate, sub):
            external.append(note)
        if sub.get('tools') and 'reply_dingtalk_message' in sub['tools']:
            uses_ding = True
    if uses_ding and not installed():
        blockers.append('需安装钉钉 CLI 并核实登录')
    for provider in candidate.get('extensions',{}).get('mcp',[]):
        if any('ext_'+provider['name']+'_'+t['name'] in tools for t in provider['tools']):
            external.append('使用已授权 MCP 服务 '+provider['name']+'，查询参数会发送给服务')
            if any(k and not os.getenv(k) for k in (provider['urlEnv'], provider['tokenEnv'])):
                blockers.append('工作台缺少该 MCP 的地址或令牌环境变量，请在本机核对并重启')
    for agent in candidate['agentTools']:
        if agent['name'] in tools:
            external.append('委派给已授权的 '+agent['displayName']+'，仅按执行助手支持的能力和已授权范围处理')
    added = set(candidate.get('extensions',{}).get('local',[]))-set(base.get('extensions',{}).get('local',[]))
    tests = []
    for result, sample in zip(checked['samples'], plan['samples']):
        event = sample['event']
        trace, _ = evaluate(candidate, event)
        misses = sorted({entry['path'] for t in trace if t['id'] in event_ids and not t['hit']
                         for g in t['groups'] if not g['hit'] for entry in g['checks'] if not entry['hit']})
        tests.append(dict(result, event=event, unmatchedFields=misses, matched=bool(event_ids.intersection(result['hits']))))
    previous = [safe_subscription(s) for s in base['subscriptions'] if s['id'] in event_ids]
    return dict(mode=mode, sources=items, subscriptions=[safe_subscription(s) for s in subs], samples=tests,
                previous=previous, previousSources=[safe_source(s) for s in base['sources']
                    if s['id'] in source_ids and s!=sources[s['id']]], additions=sorted(added),
                external=list(dict.fromkeys(external)), blockers=list(dict.fromkeys(blockers)))


def compile_request(base, request, *, config=None):
    """预览和确认必须走同一校验路径。任何时刻都不接受客户端传回的完整配置。"""
    if not isinstance(request,dict) or type(request.get('baseRevision')) is not int:
        raise ValueError('先用 inspect_setup 取得整数 baseRevision')
    if request['baseRevision'] != base['revision']:
        raise ValueError('工作台版本已变化，请重新 inspect_setup 后试配')
    mode = request.get('mode','create')
    args = set(request)-{'baseRevision','mode'}
    if mode=='connect' and args=={'connector'} and request['connector'] in CONNECTORS:
        return None, dict(mode=mode, connector=request['connector'])
    if mode=='pause' and args=={'ids'}:
        return _pause(base, request['ids'])
    if mode=='schedule' and args=={'schedule'}:
        raw, action, duplicate = setup_schedule.expand(base, request['schedule'])
        candidate, plan, tools = _build(base, raw, action)
        review = _review(base, candidate, plan, tools, action)
        review['schedule'] = setup_schedule.describe(review, duplicate or candidate==base)
        return candidate, review
    if mode not in ('create','update') or args!={'plan'}:
        raise ValueError('create 或 update 传 plan，pause 传 ids，connect 传 connector')
    try:
        candidate, plan, tools = _build(base, request['plan'], mode, config=config)
        return candidate, _review(base, candidate, plan, tools, mode)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError('方案格式不符。请参考 inspect_setup 返回的示例和字段结构') from exc
