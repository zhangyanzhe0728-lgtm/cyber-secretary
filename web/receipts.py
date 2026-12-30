"""工作台只读回执。按原投递查证，不通过重发确认，也不按当前订阅重新计算归属。"""
from datetime import datetime, timezone
import json
import re

from events import adapters
from events.assignment import UNASSIGNED
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from inbox import ownership
from sessions.roles import role_of, target_role


class OriginalSecretary(PermissionError):
    """本人可以切换秘书。返回原分工，不让当前秘书读取另一位的处理进度。"""
    def __init__(self, role_id):
        super().__init__('请切到原秘书核对这次提交')
        self.role_id = role_id


def _identifier(data, source, kind, fields):
    key = data.get('requestKey')
    if set(data) != fields or not isinstance(key, str) or not re.fullmatch('[a-zA-Z0-9_-]{8,80}', key):
        raise ValueError('请求标识无效')
    now = datetime.now(timezone.utc)
    return adapters.make_event(source, kind, key, now.isoformat(), now, {}).id


def _job(secretary, ident, target):
    chats = getattr(secretary, 'conversations', None)
    session = chats.for_target(target) if chats else secretary
    if target != getattr(session, 'target', 'secretary'):
        raise PermissionError('请在原秘书核对提交结果')
    with session.db() as db:
        job = db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()
    return job['status'] if job else None


def owner(data, config, secretary):
    ident = _identifier(data, CHAT_SOURCE, OWNER_MESSAGE, {'op', 'requestKey'})
    journal = config.journal
    with journal.lock, secretary.lock, journal.db() as db:
        row = db.execute('SELECT state,target FROM inbox WHERE id=? AND source=? AND type=?',
                         (ident, CHAT_SOURCE['id'], OWNER_MESSAGE)).fetchone()
        extra = {}
        if row:
            job = _job(secretary, ident, row['target'] or 'secretary')
        else:
            # 本轮补充只存在于原秘书的原生会话库中，不能借此创建新的排队消息。
            job = None
            with secretary.db() as jobs:
                guidance = jobs.execute('SELECT state FROM turn_guidance WHERE id=?', (ident,)).fetchone()
            if guidance:
                extra['guidanceState'] = guidance['state']
        doc = config.read()
    if 'automationProvider' in doc:
        extra['automationProvider'] = doc['automationProvider']
    return dict(id=ident, state=row['state'] if row else 'unknown', revision=doc['revision'],
                enabled=doc['secretary']['enabled'], jobStatus=job, **extra)


def _letters(box, ident, matches, target):
    # 投递事务才是实际交付凭据。相同正文、相关事项、预览和回信都不能代替它。
    links = {}
    for item in box.deliveries(ident, matches):
        if item['id'] not in links:
            links[item['id']] = dict(id=item['id'], seq=item['seq'])
    if links:
        with box.db() as db:
            for key in links:
                message = db.execute('SELECT id,origin FROM letters WHERE id=?', (key,)).fetchone()
                if not message or ownership.original(box, db, message) != target:
                    raise PermissionError('请在原秘书核对这封信')
    return list(links.values())


def manual(data, config, secretary):
    source = data.get('sourceId')
    if not isinstance(source, str) or not source:
        raise ValueError('原来源标识无效')
    # 来源即使已删除，也可用提交时的来源标识查证。调用方不能提供事件、目标或正文。
    ident = _identifier(data, {'id': source}, 'manual.request', {'op', 'requestKey', 'sourceId'})
    journal = config.journal
    with journal.lock, journal.db() as db:
        row = db.execute("""SELECT state,target,matches FROM inbox
                            WHERE id=? AND source=? AND type='manual.request'""", (ident, source)).fetchone()
        if not row:
            return dict(state='unknown')
        if row['target'] == UNASSIGNED:
            if row['state'] != 'held':
                return dict(state=row['state'])
            return dict(state='held', roleConflict=True, id=ident)
        if row['state'] == 'unmatched':
            return dict(state='unmatched')
        target = row['target'] or 'secretary'
        original = journal.role_for(ident)
        if target_role(target) != original:
            raise PermissionError('请到负责秘书的站内信核对原请求')
        if original != role_of(secretary):
            raise OriginalSecretary(original)
        status = _job(secretary, ident, target)
        matches = json.loads(row['matches'])
    letters = _letters(config.mailbox, ident, matches, target)
    return dict(id=ident, state=row['state'], jobStatus=status, letters=letters)
