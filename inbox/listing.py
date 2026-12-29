"""从信件的当前版本推导本人可用的操作。已读状态只描述阅读进度。"""
from sessions.roles import DEFAULT, valid_role
from .storage import stamp, summary


def classify(item, delivery=None, processing=None):
    """单封信只有一个位置。订阅决定业务结果，收件箱只认识表单、回执与交付状态。"""
    kind, state = item['kind'], item['state']
    if kind == 'notice':
        return 'closed', 'acknowledged' if state == 'done' else 'notice'
    if state == 'done':
        return 'closed', 'done'
    if state == 'submitted':
        if processing in ('uncertain', 'failed'):
            return 'mine', processing
        if delivery in ('unmatched', 'held', 'failed', 'expired', 'dismissed'):
            return 'mine', 'delivery-' + delivery
        if processing in ('stopped', 'interrupted', 'skipped', 'completed'):
            return 'mine', 'check-result'
        return 'following', 'submitted'
    if kind == 'thread':
        if item.get('canConfirm'):
            return 'mine', 'confirm'
        if state == 'working' and item.get('confirmLabel'):
            return 'mine', 'supplement'
        return 'following', 'tracking'
    if state == 'pending' and item['expired']:
        return 'closed', 'expired'
    return 'mine', {'attention': 'supplement', 'draft': 'draft'}.get(state, 'reply')


def read(box, counts, role_id=None):
    """列表与角标共享同一份查询。轮询不加载正文、附件、历史版本或表单值。"""
    now = stamp()
    # 旧信没有分配行，按原秘书计算。先筛选再合并待办和分页，不能只过滤当前页。
    if role_id is not None and not valid_role(role_id):
        raise ValueError('请选择有效的秘书')
    scope, params = '', ()
    if role_id == DEFAULT:
        scope, params = ' WHERE l.id NOT IN (SELECT letter FROM letter_targets WHERE role_id!=?)', (role_id,)
    elif role_id is not None:
        scope, params = ' WHERE l.id IN (SELECT letter FROM letter_targets WHERE role_id=?)', (role_id,)
    with box.db() as db:
        db.execute('BEGIN')
        totals = dict(db.execute("""SELECT count(*) AS total, coalesce(sum(unread),0) AS unread,
                                    max(updated) AS changed FROM letters l""" + scope, params).fetchone())
        columns = 'l.id,l.kind,l.state,l.expires,l.updated,l.origin' if counts else 'l.*'
        if counts:
            scope += (' AND ' if scope else ' WHERE ') + "l.state!='done' AND l.kind!='notice'"
        rows = db.execute(f"""SELECT {columns}, coalesce(t.role_id,'default') AS role_id,
                           v.label,v.seq,v.version,v.origin AS current_origin,
                           o.id AS event_id,o.state AS delivery
            FROM letters l
            LEFT JOIN letter_targets t ON t.letter=l.id
            LEFT JOIN thread_versions v ON v.rowid=(
                SELECT rowid FROM thread_versions WHERE letter=l.id AND l.kind='thread' ORDER BY seq DESC LIMIT 1)
            LEFT JOIN responses r ON r.rowid=(
                SELECT rowid FROM responses WHERE letter=l.id AND l.state='submitted' ORDER BY rowid DESC LIMIT 1)
            LEFT JOIN outbox o ON o.rowid=(
                SELECT rowid FROM outbox WHERE response=r.id ORDER BY rowid DESC LIMIT 1)
            {scope}""", params)
        items = []
        for row in rows:
            item = (dict(id=row['id'], roleId=row['role_id'], kind=row['kind'], state=row['state'], updated=row['updated'],
                         originEventId=row['origin']) if counts else summary(row))
            item['expired'] = bool(row['expires'] and row['expires'] <= now)
            if item['kind'] == 'thread':
                if not row['version']:
                    raise ValueError('未找到信件的当前版本，暂时无法核对待办')
                item.update(confirmLabel=row['label'], canConfirm=bool(row['label'] and row['state']=='attention'),
                            sequence=row['seq'], version=row['version'], latestEventId=row['current_origin'])
            if item['state'] == 'submitted':
                if not row['event_id']:
                    raise ValueError('未找到最新回执，暂时无法核对待办')
                item.update(replyEventId=row['event_id'], delivery=row['delivery'])
            item['section'], item['reason'] = classify(item, row['delivery'])
            items.append(item)
    return totals, items


def origins(box, candidates):
    """已交付结果的轮次不再显示第二条处理中。包括角标查询省略的通知与已结束信件。"""
    if not candidates:
        return set()
    with box.db() as db:
        return {ident for ident in candidates if db.execute("""
            SELECT 1 FROM letters WHERE origin=? UNION ALL
            SELECT 1 FROM thread_versions WHERE origin=? LIMIT 1""", (ident, ident)).fetchone()}


def finish(totals, items, counts):
    totals['pending'] = sum(item['section'] == 'mine' for item in items)
    if not counts:
        # 临近截止时间的待办置顶，其余按最近更新排列。
        items.sort(key=lambda item: item.get('updated') or '', reverse=True)
        items.sort(key=lambda item: (('mine', 'following', 'closed').index(item['section']),
                                     (item.get('expiresAt') or 'z') if item['section']=='mine' else 'z'))
        totals['items'] = items
    return totals
