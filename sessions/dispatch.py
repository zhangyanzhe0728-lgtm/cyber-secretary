"""统一校验正在处理的会话、订阅快照与当前授权，向已注册工具传入可信上下文。"""
from dataclasses import dataclass
import json
import re

from events.catalog import restricted
from events.impl.dingtalk import MESSAGE_REACTION
from integrations import dingtalk_notices
from integrations.dingtalk_images import verified_download, image_event
from integrations.dingtalk_reactions import check_reaction_scope
from .tools import configured_mcp_servers, lookup_event_definition
from .tool_config import BUILTIN_TOOL_NAMES
from integrations.external import is_extension, exposed, agent_extensions


@dataclass(frozen=True)
class ToolContext:
    config: object
    event: dict | None = None
    task: object = None
    subscriptions: tuple = ()
    report: dict | None = None
    thread_id: str | None = None
    owner_session: object = None


def approved(config, event, name, *, document=None):
    live = {s['id']: s for s in (document or config.read())['subscriptions'] if s['enabled']}
    return tuple(s for s in config.journal.matched(event['id']) if
                 (current := live.get(s['id'])) and current['match'] == s['match']
                 and name in s.get('tools', []) and name in current.get('tools', []))


def approval_current(config, secretary, request):
    """原会话显示或接受一次性工具授权前，核对服务器掌握的工具与订阅，绝不执行工具。"""
    method, params = request.get('method'), request.get('params') or {}
    if method != 'workspace/toolApproval' and not (
            method=='mcpServer/elicitation/request' and params.get('serverName')=='secretary_events'):
        return True
    meta = params.get('_meta') or {}
    name = meta.get('tool_name')
    if not isinstance(name, str) or not is_extension(name):
        return True
    doc = config.published_snapshot()
    definition = next((d for d,_ in exposed(doc) if d['name']==name), None)
    if not definition or not doc['secretary']['enabled']:
        return False
    with secretary.db() as db:
        job = db.execute("""SELECT id,json_extract(event,'$.type') AS type,
                          json_extract(event,'$.data.callerJobId') AS parent
                          FROM jobs WHERE status='running' LIMIT 1""").fetchone()
    if not job:
        return False
    if restricted(job['type']) or definition.get('subscriptionOnly'):
        # 与 dispatch 的绑定保持一致。仅受托的指定群通知继承派单授权，其余回报按本轮核对。
        source = job
        if job['type']=='agent.report' and name==dingtalk_notices.PUBLIC and job['parent']:
            if any(s.get('delivery')=='group' for s in config.journal.matched(job['parent'])):
                source = {'id': job['parent']}
        grants = approved(config, source, name, document=doc)
        if 'subscriptionId' in definition.get('inputSchema', {}).get('properties', {}):
            args = meta.get('tool_params') or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    return False
            return isinstance(args, dict) and sum(args.get('subscriptionId', s['id']) == s['id'] for s in grants)==1
        return bool(grants)
    return True


def automatic_tools(config, event):
    """仅对本轮明确预授权的本地工具生效。入队快照和当前订阅均须一致。"""
    doc = config.read()
    allowed = {t['name'] for t,_ in exposed(doc) if t.get('local') and t.get('subscriptionOnly')
               and t.get('allowSubscriptionApproval')}
    if not allowed:
        return []
    matches = config.journal.matched(event['id'])
    if not matches or any(s.get('delivery')!='internal' for s in matches):
        return []
    live = {s['id']:s for s in doc['subscriptions'] if s['enabled']}
    return sorted(name for name in allowed if all(s == live.get(s['id']) and name in s.get('autoTools', [])
                                                 for s in matches if name in s.get('tools', []))
                  and any(name in s.get('tools', []) for s in matches))


def call_tool(desc, fn, args, context):
    return fn(context, args) if desc.get('contextual') else fn(args)


def mask(text):
    return re.sub(r'(?i)(?:bearer\s+|(?:token|api[_-]?key|password|secret)\s*[:=]\s*|sk-)[^\s,;]+',
                  '[已脱敏]', str(text))[:600]


def dispatch(config, agents, secretary, messenger, caller, name, arguments, run):
    extension = is_extension(name)
    if caller != 'secretary' and extension:
        task = agents.task(caller)
        settings = json.loads(task['settings'])
        allowed = settings.get('availableTools', settings.get('_availableTools', []))
        tools = agent_extensions(config.read(), task['tool_id'], allowed)
        desc, fn = next(((desc, fn) for desc, fn in tools if desc['name'] == name), (None, None))
        if not fn:
            raise PermissionError('该 Agent 未授权使用此扩展工具')
        if desc.get('subscriptionOnly'):
            session = agents.sessions.get(caller)
            if not session or not desc.get('delegable') or not desc.get('readOnlyHint'):
                raise PermissionError('该工具不支持本轮委派')
            with session.db() as db:
                job = db.execute("SELECT id,status,event FROM jobs WHERE status='running'").fetchone()
            original, matches = agents.group_origin(task, job)
            _, target = dingtalk_notices.authorize(config, original, matches, task=task)
            if target['evidenceTool'] != name or allowed != [name]:
                raise PermissionError('只能使用原订阅指定的只读取证工具')
            state = 'failed'
            try:
                result = call_tool(desc, fn, arguments, ToolContext(config, original, task, tuple(matches)))
                state = 'ok'
                return result
            finally:
                with config.journal.db() as db:
                    db.execute('INSERT INTO attempts(id,name,state,detail) VALUES(?,?,?,?)',
                               (original['id'], name, state, 'agent:' + caller))
        return call_tool(desc, fn, arguments, ToolContext(config, task=task))
    if caller != 'secretary' or not hasattr(config,'journal'):
        return run()
    journal = config.journal
    with secretary.db() as db:
        row = db.execute("SELECT id,event FROM jobs WHERE status='running'").fetchone()
    if not row:
        if extension:
            raise PermissionError('扩展工具需要正在处理的事件')
        return run()
    ident = row['id']
    event = json.loads(row['event'])
    chain = agents.event_chain(event) if event['type']=='agent.report' and name!='get_event_definition' else (ident,)
    origin = chain[0] if chain else None
    state, message = 'ok', ''
    try:
        original = event
        if not chain:
            if name == 'get_agent_result' and arguments.get('taskId') == event['data'].get('taskId'):
                return run()
            raise PermissionError('回报来源未核实，不能执行操作')
        if origin != ident and name != 'get_event_definition':
            with secretary.db() as db:
                source = db.execute('SELECT event FROM jobs WHERE id=?', (origin,)).fetchone()
            original = json.loads(source['event']) if source else {}
        if original.get('type') == MESSAGE_REACTION and name != 'get_event_definition':
            query = (name == 'get_agent_result' and event['type'] == 'agent.report'
                     and arguments.get('taskId') == event['data'].get('taskId'))
            if not query and not approved(config, original, name):
                raise PermissionError('表情回应仅可使用本次订阅仍授权的工具')
            check_reaction_scope(config, original, name, arguments)
        if restricted(event['type']) and name != 'get_event_definition':
            # 受限事件不继承同一会话的下一跳权限。只能调用本次明确授权的本机工具。
            if not extension or not approved(config, event, name):
                raise PermissionError('本次事件仅可使用当前订阅授权的本机工具')
        report, delegate = None, None
        matches = journal.matched(origin) if name != 'get_event_definition' else []
        if any(s.get('delivery') == 'self' for s in matches):
            if (name != dingtalk_notices.SELF_PUBLIC or len(matches) != 1 or origin != ident
                    or journal.delivery_policy(ident, event, chain) != 'self' or not approved(config, event, name)):
                raise PermissionError('仅允许本轮事件向授权账号本人发送一次通知')
        if any(s.get('delivery') == 'group' for s in matches):
            if journal.delivery_policy(ident, event, chain) != 'group' or len(matches) != 1:
                raise PermissionError('指定群交付需要唯一授权')
            agent = matches[0]['groupTarget'].get('reportAgent')
            if origin != ident:
                if not agent or name != dingtalk_notices.PUBLIC or not approved(config, original, name):
                    raise PermissionError('回报仅可通过原订阅指定的群通知工具交付')
                delegate = agents.verified_group_task(event, original)
                report = event
            elif agent:
                if name != agent or not approved(config, event, name):
                    raise PermissionError('本次需先委派指定只读 Agent 并等待回报')
                dingtalk_notices.authorize(config, event, matches)
            elif not extension or not approved(config, event, name):
                raise PermissionError('指定群交付仅可使用本轮预授权的取证与通知工具')
        if name in ('reply_dingtalk_message','reply_to_origin'):
            policy = journal.delivery_policy(ident, event, chain)
            if policy == 'internal':
                raise PermissionError('限内部处理，禁止外发')
            if name=='reply_dingtalk_message' and policy == 'origin':
                raise PermissionError('本订阅仅允许使用已核对的原消息回复')
            if name == 'reply_dingtalk_message' and any(s.get('grants') for s in journal.matched(origin)):
                if (original.get('type') != 'dingtalk.message.received'
                        or original['sourceId'] != arguments.get('sourceId')
                        or original['data']['conversation']['id'] != arguments.get('conversationId')):
                    raise PermissionError('仅可在本轮来源及原会话内按次确认回复')
        if name=='reply_to_origin':
            result = messenger.reply_origin(arguments,agents)
        elif extension:
            desc, fn = next(((d, f) for d,f in exposed(config.read()) if d['name']==name), (None, None))
            if not fn or (restricted(event['type']) and not desc.get('local')):
                raise PermissionError('扩展工具未授权')
            bound = original if report else event
            grants = approved(config, bound, name)
            active = getattr(secretary, 'active_settings', None) or {}
            if name in active.get('mcpServers',{}).get('events',{}).get('_autoApproved',[]):
                if bound is not event or name not in automatic_tools(config,event):
                    raise PermissionError('该轮自动授权已过期或被撤销，请重新核对订阅')
            if desc.get('subscriptionOnly') and not grants:
                raise PermissionError('该工具需要本次事件命中仍有效且已授权的订阅')
            context = ToolContext(config, bound, delegate, grants, report, getattr(secretary, 'thread_id', None),
                                  secretary if desc.get('ownerOnly') else None)
            result = call_tool(desc, fn, arguments, context)
        else:
            result = run()
        if name == 'reply_dingtalk_message':
            journal.receipt(ident,arguments['requestKey'],result)
        if isinstance(result,dict):
            message = mask(result.get('status',''))
        return result
    except Exception as exc:
        state, message = 'failed', mask(exc)
        raise
    finally:
        with journal.db() as db:
            db.execute('INSERT INTO attempts(id,name,state,detail) VALUES(?,?,?,?)',(ident,name,state,message))


def invoke(config, agents, secretary, messenger, caller_id, name, arguments):
    """MCP 桥共用一次鉴权和审计，子任务不继承秘书权限。"""
    def run():
        if name in BUILTIN_TOOL_NAMES:
            current = config.read()
            settings = (current['secretary'] if caller_id == 'secretary'
                        else json.loads(agents.task(caller_id)['settings']))
            enabled = configured_mcp_servers(current, settings.get('availableTools', []))['events']
            if not enabled['enabled'] or name not in {tool['name'] for tool in enabled['tools']}:
                raise PermissionError('工具已全局停用或未授权给当前会话')
        if name == 'get_event_definition':
            result = lookup_event_definition(arguments,current.get('eventHandlingRules'))
            if caller_id=='secretary' and hasattr(config,'journal'):
                return config.journal.lookup(secretary,result,current,getattr(agents,'event_chain',None))
            return result
        if name == 'download_dingtalk_image':
            event = image_event(secretary, agents, caller_id)
            return verified_download(config, event, arguments)
        if name == 'reply_dingtalk_message':
            if messenger is None:
                raise ValueError('钉钉发送服务未启动')
            return messenger.call(arguments, caller_id, settings.get('availableTools', []))
        return agents.call(name, arguments, caller_id)
    return dispatch(config, agents, secretary, messenger, caller_id, name, arguments, run)
