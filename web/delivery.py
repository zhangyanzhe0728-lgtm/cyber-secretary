"""按接收时的订阅快照、原处理队列和实际回执核对进度。查询不重放事件。"""
from contextlib import closing
import json
import sqlite3

from configuration import ConfigurationConflict
from events.assignment import UNASSIGNED, owner
from events.impl.chat import OWNER_MESSAGE
from inbox.storage import digest
from sessions.dispatch import approval_current, mask
from sessions.roles import assigned
from .attention import _job_link, _question


PAGE = 20
WINDOWS = (1, 24, 168, 720, 2160)


def _key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError('请选择有效的事件或订阅')
    return value


def _recent(db, match, hours, before):
    """按实际接收时间查这一来源和类型，包含未匹配的事件。相同时刻用稳定 ID 分页。"""
    if type(hours) is not int or hours not in WINDOWS:
        raise ValueError('请选择有效的核对时段')
    args = [match['sourceId'], match['type'], hours]
    cursor = ''
    upper = "julianday('now')"
    if before is not None:
        previous = db.execute("""SELECT julianday(received) FROM inbox
            WHERE id=? AND source=? AND type=?""", (_key(before), *args[:2])).fetchone()
        if not previous or previous[0] is None:
            raise ValueError('收件记录已变化，请从最近一次重新查看')
        upper = "min(julianday('now'),?)"
        cursor = 'AND (julianday(received),id) < (?,?)'
        args.extend([previous[0], previous[0], before])
    rows = db.execute(f"""SELECT id,received FROM inbox
        WHERE source=? AND type=? AND state!='expired'
          AND julianday(received) BETWEEN julianday('now') - ?/24.0 AND {upper}
          {cursor} ORDER BY julianday(received) DESC,id DESC LIMIT ?""", (*args, PAGE + 1)).fetchall()
    return [dict(row) for row in rows[:PAGE]], len(rows) > PAGE


def _conditions(db, event, subscription):
    """只把当时的条件和检查结果配对，不能拿现在的配置再跑一遍。"""
    item = next((t for t in json.loads(event['trace']) if t['id'] == subscription), None)
    if not item:
        return None
    rows = db.execute("""SELECT json_extract(s.value,'$.match') FROM versions v,
        json_each(v.document,'$.subscriptions') s WHERE v.revision=? AND json_extract(s.value,'$.id')=?""",
        (event['revision'], subscription)).fetchone()
    match = json.loads(rows[0]) if rows and rows[0] else {}
    groups = match.get('$groups', [])
    for i, group in enumerate(item['groups']):
        # 普通条件是字典，磁盘排序可能与最初顺序不同。分组条件允许同一字段多次出现。
        expected = groups[i-1]['rows'] if 0 < i <= len(groups) else []
        for j, check in enumerate(group['checks']):
            path = check['path']
            if not i and path in match:
                check['expected'] = match[path]
            elif j < len(expected) and expected[j]['path'] == path:
                check['expected'] = expected[j]['value']
    return item


def _read_route(db, ident, sub):
    row = db.execute("""SELECT id,source,type,received,state,revision,target,trace,matches
                        FROM inbox WHERE id=?""", (ident,)).fetchone()
    if not row:
        return None
    if sub and (row['source'], row['type']) != (sub['match']['sourceId'], sub['match']['type']):
        raise ValueError('事件不属于当前来源和类型')
    event = {key: row[key] for key in ('id', 'source', 'type', 'received', 'state', 'revision')}
    matches = event['matches'] = json.loads(row['matches'])
    if row['target'] == UNASSIGNED:
        event['roleConflict'] = row['state'] == 'held'
    else:
        event['roleId'] = owner(db, ident)
    if sub:
        event['subscription'] = _conditions(db, row, sub['id'])
    if row['state'] in ('historical', 'expired') or not row['revision']:
        if db.execute("""SELECT 1 FROM receipts WHERE id=? AND
                       json_extract(detail,'$.status')='unknown' LIMIT 1""", (ident,)).fetchone():
            return dict(event=event, result='unknown')
        return dict(event=event, result='historical')
    if matches and 'roleId' in event and row['type'] != OWNER_MESSAGE:
        # 回执可固定到原会话。和 journal.matched 一样，仅关联收件时属于该秘书的订阅。
        snapshot = db.execute("SELECT json_extract(document,'$.team.assignments') FROM versions WHERE revision=?",
                              (row['revision'],)).fetchone()
        if not snapshot:
            raise ValueError('收件时的配置版本已不存在，无法核对实际采用的订阅')
        doc = {'team': {'assignments': json.loads(snapshot[0] or '{}')}}
        event['matches'] = [sid for sid in matches if assigned(doc, sid) == event['roleId']]
    if sub:
        item = event['subscription']
        if not item:
            return dict(event=event, result='absent')
        if not item['enabled']:
            return dict(event=event, result='disabled')
        if not item['hit']:
            return dict(event=event, result='miss')
        # 原始匹配保留全部命中项，分配后只有最终选中的订阅能关联处理结果。
        if matches and sub['id'] not in event['matches']:
            return dict(event=event, result='notSelected')
    if row['state'] in ('unmatched', 'dismissed', 'held', 'linked'):
        return dict(event=event, result=row['state'])
    # 不展开业务指令、工具参数、错误原文、外发目标或密钥。
    lookup = db.execute('SELECT min(at) FROM lookups WHERE id=?', (ident,)).fetchone()[0]
    last = db.execute("""SELECT at,state FROM attempts WHERE id=? ORDER BY rowid DESC LIMIT 1""",
                      (ident,)).fetchone()
    receipts = [dict(r) for r in db.execute("""SELECT json_extract(detail,'$.status') AS status,
        CASE WHEN typeof(part)='integer' THEN part END AS part, json_extract(detail,'$.totalParts') AS total,
        coalesce(json_extract(detail,'$.sentAt'), json_extract(detail,'$.attemptedAt')) AS at,
        json_extract(detail,'$.reviewedAt') IS NOT NULL AS checked FROM receipts WHERE id=? ORDER BY rowid""",
        (ident,))]
    # 子任务回报是另一条事件，只提供原记录入口，绝不继承其回执。
    reports = [r[0] for r in db.execute("""SELECT i.id FROM inbox i
        JOIN reports r ON r.id=i.id WHERE i.origin=? AND i.state!='expired'
        ORDER BY i.rowid DESC LIMIT 6""", (ident,))]
    return dict(event=event, target=row['target'] or 'secretary', lookup=lookup,
                attempt=dict(last) if last else None, receipts=receipts, reports=reports)


def _preview(data):
    def name(key):
        obj = data.get(key)
        return obj.get('name') if isinstance(obj, dict) else None

    text = data.get('text') or data.get('title')
    if not text and isinstance(data.get('content'), list):
        text = next((c.get('text') for c in data['content'] if isinstance(c, dict)
                     and c.get('type') == 'text' and c.get('text')), None)
    fields = dict(sender=name('sender') or name('operator'), conversation=name('conversation'), text=text)
    return {k: mask(v)[:120] for k, v in fields.items() if isinstance(v, str) and v.strip()}


def _task_job(agents, task_id, job_id):
    """受托会话的轮次标识只在所属事项内唯一。只读已登记的任务库，不创建或接管会话。"""
    if not agents or not task_id or not job_id:
        return None
    with agents.db() as db:
        task = db.execute("""SELECT id,caller_id,caller_job_id,cycle,json_extract(settings,'$._provider') AS provider
                             FROM tasks WHERE id=?""", (task_id,)).fetchone()
    if not task:
        return None
    path = (agents.directory / task['id'] / 'secretary.sqlite3').resolve()
    if not path.is_relative_to(agents.directory.resolve()) or not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        job = db.execute("SELECT id,event,status,created_at,turn_id FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job:
        body = json.loads(job['event'])
        if body.get('id') == job_id:
            return task, job, body


def task_origin(agents, parent, job_id):
    """下级消息沿直接上级的实际派发轮逐层回查，遇到已投递的回报就以该回报为来源。"""
    seen = set()
    while parent != 'secretary':
        if parent in seen:
            return None
        seen.add(parent)
        item = _task_job(agents, parent, job_id)
        if not item:
            return None
        task, _, body = item
        if body['type'] == 'agent.report':
            return job_id
        if body['type'] != 'agent.message':
            return None
        initial = task['caller_job_id'] if job_id == agents.initial_job_id else None
        parent, job_id = task['caller_id'], body['data'].get('callerJobId', initial)
    return job_id


def _waiting_request(config, session, row, pending):
    """主会话和受托事项均在释放会话锁后按当前权限核对本轮请求。"""
    for key, request in pending:
        params = request.get('params') or {}
        if params.get('turnId') and params['turnId'] != row['turn_id']:
            continue
        if params.get('threadId') and params['threadId'] != session.thread_id:
            continue
        reason = _question(request.get('method')) if approval_current(config, session, request) else 'revoked'
        return reason, digest(str(key))


def _task_report(agents, target, event):
    item = _task_job(agents, target, event['id'])
    if not item:
        return None
    task, row, body = item
    if body['type'] != event['type'] or body['sourceId'] != event['source'] or event['type'] != 'agent.report':
        return None
    # 主队列的历史事项没有单独保存助手，与事项待办共用同一归属规则。
    chats = getattr(agents.secretary, 'conversations', None)
    provider = task['provider'] or (chats.primary_key if chats else getattr(agents.secretary, 'provider', None))
    job = dict(status=row['status'], at=row['created_at'], provider=provider, task=target)
    if row['status'] == 'running':
        with agents.lock:
            session = agents.sessions.get(target)
        if not session or session.task_cycle != task['cycle']:
            job['status'] = 'uncertain'
        else:
            with session.lock:
                pending = list(session.requests.items())
            if waiting := _waiting_request(agents.config, session, row, pending):
                reason, token = waiting
                job.update(request=reason,
                           link=dict(kind='request', provider=job['provider'], task=target,
                                     cycle=task['cycle'], token=token))
    return job


def _processing(config, secretary, target, event, agents):
    chats = getattr(secretary, 'conversations', None)
    if chats and (target == 'secretary' or target.startswith('chat/')):
        try:
            session = chats.for_target(target, any_role=True)
        except ValueError:
            return None
    elif target == 'secretary':
        session = secretary
    else:
        return _task_report(agents, target, event)
    if not session or getattr(session, 'target', 'secretary') != target:
        return None
    with session.lock, session.db() as db:
        db.execute('BEGIN')
        row = db.execute("""SELECT rowid AS sequence,id,status,turn_id,queue_version,created_at,event,timeline
                            FROM jobs WHERE id=?""", (event['id'],)).fetchone()
        if not row:
            return None
        body = json.loads(row['event'])
        if (body.get('id'), body.get('sourceId'), body.get('type')) != (event['id'], event['source'], event['type']):
            return None
        start = db.execute("SELECT value FROM meta WHERE key='historyStart'").fetchone()
        archived = bool(start and row['sequence'] < int(start[0] or 0))
        job = dict(status=row['status'], at=row['created_at'], provider=getattr(session, 'provider', None))
        if archived:
            return dict(job, archived=True)
        steps = json.loads(row['timeline'])
        job['lastTool'] = next((s.get('status') for s in reversed(steps)
                                if s.get('type') == 'mcpToolCall'), None)
        job.update(preview=_preview(body['data']), link=_job_link(job['provider'], row))
        if row['status'] != 'running':
            return job
        pending = list(getattr(session, 'requests', {}).items())
    if waiting := _waiting_request(config, session, row, pending):
        reason, token = waiting
        job['request'] = reason
        job['link'].update(kind='request', token=token)
    return job


def _result(info):
    statuses = {r['status'] for r in info['receipts']}
    job = info['job'] or {}
    state = job.get('status')
    route = info['event']['state']
    if statuses - {'sent', 'success', 'delivered', 'failed', 'rejected'}:
        return 'unknown'
    if state == 'uncertain':
        return 'uncertain'
    if statuses & {'failed', 'rejected'}:
        return 'deliveryFailed'
    totals = {r['total'] for r in info['receipts'] if r['total'] is not None}
    if totals:
        parts = {r['part'] for r in info['receipts'] if r['part'] and isinstance(r['part'], int)}
        if len(totals) != 1 or len(parts) != max(totals) or min(parts, default=0) != 1 or max(parts) != len(parts):
            return 'partial'
    if job.get('request'):
        return job['request']
    if state in ('failed', 'stopped', 'skipped'):
        return state
    if info['letters']:
        return 'inbox'
    if statuses:
        return 'shared' if info['event'].get('subscription') and len(info['event']['matches']) > 1 else 'sent'
    if state == 'pending':
        return 'queued'
    if state == 'running':
        return 'running'
    if state == 'completed' and job.get('lastTool') == 'declined':
        return 'declined'
    if state == 'completed' and (job.get('lastTool')=='failed' or (info['attempt'] or {}).get('state') == 'failed'):
        return 'toolFailed'
    if state == 'completed':
        return 'finished'
    if route in ('pending', 'failed'):
        return 'routing' if route == 'pending' else 'routeFailed'
    return 'unverified'


def delivery_check(config, secretary, data, agents=None):
    """订阅可查时段或指定事件，原任务只查自身。读请求不重连、不触发配置恢复。"""
    if set(data) - {'op', 'id', 'subscriptionId', 'revision', 'hours', 'before'}:
        raise ValueError('核对参数无效')
    sub = None
    if 'subscriptionId' in data:
        doc = config.published_snapshot()
        sid = _key(data['subscriptionId'])
        if type(data.get('revision')) is not int or data['revision'] != doc['revision']:
            raise ConfigurationConflict('订阅已更新，请重新加载后核对')
        sub = next((s for s in doc['subscriptions'] if s['id'] == sid), None)
        if not sub:
            raise ValueError('找不到该订阅')
    page = {}
    with config.journal.db() as db:
        db.execute('BEGIN')
        if 'id' in data:
            ident = _key(data['id'])
        elif sub:
            items, more = _recent(db, sub['match'], data.get('hours', 24), data.get('before'))
            page = dict(items=items, more=more)
            if not items:
                return dict(page, result='empty')
            ident = items[0]['id']
        else:
            raise ValueError('请选择订阅或原事件')
        info = _read_route(db, ident, sub)
    if not info:
        return dict(page, result='missing')
    if 'result' not in info:
        target = info.pop('target')
        info['job'] = _processing(config, secretary, target, info['event'], agents)
        if info['job'] and info['job'].get('link') and 'roleId' in info['event']:
            info['job']['link']['roleId'] = info['event']['roleId']
        letters = config.mailbox.deliveries(ident, info['event']['matches'])
        if sub and len(info['event']['matches']) > 1:
            # 多条规则共用一次处理，不能用别的订阅的发信来证明当前订阅成功。
            letters = [m for m in letters if m['subscription'] == sub['id']]
        # 按写入时间倒序，同一信件的多次追加只展示最新凭据，独立文稿版本各保留一条。
        latest = {}
        for letter in letters:
            latest.setdefault((letter['id'], letter['seq']), letter)
        info['letters'] = list(latest.values())
        info['result'] = _result(info)
    return dict(page, **info)
