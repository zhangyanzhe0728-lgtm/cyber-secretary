"""首次匹配时固定负责人和执行助手。和收件共用事务，不按秘书复制事件。"""
from collections import defaultdict
import hashlib
import json

from sessions.roles import DEFAULT, assigned, profile, target_provider, target_role, valid_role

UNASSIGNED = 'awaiting-assignment'
SCHEMA = """
CREATE TABLE IF NOT EXISTS event_roles(
    id TEXT PRIMARY KEY, role TEXT, candidates TEXT, limited INTEGER NOT NULL DEFAULT 0,
    ongoing INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS event_role_decision ON event_roles(role) WHERE role IS NULL;
CREATE TABLE IF NOT EXISTS case_routes(key TEXT PRIMARY KEY, target TEXT NOT NULL, opening TEXT);
"""


def upgrade(db):
    # 兼容已有的分工库。原版没有标记的事项仍保留原目标。
    if 'ongoing' not in {row[1] for row in db.execute('PRAGMA table_info(event_roles)')}:
        db.execute('ALTER TABLE event_roles ADD COLUMN ongoing INTEGER NOT NULL DEFAULT 0')
    if 'opening' not in {row[1] for row in db.execute('PRAGMA table_info(case_routes)')}:
        db.execute('ALTER TABLE case_routes ADD COLUMN opening TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS case_opening ON case_routes(opening) WHERE opening IS NOT NULL')


def signature(ident, revision, raw):
    return hashlib.sha256(json.dumps([ident, revision, raw]).encode()).hexdigest()


def record(db, ident, rid, *, limited=False, candidates=None, ongoing=False):
    db.execute('INSERT INTO event_roles(id,role,candidates,limited,ongoing) VALUES(?,?,?,?,?)',
               (ident, rid, json.dumps(candidates, ensure_ascii=False) if candidates else None,
                int(limited), int(ongoing)))


def bind_cases(db, target, keys, opening=None):
    # 固定目标和开始办理是两件事。尚待接单的首件不能让后续更新绕过暂停。
    for key in keys:
        db.execute('INSERT OR IGNORE INTO case_routes(key,target,opening) VALUES (?,?,?)',
                   (key, target, opening))
        if db.execute('SELECT target FROM case_routes WHERE key=?', (key,)).fetchone()[0] != target:
            raise ValueError('原事项已有负责人，请核对原信')


def _candidates(journal, db, doc, matches, follow, keys):
    by_role = defaultdict(list)
    for sub in matches:
        sid = sub['id']
        pinned, key = follow.get(sid), keys.get(sid)
        ongoing = bool(pinned)
        if key:
            old = db.execute('SELECT target,opening FROM case_routes WHERE key=?', (key,)).fetchone()
            if old:
                if pinned and pinned != old['target']:
                    raise ValueError('原信和事项的会话不一致，请核对')
                pinned = old['target']
                ongoing = ongoing or old['opening'] is None
        rid = target_role(pinned) if pinned else assigned(doc, sid)
        by_role[rid].append((sid, pinned, key, ongoing))

    for rid, entries in by_role.items():
        profile(doc, rid)
        # 同一秘书的普通规则随唯一原助手处理。多个真实原助手分别保留自己的事项，
        # 由本人明确选择其中一组，不能把另一组的原信或权限移到所选队列。
        targets = list(dict.fromkeys(target for _, target, _, _ in entries if target))
        if not targets:
            targets = [journal.role_target(doc, rid) if 'team' in doc else
                       journal.automatic_target(doc) if journal.automatic_target else 'secretary']
        for target in targets:
            if target_role(target) != rid:
                raise ValueError('订阅与原秘书的归属不一致')
            chosen = [entry for entry in entries if entry[1] in (None, target)]
            yield dict(roleId=rid, target=target, subscriptions=[sid for sid, *_ in chosen],
                       pinned=[sid for sid, pin, _, _ in chosen if pin],
                       keys=[key for _, _, key, _ in chosen if key],
                       ongoing=any(started for _, _, _, started in chosen))


def choose(journal, db, doc, event, matches, held):
    """关联只能来自工作台的原始回执和已注册的资源解析器。业务文本不能指定目标。"""
    ident = event['id']
    binding = matches and journal.needs_binding and journal.needs_binding(event, matches)
    if 'team' not in doc and not binding:
        return journal.automatic_target(doc) if journal.automatic_target else 'secretary', False
    if not matches:
        return 'secretary', False
    follow = journal.continuation(event, doc, matches) if binding and journal.continuation else {}
    keys = journal.case_keys(event, doc, matches) if binding and journal.case_keys else {}
    items = list(_candidates(journal, db, doc, matches, follow, keys))
    if len(items) > 1:
        record(db, ident, None, limited=held, candidates=items)
        return UNASSIGNED, False
    item = items[0]
    target, rid = item['target'], item['roleId']
    paused = not item['ongoing'] and profile(doc, rid)['paused']
    record(db, ident, rid, limited=held, ongoing=item['ongoing'])
    bind_cases(db, target, item['keys'], ident if paused or held else None)
    return target, paused


def owner(db, ident):
    row = db.execute("""SELECT i.target, r.role FROM inbox i LEFT JOIN event_roles r USING(id)
                        WHERE i.id=?""", (ident,)).fetchone()
    if not row or row['target'] == UNASSIGNED:
        raise ValueError('找不到已分配的原事件')
    if row['role'] is not None:
        if not valid_role(row['role']):
            raise ValueError('事件归属已失效')
        return row['role']
    target = row['target'] or 'secretary'
    return target_role(target) if target.startswith('chat/') else DEFAULT


def _permissions(doc):
    from .registry import tools
    sources = {s['id']: (s['kind'], s['config']) for s in doc.get('sources', ())}
    accounts = {a['id']: a['profile'] for a in doc.get('dingtalk', {}).get('accounts', ())}
    settings = doc.get('secretary', {})
    available = set(settings.get('availableTools', ()))
    events = settings.get('mcpServers', {}).get('events', {})
    abilities = {tool['name']: (events['enabled'], tool) for tool in events.get('tools', ())}
    ext = doc.get('extensions', {})
    for key in ext.get('local', ()):
        if key in tools:
            abilities[tools[key][0]['publicName']] = key
    for provider in ext.get('mcp', ()):
        for tool in provider['tools']:
            name = 'ext_' + provider['name'] + '_' + tool['name']
            abilities[name] = (provider['enabled'], provider['urlEnv'], provider['tokenEnv'], tool)
    templates = {t['id']: t for t in doc.get('agentTools', ())}
    by_name = {t['name']: t['id'] for t in templates.values()}
    return sources, accounts, settings, available, abilities, templates, by_name


def authority(doc, sub, *, permissions=None):
    """比较入站范围、规则和本订阅实际引用的授权。改名或换执行助手不能改派旧事件。"""
    sources, accounts, settings, available, abilities, templates, by_name = permissions or _permissions(doc)
    sid = sub['id']
    refs = [sub['match'], sub.get('caseBinding', {}), sub.get('groupTarget', {}), sub.get('selfTarget', {})]
    scope = {r['sourceId']: sources.get(r['sourceId']) for r in refs if 'sourceId' in r}
    account_ids = {value[1].get('accountId') for value in scope.values() if value}
    account_ids.update(r['accountId'] for r in refs if 'accountId' in r)
    names = set(sub.get('tools', ())) | {'get_event_definition'}
    if sub.get('grants') or sub.get('delivery') == 'origin':
        names.add('reply_dingtalk_message')
    direct = {by_name.get(n, n) for n in names}
    required, pending = {}, list(direct)
    while pending:
        key = pending.pop()
        if key not in required:
            required[key] = templates.get(key, abilities.get(key))
            if key in templates:
                pending.extend(templates[key]['availableTools'])
    return (sub, assigned(doc, sid), scope, {a: accounts.get(a) for a in account_ids if a},
            settings.get('enabled'), direct & available, required)


def _scopes(doc):
    permissions = _permissions(doc)
    for sub in doc['subscriptions']:
        yield sub['id'], authority(doc, sub, permissions=permissions)


class _History:
    """版本表只追加。仅缓存上版授权与连续有效的起点，轮询不保留或重复解码全部历史。"""
    def __init__(self, first):
        self.first = first
        self.last = first - 1
        self.scopes, self.since, self.labels = {}, {}, {}

    def update(self, db, latest, needed):
        if self.last < latest:
            for row in db.execute("""SELECT revision,document FROM versions
                                     WHERE revision>? AND revision<=? ORDER BY revision""", (self.last, latest)):
                rev, raw = row
                snapshot = json.loads(raw)
                scopes = dict(_scopes(snapshot))
                # 中间版本缺失也视作授权不连续。
                self.since = {sid: self.since[sid] if self.last + 1 == rev and self.scopes.get(sid) == scope
                              else rev for sid, scope in scopes.items()}
                self.scopes, self.last = scopes, rev
                if rev in needed:
                    self._names(snapshot, needed[rev])
        if self.last != latest:
            raise ValueError('配置版本尚未写入，请刷新后核对分工')
        # 恢复投递时可能第一次看到来自旧快照的新冲突，只补查该版的来源名称。
        for rev, ids in needed.items():
            if any((rev, sid) not in self.labels for sid in ids):
                row = db.execute('SELECT document FROM versions WHERE revision=?', (rev,)).fetchone()
                if not row:
                    raise ValueError('配置版本已不存在')
                self._names(json.loads(row[0]), ids)

    def _names(self, doc, ids):
        names = {s['id']: s.get('name') for s in doc.get('sources', ())}
        for sid in ids:
            self.labels[doc['revision'], sid] = names.get(sid) or sid

    def expired(self, db, item, revision):
        for sid in item['subscriptions']:
            if (sid not in self.since or self.since[sid] > revision
                    or sid not in item['pinned'] and self.scopes[sid][1] != item['roleId']):
                return True
        for key in item['keys']:
            previous = db.execute('SELECT target FROM case_routes WHERE key=?', (key,)).fetchone()
            if previous and previous[0] != item['target']:
                return True
        return False


def _history(journal, db, doc, rows):
    needed = defaultdict(set)
    for row in rows:
        needed[row['revision']].add(row['source'])
    history = journal.assignment_history
    if not history or history.first > min(needed) or history.last > doc['revision']:
        history = _History(min(needed))
    history.update(db, doc['revision'], needed)
    journal.assignment_history = history
    return history


def _available(journal, target):
    return target in journal.secretary_targets and (target == 'secretary' or target in journal.destinations)


def pending(journal, doc):
    results = []
    with journal.lock, journal.db() as db:
        rows = db.execute("""SELECT i.id,i.revision,i.source,i.type,i.received,r.candidates
                             FROM event_roles r JOIN inbox i USING(id)
                             WHERE r.role IS NULL AND i.state='held' ORDER BY i.rowid""").fetchall()
        if not rows:
            journal.assignment_history = None
            return results
        history = _history(journal, db, doc, rows)
        for row in rows:
            items = json.loads(row['candidates'])
            options = [dict(roleId=item['roleId'], provider=target_provider(item['target']),
                            subscriptions=item['subscriptions'],
                            expired=(history.expired(db, item, row['revision'])
                                     or not _available(journal, item['target'])))
                       for item in items]
            source = history.labels[row['revision'], row['source']]
            results.append(dict(id=row['id'], label=source + ' · ' + row['type'],
                                received=row['received'],
                                version=signature(row['id'], row['revision'], row['candidates']),
                                candidates=options))
    return results


def decide(journal, doc, ident, version, rid, provider=None):
    """调用方持有路由锁和配置锁。先提交决定再入队，异常恢复沿用原决定。"""
    from configuration import ConfigurationConflict
    with journal.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT i.id,i.source,i.revision,r.candidates,r.limited FROM event_roles r JOIN inbox i USING(id)
                            WHERE i.id=? AND i.state='held' AND r.role IS NULL""", (ident,)).fetchone()
        if not row or version != signature(ident, row['revision'], row['candidates']):
            raise ConfigurationConflict('这条事件已处理或发生变化，请刷新')
        if rid == '':
            db.execute("UPDATE inbox SET state='dismissed',payload=NULL,matches='[]' WHERE id=?", (ident,))
            db.execute('DELETE FROM event_roles WHERE id=?', (ident,))
            return 'dismissed'
        role = profile(doc, rid)
        selected = [i for i in json.loads(row['candidates']) if i['roleId'] == rid
                    and (provider is None or target_provider(i['target']) == provider)]
        if len(selected) != 1 or _history(journal, db, doc, [row]).expired(db, selected[0], row['revision']):
            raise ConfigurationConflict('候选订阅已变化或原会话不唯一，请核对后再处理')
        item = selected[0]
        target = item['target']
        if not _available(journal, target):
            raise ConfigurationConflict('原助手不可用，不能替换')
        ongoing = item.get('ongoing', bool(item['pinned']))
        state = 'held' if row['limited'] else 'paused' if role['paused'] and not ongoing else 'pending'
        bind_cases(db, target, item['keys'], ident if state != 'pending' else None)
        db.execute('UPDATE inbox SET target=?,matches=?,state=? WHERE id=?',
                   (target, json.dumps(item['subscriptions']), state, ident))
        db.execute('UPDATE event_roles SET role=?,candidates=NULL,ongoing=? WHERE id=?', (rid, int(ongoing), ident))
        return state
