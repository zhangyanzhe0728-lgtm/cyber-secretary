"""统一校验正在处理的会话、订阅快照与当前授权，向已注册工具传入可信上下文。"""
from dataclasses import dataclass
import json
import re

from events.catalog import restricted
from events.impl.chat import CHAT_SUBSCRIPTION
from events.impl.dingtalk import MESSAGE_REACTION
from integrations import dingtalk_notices
from integrations.dingtalk_images import verified_download, image_event
from integrations.dingtalk_reactions import check_reaction_scope, check_reply_scope
from .tools import configured_mcp_servers, lookup_event_definition
from .roles import DEFAULT, assigned, role_config, role_of
from .tool_config import AGENT_CONTROL_DEFINITIONS, BUILTIN_TOOL_NAMES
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
    role_id: str = DEFAULT


def in_scope(config, document, ident, role_id, secretary=None):
    """先查本机收件归属。共享连接、外部正文和助手提交的标识均不能代替发起秘书。"""
    if 'team' not in document:
        return role_id == DEFAULT
    try:
        return (config.journal.role_for(ident) == role_id and
                (secretary is None or config.journal.target_for(ident) == getattr(secretary, 'target', 'secretary')))
    except (KeyError, ValueError):
        return False


def approved(config, event, name, *, document=None, role_id=None):
    """只有收件时已授权、当前仍由同一秘书负责且授权未撤销的规则才能执行。"""
    doc = document or config.read()
    if role_id is None:
        role_id = config.journal.role_for(event['id']) if 'team' in doc else DEFAULT
    if not in_scope(config, doc, event['id'], role_id):
        return ()
    live = {s['id']: s for s in doc['subscriptions'] if s['enabled']
            and (s == CHAT_SUBSCRIPTION or assigned(doc, s['id']) == role_id)}
    return tuple(s for s in config.journal.matched(event['id']) if
                 (current := live.get(s['id'])) and current['match'] == s['match']
                 and name in s.get('tools', []) and name in current.get('tools', []))


def _arguments(meta):
    args = meta.get('tool_params') or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    return args if isinstance(args, dict) else None


def _control_current(session, name, args, doc):
    manager = getattr(session, 'agent_manager', None)
    caller = session.identity_task_id
    if not manager or not args or not isinstance(args.get('taskId'), str):
        return False
    if caller != 'secretary' and manager.sessions.get(caller) is not session:
        return False
    try:
        if name == 'report_to_caller':
            return (caller != 'secretary' and args['taskId'] == caller
                    and manager.bound_task(caller)['caller_thread_id'] == args.get('targetThreadId'))
        task = manager.owned_task(args['taskId'], caller)
        return name == 'get_agent_result' or (task['caller_thread_id'] == session.thread_id
                                              and manager.live_delegation(task, doc))
    except ValueError:
        return False


def approval_current(config, secretary, request):
    """原会话显示或接受一次性工具授权前，核对服务器掌握的工具与订阅，绝不执行工具。"""
    method, params = request.get('method'), request.get('params') or {}
    caller = getattr(secretary, 'identity_task_id', 'secretary')
    if caller != 'secretary' and method in ('item/commandExecution/requestApproval',
                                            'item/fileChange/requestApproval', 'item/permissions/requestApproval'):
        # 分工模式的受托操作只经工作台工具桥。旧原生请求不能在开通后补授。
        return 'team' not in config.published_snapshot()
    if method != 'workspace/toolApproval' and not (
            method=='mcpServer/elicitation/request' and params.get('serverName')=='secretary_events'):
        return True
    meta = params.get('_meta') or {}
    name = meta.get('tool_name')
    if not isinstance(name, str):
        return True
    doc = config.published_snapshot()
    role = role_of(secretary)
    team = 'team' in doc
    if not team and not is_extension(name):
        return True
    if not doc['secretary']['enabled']:
        return False
    if team and (name == 'report_to_caller' or any(d['name'] == name for d in AGENT_CONTROL_DEFINITIONS)):
        return _control_current(secretary, name, _arguments(meta), doc)
    if caller != 'secretary':
        manager = getattr(secretary, 'agent_manager', None)
        if not manager or manager.sessions.get(caller) is not secretary or role_of(manager.secretary) != role:
            return False
        task = manager.bound_task(caller)
        if task['completion'] or task['cycle'] != secretary.task_cycle:
            return False
        allowed = manager.child_permissions(task, doc)
        if is_extension(name):
            return any(d['name'] == name for d, _ in agent_extensions(doc, task['tool_id'], allowed))
        if name in BUILTIN_TOOL_NAMES:
            events = configured_mcp_servers(doc, allowed)['events']
            return events['enabled'] and any(t['name'] == name for t in events['tools'])
        return any(t['id'] in allowed and t['enabled'] and t['name'] == name for t in doc['agentTools'])
    view = role_config(doc, role)
    if is_extension(name):
        definition = next((d for d,_ in exposed(view) if d['name']==name), None)
    elif name in BUILTIN_TOOL_NAMES:
        enabled = configured_mcp_servers(view, view['secretary']['availableTools'])['events']
        definition = next((d for d in enabled['tools'] if enabled['enabled'] and d['name']==name), None)
    else:
        definition = next((t for t in view['agentTools'] if t['enabled'] and t['name'] == name
                           and t['id'] in view['secretary']['availableTools']), None)
    if not definition:
        return False
    with secretary.db() as db:
        job = db.execute("""SELECT id,event,json_extract(event,'$.type') AS type,
                          json_extract(event,'$.data.callerJobId') AS parent
                          FROM jobs WHERE status='running' LIMIT 1""").fetchone()
    if not job or not in_scope(config, doc, job['id'], role, secretary):
        return False
    if name == 'get_event_definition':
        return True
    if team and name == 'reply_dingtalk_message':
        try:
            check_reply_scope(config, doc, json.loads(job['event']), _arguments(meta), role)
        except (ValueError, PermissionError, KeyError, TypeError):
            return False
    if team or restricted(job['type']) or definition.get('subscriptionOnly'):
        # 与 dispatch 的绑定保持一致。仅受托的指定群通知继承派单授权，其余回报按本轮核对。
        source = job
        if job['type']=='agent.report' and name==dingtalk_notices.PUBLIC and job['parent']:
            if any(s.get('delivery')=='group' for s in config.journal.matched(job['parent'])):
                source = {'id': job['parent']}
        grants = approved(config, source, name, document=doc, role_id=role)
        if 'subscriptionId' in definition.get('inputSchema', {}).get('properties', {}):
            args = _arguments(meta)
            return isinstance(args, dict) and sum(args.get('subscriptionId', s['id']) == s['id'] for s in grants)==1
        return bool(grants)
    return True


def automatic_tools(config, event, secretary=None):
    """仅对本轮明确预授权的本地工具生效。入队快照和当前订阅均须一致。"""
    doc = config.read()
    role = role_of(secretary)
    if not in_scope(config, doc, event['id'], role, secretary):
        return []
    view = role_config(doc, role)
    allowed = {t['name'] for t,_ in exposed(view) if t.get('local') and t.get('subscriptionOnly')
               and t.get('allowSubscriptionApproval')}
    if not allowed:
        return []
    matches = config.journal.matched(event['id'])
    if not matches or any(s.get('delivery')!='internal' for s in matches):
        return []
    live = {s['id']:s for s in view['subscriptions'] if s['enabled']}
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
    doc = config.read()
    role = role_of(secretary)
    if getattr(agents, 'secretary', secretary) is not secretary or (role != DEFAULT and 'team' not in doc):
        raise PermissionError('工具桥和原秘书会话不匹配')
    if caller != 'secretary':
        task = agents.bound_task(caller)
        if 'team' in doc:
            child = agents.sessions.get(caller)
            if not child or role_of(child) != role or task['completion']:
                raise PermissionError('受托会话已关闭或与秘书身份不匹配')
            with child.db() as db:
                if not db.execute("SELECT 1 FROM jobs WHERE status='running'").fetchone():
                    raise PermissionError('受托工具需要正在处理的任务')
    if caller != 'secretary' and extension:
        allowed = agents.child_permissions(task, doc)
        tools = agent_extensions(doc, task['tool_id'], allowed)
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
                result = call_tool(desc, fn, arguments, ToolContext(config, original, task, tuple(matches), role_id=role))
                state = 'ok'
                return result
            finally:
                with config.journal.db() as db:
                    db.execute('INSERT INTO attempts(id,name,state,detail) VALUES(?,?,?,?)',
                               (original['id'], name, state, 'agent:' + caller))
        return call_tool(desc, fn, arguments, ToolContext(config, task=task, role_id=role))
    if caller != 'secretary' or not hasattr(config,'journal'):
        return run()
    journal = config.journal
    with secretary.db() as db:
        row = db.execute("SELECT id,event FROM jobs WHERE status='running'").fetchone()
    if not row:
        if extension or 'team' in doc:
            raise PermissionError('扩展工具需要正在处理的事件')
        return run()
    ident = row['id']
    if not in_scope(config, doc, ident, role, secretary):
        raise PermissionError('本次事件不属于当前秘书和助手')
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
            if not in_scope(config, doc, origin, role, secretary):
                raise PermissionError('回报和派单的发起秘书不匹配')
            with secretary.db() as db:
                source = db.execute('SELECT event FROM jobs WHERE id=?', (origin,)).fetchone()
            original = json.loads(source['event']) if source else {}
        if original.get('type') == MESSAGE_REACTION and name != 'get_event_definition':
            query = (name == 'get_agent_result' and event['type'] == 'agent.report'
                     and arguments.get('taskId') == event['data'].get('taskId'))
            if not query and not approved(config, original, name, role_id=role):
                raise PermissionError('表情回应仅可使用本次订阅仍授权的工具')
            check_reaction_scope(config, original, name, arguments)
        if restricted(event['type']) and name != 'get_event_definition':
            # 受限事件不继承同一会话的下一跳权限。只能调用本次明确授权的本机工具。
            if not extension or not approved(config, event, name, role_id=role):
                raise PermissionError('本次事件仅可使用当前订阅授权的本机工具')
        report, delegate = None, None
        matches = journal.matched(origin) if name != 'get_event_definition' else []
        if any(s.get('delivery') == 'self' for s in matches):
            if (name != dingtalk_notices.SELF_PUBLIC or len(matches) != 1 or origin != ident
                    or journal.delivery_policy(ident, event, chain) != 'self' or not approved(config, event, name, role_id=role)):
                raise PermissionError('仅允许本轮事件向授权账号本人发送一次通知')
        if any(s.get('delivery') == 'group' for s in matches):
            if journal.delivery_policy(ident, event, chain) != 'group' or len(matches) != 1:
                raise PermissionError('指定群交付需要唯一授权')
            agent = matches[0]['groupTarget'].get('reportAgent')
            if origin != ident:
                if not agent or name != dingtalk_notices.PUBLIC or not approved(config, original, name, role_id=role):
                    raise PermissionError('回报仅可通过原订阅指定的群通知工具交付')
                delegate = agents.verified_group_task(event, original)
                report = event
            elif agent:
                if name != agent or not approved(config, event, name, role_id=role):
                    raise PermissionError('本次需先委派指定只读 Agent 并等待回报')
                dingtalk_notices.authorize(config, event, matches)
            elif not extension or not approved(config, event, name, role_id=role):
                raise PermissionError('指定群交付仅可使用本轮预授权的取证与通知工具')
        if 'team' in doc and name in BUILTIN_TOOL_NAMES - {'get_event_definition'}:
            if not approved(config, event, name, role_id=role):
                raise PermissionError('当前秘书未获得本次事件的工具授权')
        if name in ('reply_dingtalk_message','reply_to_origin'):
            policy = journal.delivery_policy(ident, event, chain)
            if policy == 'internal':
                raise PermissionError('限内部处理，禁止外发')
            if name=='reply_dingtalk_message' and policy == 'origin':
                raise PermissionError('本订阅仅允许使用已核对的原消息回复')
            if name == 'reply_dingtalk_message' and 'team' in doc:
                check_reply_scope(config, doc, event, arguments, role)
            elif name == 'reply_dingtalk_message' and any(s.get('grants') for s in journal.matched(origin)):
                if (original.get('type') != 'dingtalk.message.received'
                        or original['sourceId'] != arguments.get('sourceId')
                        or original['data']['conversation']['id'] != arguments.get('conversationId')):
                    raise PermissionError('仅可在本轮来源及原会话内按次确认回复')
        if name=='reply_to_origin':
            result = messenger.reply_origin(arguments,agents)
        elif extension:
            current = config.read()
            view = role_config(current, role)
            desc, fn = next(((d, f) for d,f in exposed(view) if d['name']==name), (None, None))
            if not fn or (restricted(event['type']) and not desc.get('local')):
                raise PermissionError('扩展工具未授权')
            bound = original if report else event
            grants = approved(config, bound, name, document=current, role_id=role)
            active = getattr(secretary, 'active_settings', None) or {}
            if name in active.get('mcpServers',{}).get('events',{}).get('_autoApproved',[]):
                if bound is not event or name not in automatic_tools(config, event, secretary):
                    raise PermissionError('该轮自动授权已过期或被撤销，请重新核对订阅')
            if ('team' in current or desc.get('subscriptionOnly')) and not grants:
                raise PermissionError('该工具需要本次事件命中仍有效且已授权的订阅')
            context = ToolContext(config, bound, delegate, grants, report, getattr(secretary, 'thread_id', None),
                                  secretary if desc.get('ownerOnly') else None, role)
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
            doc = config.read()
            current = role_config(doc, role_of(secretary))
            if caller_id == 'secretary':
                settings = current['secretary']
            else:
                task = agents.bound_task(caller_id)
                settings = {'availableTools': agents.child_permissions(task, doc)}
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
            if 'team' in doc:
                if caller_id != 'secretary':
                    raise PermissionError('请将执行结果回报原秘书核对交付范围')
                with config.lock:
                    with secretary.db() as db:
                        row = db.execute("SELECT event FROM jobs WHERE status='running'").fetchone()
                    event = json.loads(row[0]) if row else {}
                    current = config.read()
                    check_reply_scope(config, current, event, arguments, role_of(secretary))
                    if config.journal.target_for(event['id']) != secretary.target:
                        raise PermissionError('原会话的回复授权已失效')
                    sender = secretary.target if role_of(secretary) != DEFAULT else caller_id
                    return messenger.call(dict(arguments, sourceId=event['sourceId']), sender, settings['availableTools'])
            return messenger.call(arguments, caller_id, settings.get('availableTools', []))
        return agents.call(name, arguments, caller_id)
    return dispatch(config, agents, secretary, messenger, caller_id, name, arguments, run)
