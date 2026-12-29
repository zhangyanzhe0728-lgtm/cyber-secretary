"""仅供本机工作台的只读待办。原信、原会话、原任务和路由日志仍是唯一的操作入口。"""
from hashlib import sha256
import json

from inbox import listing
from inbox.storage import digest
from sessions.dispatch import approval_current
from sessions.roles import DEFAULT
from events.assignment import UNASSIGNED


def _route(db, replies):
    """异常不受活动页最近 500 条限制。按事件标识关联，多个分条回执只提示一次。"""
    db.execute('BEGIN')
    rows = db.execute("""SELECT i.id,received,state,target,coalesce(r.role,'default') AS role
        FROM inbox i LEFT JOIN event_roles r USING(id) WHERE state IN ('held','failed')
        OR id IN (SELECT value FROM json_each(?))
        OR id IN (SELECT id FROM receipts
                  WHERE json_extract(detail,'$.status') IN ('unknown','failed','rejected'))""",
        (json.dumps(list(replies)),))
    routes = {row['id']: dict(row) for row in rows}
    for ident, status, checked in db.execute("""SELECT id,json_extract(detail,'$.status'),
            json_extract(detail,'$.reviewedAt') FROM receipts
            WHERE json_extract(detail,'$.status') IN ('unknown','failed','rejected')"""):
        route = routes.get(ident)
        if checked:
            if route and status=='unknown':
                route['checkedUnknown'] = True
            continue
        if route and route.get('receipt') != 'unknown':
            route['receipt'] = status
    return routes


def _jobs(session, related):
    """读取当前档案内的异常和活动轮，以及少量仍在等待原信更新的回执。"""
    with session.db() as db:
        db.execute('BEGIN')
        boundary = db.execute("SELECT value FROM meta WHERE key='historyStart'").fetchone()
        start = int(boundary[0] or 0) if boundary else 0
        return [dict(row) for row in db.execute("""SELECT rowid AS sequence,id,created_at,status,
            queue_version,turn_id,rowid<? AS archived FROM jobs
            WHERE (rowid>=? AND status IN ('running','failed','uncertain'))
               OR id IN (SELECT value FROM json_each(?))""", (start, start, json.dumps(related)))]


def _attempt(turn, version):
    # 与工作台 JSON.stringify 的紧凑数组一致。提交仍由原会话核对真实轮次和版本。
    return sha256(json.dumps([turn, version], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _job_link(provider, job):
    return dict(kind='job', provider=provider, event=job['id'], sequence=job['sequence'],
                status=job['status'], attempt=_attempt(job['turn_id'], job['queue_version']))


def _item(reason, link, updated=None, section='mine'):
    return dict(kind='attention', id='work-' + digest(link), reason=reason, section=section,
                target=link, updated=updated, unread=False)


def _question(method):
    return 'answer' if method == 'item/tool/requestUserInput' else 'authorize'


def _session_items(config, session, provider, related, jobs):
    # 不调用连接检测、历史全文或设置恢复。跨助手摘要不包含审批参数、原生请求号和聊天内容。
    review = config.setup.attention(session) if hasattr(session, 'requests') else None
    if review:
        related.append(review['event'])
    with session.lock:
        requests = list(getattr(session, 'requests', {}).items())
        rows = _jobs(session, related)
    active = None
    for row in rows:
        ident = row['id']
        if ident in jobs:
            raise ValueError('一条事件有多个处理来源，暂时无法核对待办')
        jobs[ident] = (provider, row)
        if row['archived']:
            continue
        if row['status'] == 'running':
            active = row
        if review and ident == review['event'] and row['status'] == 'completed':
            link = dict(kind='setup', provider=provider, token=digest(review['id']),
                        event=ident, sequence=row['sequence'])
            yield _item('question' if review['question'] else 'setup', link, row['created_at'])
    for key, request in requests:
        link = dict(kind='request', provider=provider, token=digest(key))
        if approval_current(config, session, request):
            yield _item(_question(request.get('method')), link, active and active['created_at'])
        else:
            yield _item('revoked', link, active and active['created_at'], 'following')


def _tasks(agents):
    # 与原任务的审批表单复用相同的只读状态，绝不为查看待办重开会话。
    for task in agents.attention():
        base = dict(provider=task['provider'], task=task['taskId'], cycle=task['cycle'])
        for request in task['requests']:
            link = dict(base, kind='request', token=digest(request['id']))
            if request.get('revoked'):
                yield _item('revoked', link, task['updated'], 'following')
            else:
                yield _item(_question(request['method']), link, task['updated'])
        blocked = task['status'] == 'pending' and task.get('blockedReason') == 'delegation'
        if blocked or task['status'] in ('failed', 'uncertain'):
            link = dict(base, kind='task', job=task['jobId'], status=task['status'],
                        attempt=_attempt(task['turnId'], task['queueVersion']))
            yield _item('delegation' if blocked else task['status'], link, task['updated'])


def _event_items(routes, jobs, replies, active_requests, delivered, superseded):
    """同一投递在原信、会话、路由中出现时合并。独立的审批逐个保留。"""
    for ident in sorted(routes.keys() | jobs.keys()):
        route = routes.get(ident, {})
        provider, job = jobs.get(ident, (None, {}))
        status = job.get('status')
        problem = status in ('failed', 'uncertain')
        target = _job_link(provider, job) if problem and not job.get('archived') else dict(kind='trace', event=ident)
        # 已替代的明确失败在原记录保留。未知结果和独立授权仍须逐项核对。
        if ident in superseded and status!='uncertain' and not route.get('receipt'):
            continue
        letter = replies.get(ident)
        if letter:
            delivery = route.get('state', letter['delivery'])
            letter.update(delivery=delivery, processing=status)
            letter['section'], letter['reason'] = listing.classify(letter, delivery, status)
            if delivery == 'queued' and not job:
                letter.update(section='mine', reason='unverified', target=target)
            if route.get('checkedUnknown') and not problem:
                letter.update(section='following', reason='checked', target=dict(kind='trace', event=ident))
            if problem or delivery in ('failed', 'held') or route.get('receipt'):
                letter['target'] = target
            if route.get('receipt')=='unknown' or (route.get('receipt') and not problem):
                letter.update(section='mine', reason='receipt', target=target)
            continue
        if route.get('receipt')=='unknown':
            reason = 'receipt'
        elif problem:
            reason = status
        elif route.get('receipt'):
            reason = 'receipt'
        elif route.get('state') in ('held', 'failed'):
            reason = 'delivery-' + route['state']
        elif status == 'running' and not job['archived'] and provider not in active_requests and ident not in delivered:
            yield _item('running', _job_link(provider, job), job['created_at'], 'following')
            continue
        else:
            continue
        yield _item(reason, target, job.get('created_at') or route.get('received'))


def _role_items(config, secretary, agents, routes, replies):
    chats = getattr(secretary, 'conversations', None)
    sessions = chats.sessions if chats else {getattr(secretary, 'provider', None): secretary}
    jobs, extra = {}, []
    for provider, session in sessions.items():
        related = [key for key, row in routes.items() if (row['target'] or 'secretary') ==
                   getattr(session, 'target', 'secretary')]
        extra.extend(_session_items(config, session, provider, related, jobs))
    active = {item['target']['provider'] for item in extra if item['target']['kind'] == 'request'}
    running = [key for key, (_, j) in jobs.items() if j['status']=='running']
    delivered = listing.origins(config.mailbox, running)
    superseded = config.mailbox.superseded((routes.keys() | jobs.keys()) - replies.keys())
    extra.extend(_event_items(routes, jobs, replies, active, delivered, superseded))
    if agents:
        extra.extend(_tasks(agents))
    return extra


def overview(config, secretary, agents, counts=False, role_id=None):
    """只从已有证据生成工作台视图。任何一方读取失败时让页面明确提示，禁止用空列表替代。"""
    totals, letters = listing.read(config.mailbox, counts, role_id)
    replies = {item['replyEventId']: item for item in letters if item.get('replyEventId')}
    with config.journal.db() as db:
        routes = _route(db, replies)
    chats = getattr(secretary, 'conversations', None)
    roles = {rid: h.primary for rid, h in chats.root.roles.items()} if chats else {DEFAULT: secretary}
    extra = []
    if role_id is not None and role_id not in roles:
        raise ValueError('找不到负责秘书')
    for rid, primary in roles.items():
        if role_id and role_id != rid:
            continue
        manager = agents.for_secretary(primary) if agents and len(roles) > 1 else agents
        own = {key: v for key,v in routes.items() if v['role'] == rid and v['target'] != UNASSIGNED}
        own_replies = {key: v for key,v in replies.items() if v.get('roleId', DEFAULT) == rid}
        items = _role_items(config, primary, manager, own, own_replies)
        if len(roles) > 1:
            for item in items + list(own_replies.values()):
                if item.get('target'):
                    item['target']['roleId'] = rid
                item['roleId'] = rid
        extra.extend(items)
    if not role_id:
        extra.extend(_item('role-conflict', dict(kind='trace', event=ident), row['received'])
                     for ident, row in routes.items() if row['target'] == UNASSIGNED and row['state'] == 'held')
    totals['total'] += len(extra)
    # 未读数、最近写信时间都可能不变，例如请求被替换、路由失败或授权后的等待。
    totals['revision'] = digest(sorted((m['id'], m['reason'], m.get('target'), m.get('version'),
                                        m.get('delivery'), m.get('processing'), m.get('updated'))
                                       for m in letters + extra if m['section'] != 'closed'))
    return listing.finish(totals, letters + extra, counts)
