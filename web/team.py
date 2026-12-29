"""本人管理同一工作台内的秘书和分工。保存不触发对话，也不自动复跑历史事件。"""
from copy import deepcopy
import secrets

from configuration import ConfigurationConflict, validate_config
from events import assignment
from events.impl.chat import CHAT_SUBSCRIPTION
from integrations import shared_records
from sessions.roles import DEFAULT, profile, profiles


def summary(chats):
    config = chats.config
    with chats.lock:
        doc = config.read()
        roles = []
        for role in profiles(doc):
            counts = chats.for_role(role['id']).backlog(active_only=True)
            roles.append(dict(role, running=counts.get('running', 0),
                              waiting=counts.get('pending', 0) + counts.get('uncertain', 0)))
        with config.journal.db() as db:
            waiting = dict(db.execute("""SELECT r.role, count(*) FROM event_roles r JOIN inbox i USING(id)
                                        WHERE i.state='paused' GROUP BY r.role"""))
        for role in roles:
            role['waiting'] += waiting.get(role['id'], 0)
        return dict(revision=doc['revision'], current=chats.role_id, roles=roles,
                    assignments=doc.get('team', {}).get('assignments', {}),
                    conflicts=assignment.pending(config.journal, doc))


def transfer(doc, data, rid):
    sid = data['subscriptionId']
    profile(doc, rid)
    if (data.get('allow') is not True or sid == CHAT_SUBSCRIPTION['id']
            or not any(s['id'] == sid for s in doc['subscriptions'])):
        raise ValueError('请核对订阅和工具授权，内置本人对话不可移交')
    mapping = doc['team']['assignments']
    if rid == DEFAULT:
        mapping.pop(sid, None)
    else:
        mapping[sid] = rid


def set_profile(doc, data, chats, rid, create):
    provider = data['automationProvider']
    session = chats.session(provider)
    if chats.providers[provider].text_only:
        raise ValueError('自动任务需要支持工具调用的助手')
    if create or profile(doc, rid)['automationProvider'] != provider:
        status = session.first_use.handle({'action': 'status'})
        if status['phase'] not in ('ready', 'chatgpt', 'apiKey', 'provider') or status.get('quota') == 'limited':
            raise ConfigurationConflict('请先在会话右上角连接可用的助手')
    role = dict(id=rid, name=data['name'], instructions=data['instructions'],
                automationProvider=provider, paused=data['paused'])
    if create:
        doc['team']['roles'].append(role)
        if 'subscriptionId' in data:
            transfer(doc, data, rid)
    else:
        profile(doc, rid).update(role)
        if rid == DEFAULT:
            doc['automationProvider'] = provider


def handle(chats, data):
    action = data.get('action', 'list')
    if action == 'list' and not set(data) - {'op', 'action'}:
        return summary(chats)
    fields = {'assign': {'subscriptionId', 'roleId', 'allow'},
              'save': {'roleId', 'name', 'instructions', 'automationProvider', 'paused'},
              'resolve': {'id', 'version', 'roleId'}, 'share': {'path', 'version', 'roleIds'}}
    rid = data.get('roleId')
    if action == 'resolve' and rid and 'provider' in data:
        if not isinstance(data['provider'], str) or not data['provider']:
            raise ValueError('请选择本次原助手')
        fields['resolve'].add('provider')
    create = action == 'save' and rid == ''
    if create and 'subscriptionId' in data:
        fields['save'].update({'subscriptionId', 'allow'})
    if action not in fields or set(data) != fields[action] | {'op', 'action', 'revision'}:
        raise ValueError('请核对秘书分工操作')
    config, extra = chats.config, {}
    journal = config.journal
    with journal.lock:
        with config.lock:
            doc = config.read()
            if (type(data['revision']) is not int or doc['revision'] != data['revision']
                    or getattr(journal, 'draining', False)):
                raise ConfigurationConflict('工作台或订阅已变化，请刷新后核对')
            if action == 'share':
                shared_records.share(config, doc, data['path'], data['version'], data['roleIds'])
            elif action == 'resolve':
                extra['result'] = assignment.decide(journal, doc, data['id'], data['version'], rid, data.get('provider'))
            else:
                if 'team' not in doc:
                    doc['team'] = dict(roles=deepcopy(profiles(doc)), assignments={})
                if create:
                    rid = 'r' + secrets.token_hex(8)
                if action == 'assign':
                    transfer(doc, data, rid)
                else:
                    set_profile(doc, data, chats, rid, create)
                    extra['savedId'] = rid
                validate_config(doc)
                if not create:
                    config.save(doc, team_change=True)
        # 目录、队列和投递都在共用路由锁内准备。等待工作线程时不持有配置锁。
        if create:
            chats.create_role(rid, doc)
        if extra.get('result') == 'pending':
            journal.recover(chats.root.primary.enqueue, data['id'])
            extra['result'] = 'queued'
        if action == 'save' and not create and not data['paused']:
            journal.recover(chats.root.primary.enqueue, resume_role=rid)
        return dict(summary(chats), **extra)
