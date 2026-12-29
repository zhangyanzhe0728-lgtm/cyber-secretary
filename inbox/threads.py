"""同一事项的一封信。目标由工具核对，版本与本人回执在收件箱事务中绑定。"""
import json

from . import ownership
from .storage import digest, encode, field, one, stamp, uid


def _current(db, ident):
    return one(db, 'SELECT * FROM thread_versions WHERE letter=? ORDER BY seq DESC LIMIT 1', ident)


def _find(box, db, subscription, purpose, case, target):
    row = db.execute('SELECT id,origin,kind FROM letters WHERE subscription=? AND purpose=? AND case_key=?',
                     (subscription, purpose, case)).fetchone()
    if not row:
        return None
    ownership.check(box, db, row, target)
    if row['kind'] != 'thread':
        raise PermissionError('原信不支持版本更新，请核对事项标识')
    return one(db, 'SELECT * FROM letters WHERE id=?', row['id'])


def bind_reply(db, info, version, choice, response):
    """仅由工作台本人提交入口调用。每版最多消耗一次，重投复用原回执。"""
    current = _current(db, info['id'])
    if (not current['label'] or current['version'] != version or current['reply']
            or info['state'] != current['state'] or info['state'] not in ('attention', 'working')):
        raise ValueError('当前版本不接受回执或已更新，请刷新站内信后核对')
    if choice and (current['state'] != 'attention' or choice != current['label']):
        raise ValueError('本次仅可补充信息，请先核对新版本')
    db.execute('UPDATE thread_versions SET reply=? WHERE version=?', (response, version))


def _verified_reply(box, db, event, info, current, *, allow_applied=False):
    if (not isinstance(event, dict) or not isinstance(event.get('data'), dict)
            or not isinstance(event.get('id'), str) or not event['id']
            or 'sourceId' not in event or 'type' not in event):
        raise PermissionError('需要当前版本的本人回执')
    response, message = box.bound(db, event, threaded=True)
    if message['id'] != info['id'] or response['action'] != 'reply':
        raise PermissionError('本次回执不属于当前版本')
    # 已处理的同一事件可回读其写入结果，不能据此再更新一次或读取后续轮次。
    if allow_applied and current['origin'] == event['id'] and db.execute(
            'SELECT 1 FROM thread_versions WHERE letter=? AND seq=? AND reply=?',
            (info['id'], current['seq']-1, response['id'])).fetchone():
        return response
    if info['state'] != 'submitted' or response['id'] != current['reply']:
        raise PermissionError('本次回执不属于当前版本')
    return response


def _metadata(row):
    return dict(version=row['version'], sequence=row['seq'], resourceVersion=row['resource'],
                latestEventId=row['origin'], confirmLabel=row['label'], needsInfo=row['state'] == 'working',
                result=row['result'])


def add_detail(db, item):
    """最新正文在原信首屏，既往版本与当次反馈一起保留。"""
    current = _current(db, item['id'])
    item.update(_metadata(current))
    item['posts'] = [dict(id=v['version'], created=v['created'], title=v['title'], body=v['body'],
                          sequence=v['seq'], state=v['state'], response=v['reply'] or '')
                     for v in db.execute('SELECT * FROM thread_versions WHERE letter=? AND seq<? ORDER BY seq',
                                         (item['id'], current['seq']))]


def _history(db, ident, current):
    """提供首版与最近四版。连续追问期间保留最近一次可确认的完整内容和反馈。"""
    seq = current['seq']
    if seq <= 1:
        return []
    previous = None
    if current['state'] == 'working' and current['label']:
        previous = one(db, """SELECT max(seq) FROM thread_versions
                              WHERE letter=? AND state='attention'""", ident)[0]
    rows = db.execute("""SELECT v.seq,v.title,v.body,v.state,v.resource,r.choice,r.text
                         FROM thread_versions v LEFT JOIN responses r ON r.id=v.reply
                         WHERE v.letter=? AND v.seq IN (1,?,?,?,?,?) ORDER BY v.seq""",
                      (ident, *range(seq-4, seq), previous))
    history = []
    for row in rows:
        feedback = row['text'] or ''
        body_limit, reply_limit = (16000, 6000) if row['seq'] == previous else (2400, 1000)
        history.append(dict(sequence=row['seq'], state=row['state'], title=row['title'],
                            resourceVersion=row['resource'], body=row['body'][:body_limit],
                            feedback=feedback[:reply_limit], choice=row['choice'] or '',
                            truncated=len(row['body']) > body_limit or len(feedback) > reply_limit))
    return history


def read(box, subscription, purpose, case_key, *, event=None, origin=None):
    """只读指定订阅的单个事项。回执轮须传入事件以校验本轮归属。"""
    if origin is None and event is not None:
        origin = event.get('id') if isinstance(event, dict) else None
    target = ownership.sender(box.config, origin) if origin else None
    with box.db() as db:
        db.execute('BEGIN')
        info = _find(box, db, subscription, purpose, case_key, target)
        if not info:
            if event is not None:
                raise PermissionError('找不到该回执的原信')
            return None
        current = _current(db, info['id'])
        if event is not None:
            _verified_reply(box, db, event, info, current, allow_applied=True)
        return dict(messageId=info['id'], originEventId=info['origin'], title=info['title'],
                    state=info['state'], body=info['body'], **_metadata(current),
                    history=_history(db, info['id'], current))


def _receipt(ident, version, status):
    return dict(messageId=ident, version=version, status=status)


def write(box, subscription, origin, source, *, purpose, case_key, request_key, title, body, state, expected,
          resource_version='', confirm_label='', event=None, writer=None):
    """首次创建或以已读取的版本追加一次。重试返回原写入凭据，不重复发信。"""
    subscription, origin, source = field(subscription), field(origin, 500), field(source, 500)
    purpose, case_key, request_key = field(purpose, 80), field(case_key, 500), field(request_key, 500)
    title, body = field(title, 120), field(body, 16000)
    expected = field(expected, optional=True)
    resource_version = field(resource_version, 500, optional=True)
    confirm_label = field(confirm_label, 30, optional=True)
    if state not in ('attention', 'working', 'done'):
        raise ValueError('请指定本次更新状态')
    if event is not None and (not confirm_label or not isinstance(event, dict) or event.get('id') != origin):
        raise PermissionError('请核对回执事件与原信')
    signature = digest(['thread', origin, purpose, case_key, title, body, state, resource_version, confirm_label])
    target = ownership.sender(box.config, origin)
    with box.db(True) as db:
        old = db.execute("""SELECT s.signature,s.letter,v.version FROM sends s LEFT JOIN thread_versions v
                            ON v.letter=s.letter AND v.request=s.request
                            WHERE s.subscription=? AND s.request=?""", (subscription, request_key)).fetchone()
        if old:
            ownership.check_request(box, db, old, target)
            if not old['version'] or old['signature'] != signature:
                raise ValueError('同一请求不能更换事项或内容')
            return _receipt(old['letter'], old['version'], 'existing')

        info = _find(box, db, subscription, purpose, case_key, target)
        now, version, result = stamp(), uid(), ''
        choices = encode([confirm_label] if confirm_label and state == 'attention' else [])
        if not info:
            if event is not None or expected or (confirm_label and state == 'done'):
                raise PermissionError('找不到原版本或缺少本人确认')
            ident, seq = uid(), 1
            db.execute('INSERT INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (ident, origin, subscription, source, '[]', 'thread', title, body, purpose,
                        case_key, choices, '', now, now, 1, state))
            ownership.record(db, ident, target)
        else:
            ident = info['id']
            current = _current(db, ident)
            if current['version'] != expected:
                raise ValueError('原信已更新，请重新核对当前版本')
            if confirm_label != current['label']:
                raise PermissionError('不可更改原信的确认要求')
            if confirm_label:
                response = _verified_reply(box, db, event, info, current)
                confirmed = (current['state'] == 'attention' and response['choice'] == confirm_label
                             and not response['text'] and not response['attachment'])
                if confirmed != (state == 'done'):
                    raise PermissionError('只有本人明确确认当前版本，才能按该版本办结')
                if confirmed:
                    # 办结说明与已确认的内容分开。工具不能在办结时换掉本人核对的原文。
                    result, title, body = body, current['title'], current['body']
                    resource_version = current['resource']
            seq = current['seq'] + 1
            related = json.loads(info['related'])
            if origin != info['origin'] and origin not in related:
                related.append(origin)
            db.execute("""UPDATE letters SET title=?,body=?,choices=?,updated=?,unread=1,state=?,related=?
                          WHERE id=?""", (title, body, choices, now, state, encode(related[-20:]), ident))
        db.execute("""INSERT INTO thread_versions
                      (letter,seq,version,origin,request,resource,label,title,body,state,created,result)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (ident, seq, version, origin, request_key, resource_version, confirm_label, title,
                    body, state, now, result))
        # 反馈可以命中另一条订阅。归属原信的版本和实际执行写入的订阅需分别记录。
        if writer and writer != subscription:
            db.execute('INSERT INTO update_receipts VALUES (?,?,?,?,?)', (origin, ident, now, writer, version))
        db.execute('INSERT INTO sends VALUES (?,?,?,?)', (subscription, request_key, signature, ident))
    box.notify(ident, now)
    return _receipt(ident, version, state)
