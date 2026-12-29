"""订阅预授权的指定群或本人通知。两种授权和发送通道互不替代。"""
import hashlib
import json
import re
import regex

from events.impl.dingtalk import DingTalkAccount
from events.routing import dump, evaluate
from sessions.roles import DEFAULT, assigned
from .dingtalk_messages import DingTalkMessages
from . import dingtalk_digest

NAME = 'group_notice'
PUBLIC = 'ext_local_' + NAME
SELF_NAME = 'self_notice'
SELF_PUBLIC = 'ext_local_' + SELF_NAME
SELF_TOOL = dict(type='function', name=SELF_NAME, displayName='钉钉 · 仅通知本人', readOnlyHint=False,
    description='仅供 deliveryPolicy=self 的事件向授权账号本人的钉钉单聊发送一条文字通知。格式由订阅指定，只传正文，不指定收件人，不发群。结果未知不重发。',
    inputSchema=dict(type='object', properties=dict(content=dict(type='string', description='按本轮格式填写，无凭据和 @。digest 每条一行：名称｜主题｜摘要｜可选的白名单官网 HTTPS 网址。其他格式禁止链接。')),
                     required=['content'], additionalProperties=False))
TOOL = dict(type='function', name=NAME, displayName='钉钉 · 发送订阅群通知', readOnlyHint=False,
    description='仅用于 deliveryPolicy=group 的当前事件。传入一条已核对、已脱敏的纯文本通知正文。'
                '目标群、是否 @所有人及幂等键由订阅绑定，不手写 @，不可传收件人。以回执为准，未知不重发。',
    inputSchema=dict(type='object', properties=dict(content=dict(type='string', description='不含凭据、链接与 @ 标记的群通知正文')),
                     required=['content'], additionalProperties=False))


def validate(sub, groups, accounts, local_readers, agents=()):
    if sub.get('delivery') == 'self':
        target = sub.get('selfTarget')
        if (not isinstance(target, dict)
                or set(target) - {'requiredSections', 'maxLength', 'noEmoji', 'format', 'title', 'linkHosts'} != {'accountId', 'profile'}
                or target.get('format', 'text') not in ('text', 'markdown', 'digest')
                or not isinstance(target['accountId'], str) or target['accountId'] not in accounts
                or accounts[target['accountId']].profile != target['profile']
                or not re.fullmatch(r'[^:,\s]+:[^:,\s]+', target['profile'])
                or type(target.get('maxLength', 1800)) is not int or not 1 <= target.get('maxLength', 1800) <= 1800
                or type(target.get('noEmoji', False)) is not bool
                or sub.get('tools') != [SELF_PUBLIC] or 'groupTarget' in sub
                or sub.get('grants') or 'replyMode' in sub or sub['match']['type'] == 'agent.report'):
            raise ValueError('本人通知仅可绑定一个完整钉钉账号及仅通知本人工具，不能指定聊天或其他工具')
        if target.get('format') == 'digest':
            if target.get('requiredSections'):
                raise ValueError('两行简报使用固定标题，不需要额外栏目')
            dingtalk_digest.validate(target)
        elif 'linkHosts' in target or 'title' in target:
            raise ValueError('仅两行简报可以绑定标题和官网域名')
        validate_sections(target)
        return
    if 'selfTarget' in sub or SELF_PUBLIC in sub.get('tools', []):
        raise ValueError('本人通知授权只能用于仅通知本人交付')
    target = sub.get('groupTarget')
    if sub.get('delivery') != 'group':
        if 'groupTarget' in sub:
            raise ValueError('群通知目标只能绑定到指定群交付')
        return
    if (not isinstance(target, dict)
            or set(target) - {'reportAgent', 'requiredSections'} != {
                'sourceId', 'accountId', 'profile', 'conversationId', 'atAll', 'evidenceTool'}
            or type(target['atAll']) is not bool
            or not all(isinstance(v, str) for k, v in target.items() if k not in ('atAll', 'requiredSections'))
            or (target['sourceId'], target['accountId'], target['conversationId']) not in groups
            or accounts[target['accountId']].profile != target['profile']
            or (target['evidenceTool'] and target['evidenceTool'] not in local_readers.intersection(sub['tools']))):
        raise ValueError('请核对群通知的账号、群聊、@所有人和取证工具授权')
    agent = target.get('reportAgent')
    if (sub.get('grants') or 'replyMode' in sub or PUBLIC not in sub.get('tools', [])
            or set(sub['tools']) - local_readers - {PUBLIC, agent}
            or sub['match']['type'] == 'agent.report'):
        raise ValueError('指定群交付仅可选择群通知、只读取证工具和指定的只读 Agent')
    validate_sections(target)
    if agent:
        from events.registry import tools
        reader = target['evidenceTool']
        template = next((a for a in agents if a['name'] == agent), None)
        if (not template or not template.get('subscriptionOnly') or template['sandbox'] != 'read-only'
                or set(sub['tools']) != {PUBLIC, agent, reader} or template['availableTools'] != [reader]
                or not any(d['publicName'] == reader and d.get('delegable') and d.get('subscriptionOnly')
                           for d, _ in tools.values())):
            raise ValueError('请绑定仅限订阅的只读 Agent，Agent 只能使用本订阅指定的可委派取证工具')


def validate_sections(target):
    sections = target.get('requiredSections', [])
    if (not isinstance(sections, list) or len(sections) > 10
            or any(not isinstance(s, str) or not re.fullmatch(r'[\w -]{1,32}', s) or not s.strip()
                   for s in sections) or len(set(sections)) != len(sections)):
        raise ValueError('必填栏目应为不重复的短标题')


def require_sections(target, text):
    """回报和群正文都必须提供配置的栏目，避免转述时漏掉必要结论。"""
    for title in target.get('requiredSections', []):
        label = re.escape(title)
        if target.get('format') == 'markdown':
            if not re.search(rf'(?m)^#{{1,4}}[ \t]+{label}(?=\s|$)', text):
                raise ValueError(f'请用 Markdown 标题单独列出「{title}」')
            continue
        if not re.search(rf'(?m)^[ \t]*(?:【{label}】|{label}[：:])[ \t]*[^\s【：:]', text):
            raise ValueError(f'请单独一行填写【{title}】及具体内容')


def _enabled(doc, target, policy):
    if policy == 'self':
        return SELF_NAME in doc.get('extensions', {}).get('local', [])
    agent, reader = target.get('reportAgent'), target['evidenceTool']
    return (NAME in doc.get('extensions', {}).get('local', [])
            and (not reader or reader in {'ext_local_' + n for n in doc['extensions']['local']})
            and (not agent or any(t['name'] == agent and t['enabled'] and t.get('subscriptionOnly')
                 and t['id'] in doc['secretary']['availableTools'] and t['sandbox'] == 'read-only'
                 and t['availableTools'] == [reader] for t in doc['agentTools'])))


def _known_group_echo(db, doc, event):
    """只拦截可由原始订阅和成功回执共同证明的本机群通知。"""
    if event['type'] != 'dingtalk.message.received':
        return False
    mid = event['data'].get('messageId')
    chat = event['data'].get('conversation', {}).get('id')
    source = next((s for s in doc['sources'] if s['id'] == event['sourceId'] and s['kind'] == 'dingtalk'), None)
    if not source or not mid or not chat:
        return False
    account = source['config']['accountId']
    profile = next((a['profile'] for a in doc['dingtalk']['accounts'] if a['id'] == account), None)
    rows = db.execute("""SELECT i.matches, v.document FROM receipts r
        JOIN inbox i ON i.id=r.id JOIN versions v ON v.revision=i.revision
        WHERE CAST(json_extract(r.detail,'$.messageId') AS TEXT)=?
          AND json_extract(r.detail,'$.conversationId')=?
          AND json_extract(r.detail,'$.status') IN ('sent','delivered','success')
          AND json_extract(r.detail,'$.requestKey')='notice:'||r.id""", (str(mid), chat))
    for row in rows:
        matches = json.loads(row['matches'])
        for sub in json.loads(row['document'])['subscriptions']:
            if sub['id'] in matches and sub.get('delivery') == 'group':
                target = sub['groupTarget']
                if (target['accountId'], target['profile'], target['conversationId']) == (account, profile, chat):
                    return True
    return False


def authorize(config, event, subscriptions, *, task=None, report=None, sending=False, require_evidence=False, policy='group'):
    journal, doc = config.journal, config.read()
    if (not event or len(subscriptions) != 1 or policy not in ('group', 'self')
            or journal.policy(event['id']) != policy):
        raise PermissionError('需要唯一、有效的对应通知授权')
    sub = subscriptions[0]
    role = journal.role_for(event['id']) if 'team' in doc else DEFAULT
    if 'team' in doc and (assigned(doc, sub['id']) != role
                          or task and json.loads(task['settings']).get('_role', DEFAULT) != role):
        raise PermissionError('通知授权与原秘书不匹配')
    target = sub.get(policy + 'Target')
    tool = SELF_PUBLIC if policy == 'self' else PUBLIC
    # 旧事件不沿用新群、新账号、不同的 @ 范围或不同的证据要求。
    if (not target or sub.get('delivery') != policy or tool not in sub.get('tools', [])
            or not _enabled(doc, target, policy)
            or evaluate(doc, event)[1] != [sub]):
        raise PermissionError('订阅已变更、停用或有冲突，不允许发送')
    agent = target.get('reportAgent')
    if task and (not agent or task['tool_name'] != agent or task['caller_job_id'] != event['id']
                 or not any(t['id'] == task['tool_id'] and t['name'] == agent for t in doc['agentTools'])):
        raise PermissionError('委派任务与本次订阅不匹配')
    if sending and bool(agent) != bool(task and report):
        raise PermissionError('只能在指定 Agent 真实回报后发送本次通知')
    with journal.db() as db:
        record = db.execute('SELECT * FROM inbox WHERE id=?', (event['id'],)).fetchone()
        if (not record or record['state'] not in ('pending', 'queued') or record['target'] not in journal.secretary_targets
                or record['type'] != event['type'] or record['source'] != event['sourceId']
                or record['fingerprint'] != hashlib.sha256(dump(event['data']).encode()).hexdigest()):
            raise PermissionError('当前事件与原始收件不一致')
        if not db.execute("SELECT 1 FROM lookups WHERE id=? AND json_extract(value,'$.type')=?",
                          (event['id'], event['type'])).fetchone():
            raise PermissionError('请先查询本轮事件规则')
        if report and not db.execute("SELECT 1 FROM lookups WHERE id=? AND json_extract(value,'$.type')=?",
                                     (report['id'], report['type'])).fetchone():
            raise PermissionError('请先查询本轮回报的事件规则')
        if policy == 'group' and _known_group_echo(db, doc, event):
            raise PermissionError('已识别本机群通知回流，禁止再次自动通知')
        reader = target.get('evidenceTool')
        if reader and (sending or require_evidence):
            found = db.execute("SELECT detail FROM attempts WHERE id=? AND name=? AND state='ok'",
                               (event['id'], reader)).fetchall()
            if not found or (agent and not any(row[0] == 'agent:' + task['id'] for row in found)):
                raise PermissionError('请先调用当前事件授权的取证工具 ' + reader)
        changes = db.execute('SELECT document FROM versions WHERE revision>=? AND revision<=?',
                             (record['revision'], doc['revision'])).fetchall()
        # 即使授权曾短暂撤回再恢复，旧的排队事件也不能自动外发。
        for row in changes:
            old = json.loads(row[0])
            if (assigned(old, sub['id']) != role or sub not in old['subscriptions'] or not _enabled(old, target, policy)
                    or not any(s['id'] == event['sourceId'] and s in doc['sources'] for s in old['sources'])):
                raise PermissionError('事件入队后来源或通知授权有过变更，已停止外发')
    account = next((a for a in doc['dingtalk']['accounts'] if a['id'] == target['accountId']
                    and a['profile'] == target['profile']), None)
    if policy == 'self':
        if not account or task or report:
            raise PermissionError('本人通知账号失效或非原事件')
        return DingTalkAccount(**account), target
    if not account or not any(s['kind'] == 'dingtalk' and s['id'] == target['sourceId']
                              and s['config']['accountId'] == account['id']
                              and any(c['type'] == 'group' and c['id'] == target['conversationId']
                                      for c in s['config']['conversations']) for s in doc['sources']):
        raise PermissionError('已授权的账号或群不存在')
    return DingTalkAccount(**account), target


def send(context, args):
    return _send(context, args, 'group')


def send_self(context, args):
    return _send(context, args, 'self')


def _send(context, args, policy):
    if not isinstance(args, dict) or set(args) != {'content'} or not isinstance(args['content'], str):
        raise ValueError('只允许填写通知正文 content')
    content = args['content'].strip()
    if not content or len(content) > 4000 or re.search(
            r'(?i)@|[\x00-\x08\x0b-\x1f]|(?:authorization|password|cookie|token|api[_-]?key|secret)'
            r'\s*[:=]|\bbearer\s+|\bsk-[\w-]{10,}|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b', content):
        raise ValueError('请提供非空脱敏正文，去掉凭据和 @ 标记')
    config = context.config
    with config.lock:
        if 'team' in config.read() and config.journal.role_for(context.event['id']) != context.role_id:
            raise PermissionError('通知与负责秘书不匹配')
        account, target = authorize(config, context.event, context.subscriptions, task=context.task,
                                    report=context.report, sending=True, policy=policy)
        fmt = target.get('format', 'text')
        if policy == 'self' and fmt == 'digest':
            content = dingtalk_digest.render(content, target, context.event['occurredAt'])
        elif len(content) > 1800 or re.search('https?://', content, re.I):
            raise ValueError('请提供不含链接的 1–1800 字脱敏正文')
        require_sections(target, content)
        ident = context.event['id']
        messages = DingTalkMessages(config, config.path.parent)
        if policy == 'self':
            if fmt != 'digest' and len(content) > target.get('maxLength', 1800):
                raise ValueError('请将正文精简到订阅的字数上限以内')
            if target.get('noEmoji') and regex.search(r'[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\u20e3\ufe0f]', content):
                raise ValueError('此订阅只发送纯文字，请移除表情')
            if fmt == 'markdown':
                dingtalk_digest.validate_markdown(content)
            result = messages.notify_self(account, ident, content,
                                          body_format='markdown' if fmt == 'digest' else fmt,
                                          link_hosts=target.get('linkHosts', ()))
        else:
            result = messages.notify(account, target, ident, content)
        config.journal.receipt(ident, 1, result)
    return {k: result[k] for k in ('status', 'atAll', 'messageId', 'sentAt', 'notice', 'deduplicated',
                                    'errorCode', 'error') if k in result}
