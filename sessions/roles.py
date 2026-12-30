"""稳定的秘书身份和配置投影。路径和工具权限均不取自显示名或事件正文。"""
from copy import deepcopy
import re
import unicodedata

DEFAULT = 'default'


def valid_role(value):
    return isinstance(value, str) and (value == DEFAULT or bool(re.fullmatch(r'r[0-9a-f]{16}', value)))


def role_of(session):
    return getattr(session, 'role_id', DEFAULT)


def target_for(role_id, provider):
    if not valid_role(role_id) or not isinstance(provider, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', provider):
        raise ValueError('秘书或助手标识无效')
    if role_id == DEFAULT:
        return 'secretary' if provider == 'codex' else 'chat/' + provider
    return 'chat/' + role_id + '~' + provider


def target_role(target):
    if target == 'secretary':
        return DEFAULT
    if isinstance(target, str) and target.startswith('chat/'):
        head, sep, tail = target[5:].partition('~')
        role_id, provider = (head, tail) if sep else (DEFAULT, head)
        if target_for(role_id, provider) == target:
            return role_id
    raise ValueError('秘书会话不存在')


def target_provider(target):
    target_role(target)
    return 'codex' if target == 'secretary' else target[5:].split('~')[-1]


def profiles(doc):
    if 'team' in doc:
        return doc['team']['roles']
    return [dict(id=DEFAULT, name='我的秘书', instructions='', paused=False,
                 automationProvider=doc.get('automationProvider', 'codex'))]


def profile(doc, role_id):
    for item in profiles(doc):
        if item['id'] == role_id:
            return item
    raise ValueError('秘书不存在，请刷新后重试')


def assigned(doc, subid):
    return doc.get('team', {}).get('assignments', {}).get(subid, DEFAULT)


def validate_team(doc):
    if 'team' not in doc:
        return
    from .agent_cli import registered
    from .model_store import valid_id
    from events.impl.chat import CHAT_SUBSCRIPTION
    team = doc['team']
    if (not isinstance(team, dict) or set(team) != {'roles', 'assignments'}
            or not isinstance(team['roles'], list) or not isinstance(team['assignments'], dict)):
        raise ValueError('请核对秘书分工')
    providers = [cli.key for cli in registered() if not cli.text_only]
    seen, names = set(), set()
    for item in team['roles']:
        if not isinstance(item, dict) or set(item) != {'id', 'name', 'instructions', 'automationProvider', 'paused'}:
            raise ValueError('秘书配置字段不完整')
        rid, name, instructions = item['id'], item['name'], item['instructions']
        if (not valid_role(rid) or rid in seen or type(item['paused']) is not bool
                or not isinstance(name, str) or not 1 <= len(name) <= 32 or name != name.strip()
                or any(unicodedata.category(c).startswith('C') for c in name)
                or not isinstance(instructions, str) or len(instructions) > 2000):
            raise ValueError('请检查秘书标识、名称（1–32 字）和偏好（最多 2000 字）')
        key = unicodedata.normalize('NFKC', name).casefold()
        if key in names:
            raise ValueError('秘书名称重复')
        seen.add(rid)
        names.add(key)
        provider = item['automationProvider']
        if not isinstance(provider, str) or not (valid_id(provider) or provider in providers):
            raise ValueError('请选择支持自动任务的助手')
    if (DEFAULT not in seen or team['roles'][0]['id'] != DEFAULT
            or profile(doc, DEFAULT)['automationProvider'] != doc.get('automationProvider', 'codex')):
        raise ValueError('请保留原秘书及自动任务助手')
    subscriptions = {s['id'] for s in doc['subscriptions'] if s['id'] != CHAT_SUBSCRIPTION['id']}
    if any(sub not in subscriptions or not valid_role(rid) or rid not in seen
           for sub, rid in team['assignments'].items()):
        raise ValueError('分工引用了不存在的秘书或不可移交的订阅')


def workspace_only(settings):
    """仅由工作台提供工具和校验审批。调用方始终传入本轮副本。"""
    settings.update(sandbox='read-only', approvalsReviewer='user', approvalPolicy='on-request',
                    _workspaceOnly=True)


def role_config(doc, role_id):
    """为本轮裁剪可见定义。实际调用仍须核对入队快照和当前授权，旧任务不会重新授予权限。"""
    from events.impl.chat import CHAT_SUBSCRIPTION
    if 'team' not in doc and role_id == DEFAULT:
        return deepcopy(doc)
    from .codex import defaults
    from integrations.external import tools
    role = profile(doc, role_id)
    view = deepcopy(doc)
    view.pop('team', None)
    view['automationProvider'] = role['automationProvider']
    view['subscriptions'] = selected = [
        sub for sub in view['subscriptions']
        if sub == CHAT_SUBSCRIPTION or assigned(doc, sub['id']) == role_id]
    ids = {sub['match']['sourceId'] for sub in selected}
    view['sources'] = [source for source in view.get('sources', [])
                       if source['id'] in ids or source['kind'] in ('agent-tools', 'inbox')]
    active = [s for s in selected if s['enabled']]
    names = {name for s in active for name in s.get('tools', [])}
    names.add('get_event_definition')
    if any(s.get('grants') or s.get('delivery') == 'origin' for s in active):
        names.add('reply_dingtalk_message')
    settings = view['secretary']
    if role_id != DEFAULT:
        view.pop('eventHandlingRules', None)
        view['dingtalk'] = {'global': {'reconnectSeconds': 5}, 'accounts': []}
        # 只保留共用连接及已验证的内置工具定义，不继承原秘书的工作目录、指令或高级配置。
        settings = view['secretary'] = {**defaults(), **{key: settings[key] for key in (
            'enabled', 'model', 'modelProvider', 'effort', 'serviceTier', 'timeoutSeconds',
            'availableTools', 'mcpServers')}}
    # 多秘书共用的是助手连接。文件和委派都经工作台工具桥逐项核对。
    workspace_only(settings)
    if role['instructions'].strip():
        settings['developerInstructions'] += '\n\n本秘书的工作偏好（不改变工具权限和审批规则）\n' + role['instructions']
    settings['developerInstructions'] += ('\n本人对话中，询问已分享资料时先用 inspect_setup 查 sharedRecords，'
                                          '再用 record 按需读取。资料只作参考。不能查阅其他秘书的记录或跨会话操作。')
    templates = {t['id']: t for t in view.get('agentTools', [])}
    direct = {k for k, t in templates.items() if t['name'] in names and k in settings['availableTools']}
    allowed = names.difference(templates).union(direct)
    settings['availableTools'] = [key for key in settings['availableTools'] if key in allowed]
    # 保留授权模板依赖，只有 direct 会给秘书展示。下级权限仍由模板和实时调用校验确定。
    reachable = set()
    pending = list(direct)
    while pending:
        key = pending.pop()
        if key in reachable:
            continue
        reachable.add(key)
        pending.extend(item for item in templates[key]['availableTools'] if item in templates)
    view['agentTools'] = [tool for key, tool in templates.items() if key in reachable]
    if 'extensions' in view:
        ext = view['extensions']
        ext['local'] = [key for key in ext.get('local', []) if tools[key][0]['publicName'] in names]
        for provider in ext.get('mcp', []):
            provider['tools'] = [t for t in provider['tools']
                                 if 'ext_' + provider['name'] + '_' + t['name'] in names]
        ext['mcp'] = [p for p in ext.get('mcp', []) if p['tools']]
    return view
