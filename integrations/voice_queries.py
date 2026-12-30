"""从本人选择的订阅解析原事项。设备只看经核对的状态，不接收助手答复或外部消息。"""
from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import unicodedata

from events.impl.voice import LOCAL, REQUEST, phrases
from events.registry import event_properties, register_tool
from sessions.roles import DEFAULT, assigned, profile, target_provider, target_role


def register():
    register_tool(dict(
        type='function', name=LOCAL, displayName='核对授权事项进度',
        description='仅返回本次配对设备已确认查询的原事项状态，不接受自选编号、字段或正文。',
        readOnlyHint=True, allowSubscriptionApproval=True,
        inputSchema=dict(type='object', properties={}, required=[], additionalProperties=False)),
        read_status, contextual=True, scoped=True)


def read_status(context, args):
    portal = getattr(context.config, 'voice', None)
    if (not portal or args != {} or not context.event or context.event.get('type') != REQUEST
            or len(context.subscriptions) != 1 or context.task is not None):
        raise PermissionError('需要配对设备的本次只读查询')
    return portal.read_status(context.role_id, context.event, context.subscriptions[0]['id'])


def _targets(doc, role):
    def eligible(kind):
        scope = event_properties(kind)
        return not scope.get('restricted') and not scope.get('origin')

    return {s['id']: s for s in doc['subscriptions']
            if s['enabled'] and assigned(doc, s['id']) == role
            and eligible(s['match']['type'])}


def targets(doc, role):
    return [dict(id=k, name=v.get('name') or k) for k, v in _targets(doc, role).items()]


def add_query(config, doc, role, data):
    """使用已发布的模板添加可编辑的来源和订阅。设备授权仍需本人逐台决定。"""
    name, words = data.get('name'), data.get('phrases')
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 48
            or any(unicodedata.category(c).startswith('C') for c in name)
            or not isinstance(words, str)):
        raise ValueError('请填写查询名称和允许的短语')
    if (not isinstance(data.get('targetId'), str) or data['targetId'] not in _targets(doc, role)
            or profile(doc, role)['paused']):
        raise ValueError('请重新选择这位秘书已启用的事项订阅')
    spec = json.loads(Path(__file__).with_name('voice_query.json').read_text('utf-8'))
    key = 'voice-' + secrets.token_hex(8)
    src, sub = spec['source'], spec['subscription']
    src.update(id=key, name=name.strip())
    src['config'].update(subscriptionId=data['targetId'], phrases=words.strip())
    sub.update(id=key + '-read', name=name.strip(), enabled=True)
    sub['match']['sourceId'] = key
    doc['sources'].append(src)
    doc['subscriptions'].append(sub)
    local = doc.setdefault('extensions', {}).setdefault('local', [])
    if LOCAL not in local:
        local.append(LOCAL)
    if role != DEFAULT:
        doc['team']['assignments'][sub['id']] = role
    config.save(doc, team_change=True)


def bindings(doc, role):
    """只给唯一可执行的、同秘书的查询签发授权。停用或改派立即使原范围不再匹配。"""
    from configuration import missing_tools
    if LOCAL not in doc.get('extensions', {}).get('local', ()) or profile(doc, role)['paused']:
        return {}
    sources = {s['id']: s for s in doc['sources']}
    eligible = _targets(doc, role)
    result = {}
    active = {}
    for sub in doc['subscriptions']:
        if sub['enabled'] and sub['match']['type'] == REQUEST:
            active.setdefault(sub['match']['sourceId'], []).append(sub)
    for source_id, matches in active.items():
        if len(matches) != 1:
            continue
        sub = matches[0]
        src = sources[source_id]
        original = eligible.get(src['config']['subscriptionId'])
        if (not original or assigned(doc, sub['id']) != role or missing_tools(doc, sub)
                or not sub.get('rules')):
            continue
        result[sub['id']] = dict(source=src, subscription=sub, original=original,
                                 originalSource=sources[original['match']['sourceId']],
                                 processor=profile(doc, role)['automationProvider'])
    return result


def _scope(binding):
    sub = binding['original']
    config = binding['source']['config']
    fields = ['收件时间、事件短编号、处理进度和原信状态']
    if config['showNumber'] == 'yes':
        fields.append('数字编号')
    if json.loads(config['stateLabels']):
        fields.append('配置的原事件状态名称')
    return f"{sub.get('name') or sub['id']}（{sub['id']}）最近一件 · " + '、'.join(fields)


def choices(doc, role):
    return [dict(id=sid, name=b['subscription'].get('name') or sid,
                 scope=_scope(b),
                 phrases=phrases(b['source']['config'])) for sid, b in bindings(doc, role).items()]


def latest(config, hub, role, binding):
    """收件时的来源、分工和订阅必须与本次授权一致，只取最近一次实际交给原队列的请求。"""
    sub = binding['original']
    with config.journal.db() as db:
        row = db.execute("""SELECT id,revision,received,target,matches FROM inbox i
            WHERE source=? AND type=? AND state='queued'
              AND EXISTS (SELECT 1 FROM json_each(i.matches) WHERE value=?)
            ORDER BY julianday(received) DESC,rowid DESC LIMIT 1""",
            (sub['match']['sourceId'], sub['match']['type'], sub['id'])).fetchone()
    if not row or target_role(row['target']) != role or json.loads(row['matches']) != [sub['id']]:
        return None
    old = config.journal.revision(row['revision'])
    if (sub not in old['subscriptions'] or binding['originalSource'] not in old['sources']
            or assigned(old, sub['id']) != role or config.journal.role_for(row['id']) != role):
        return None
    session = hub.for_role(role).session(target_provider(row['target']))
    with session.db() as db:
        item = db.execute('SELECT event FROM jobs WHERE id=?', (row['id'],)).fetchone()
    if not item:
        return None
    event = json.loads(item['event'])
    if (event['id'] != row['id'] or event['type'] != sub['match']['type']
            or event['sourceId'] != sub['match']['sourceId']):
        return None
    view = binding['source']['config']
    data = event['data']
    number = str(data.get('number', '')) if view['showNumber'] == 'yes' else ''
    if view['showNumber'] == 'yes' and not re.fullmatch(r'[0-9]{1,12}', number):
        return None
    # 仅允许明确指定的数字编号和映射后的状态名。原文、链接、标题和回复不进入结果。
    label = json.loads(view['stateLabels']).get(str(data.get('state','')), '')
    stamp = datetime.fromisoformat(row['received']).astimezone()
    return dict(id=row['id'], target=row['target'], stamp=stamp.strftime('%Y-%m-%d %H:%M:%S'),
                number=number, label=label, subscription=sub['id'])


def _letter_progress(config, role, reference):
    """只判断这次原事件是否有唯一、同订阅、同处理方的原信。"""
    with config.mailbox.db() as db:
        rows = db.execute("""SELECT l.kind, l.state FROM letters l JOIN letter_targets t ON t.letter=l.id
            WHERE l.origin=? AND l.subscription=? AND t.role_id=? AND t.target=? LIMIT 2""",
            (reference['id'], reference['subscription'], role, reference['target'])).fetchall()
    if len(rows) != 1:
        return ''
    kind, state = rows[0]
    if kind == 'notice':
        return '已收到站内通知，请在工作台查看原信。'
    return {'attention': '原信等待你确认，请打开工作台。', 'working': '原信仍在跟进。',
            'pending': '请在工作台核对原信。', 'submitted': '原信已有反馈，处理结果待核对。',
            'done': '原信已处理完毕。'}.get(state, '')


def progress(config, hub, role, reference):
    """查询原队列和回执，不解析原文和模型回复，也不把一个会话轮次结束当作业务办结。"""
    ident, target = reference['id'], reference['target']
    if (config.journal.target_for(ident) != target or target_role(target) != role
            or config.journal.role_for(ident) != role):
        raise PermissionError('原事项已变化')
    session = hub.for_role(role).session(target_provider(target))
    with session.db() as db:
        row = db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()
    if not row:
        raise ValueError('原事项暂无可核对的记录')
    with config.journal.db() as db:
        if config.journal.uncertain_receipt(db, ident):
            return '交付结果待核对，请打开工作台。'
    result = {'pending': '原事项正在排队。', 'running': '原事项正在处理。',
            'completed': '原事项已结束一轮处理，最终结果请在工作台核对。',
            'stopped': '原事项本轮已停止。', 'failed': '原事项本轮处理失败，请在工作台核对。'
            }.get(row['status'], '原事项结果待核对，请打开工作台。')
    if row['status'] == 'completed':
        result = _letter_progress(config, role, reference) or result
    return ('原事件状态为“' + reference['label'] + '”。' if reference['label'] else '') + result
