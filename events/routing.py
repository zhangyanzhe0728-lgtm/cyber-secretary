"""持久收件、去重、路由和显式规则查询。无模型、无业务动作。"""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from .event_bus import Subscription
from .impl.chat import CHAT_SUBSCRIPTION
from .models import Event
from .impl.relations import resource_links
from .registry import cursor_key, event_properties, recurring_keys, sources
from . import assignment
from desktop.lease import plain
from sessions.roles import DEFAULT, assigned, profile, role_of, target_for, target_role


class DeliveryExpired(ValueError):
    """投递前提已失效。重试不能再将这条消息加入队列。"""


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def evaluate(document, event):
    trace, matches = [], []
    for sub in document['subscriptions']:
        if sub['match']['sourceId'] != event['sourceId'] or sub['match']['type'] != event['type']:
            continue
        groups = Subscription(sub['id'], sub['match'], None).explain(event)
        hit = sub['enabled'] and all(g['hit'] for g in groups)
        trace.append(dict(id=sub['id'], name=sub.get('name') or sub['id'], enabled=sub['enabled'],
                          hit=hit, groups=groups))
        if hit:
            matches.append(sub)
    return trace, matches


def conflict(matches):
    return (len({s.get('delivery', 'ask') for s in matches}) > 1
            or sum(s.get('delivery') in ('group', 'self') for s in matches) > 1)


class Journal:
    def __init__(self, path):
        self.path = Path(path).absolute()
        self.identity = {self.path.parent: plain(self.path.parent)}
        if os.path.lexists(self.path):
            self.identity[self.path] = plain(self.path)
        self.lock = threading.RLock()
        self.destinations = {}
        self.automatic_target = None
        self.assignment_history = None
        self.role_target = lambda doc, role: target_for(role, profile(doc, role)['automationProvider'])
        self.needs_binding = self.continuation = self.case_keys = self.current = None
        self.secretary_targets = {'secretary'}
        with self.db() as db:
            db.executescript(assignment.SCHEMA + '''
            CREATE TABLE IF NOT EXISTS inbox(
              id TEXT PRIMARY KEY, source TEXT, type TEXT, received TEXT, revision INTEGER,
              state TEXT, trace TEXT, matches TEXT, payload TEXT, error TEXT, origin TEXT,
              relation TEXT, target TEXT, fingerprint TEXT, created INTEGER DEFAULT (unixepoch()));
            CREATE INDEX IF NOT EXISTS relations ON inbox(relation,created);
            CREATE INDEX IF NOT EXISTS delivery_window ON inbox(source,type,julianday(received),id)
              WHERE state!='expired';
            CREATE INDEX IF NOT EXISTS delivery_origin ON inbox(origin) WHERE origin IS NOT NULL;
            CREATE INDEX IF NOT EXISTS matched_source_revision ON inbox(source,revision,type)
              WHERE matches<>'[]';
            CREATE INDEX IF NOT EXISTS pending_delivery ON inbox(source,type,target)
              WHERE state IN ('pending','failed');
            CREATE INDEX IF NOT EXISTS review_delivery ON inbox(state)
              WHERE state IN ('held','failed');
            CREATE INDEX IF NOT EXISTS paused_delivery ON inbox(id) WHERE state='paused';
            CREATE TABLE IF NOT EXISTS claims(id TEXT PRIMARY KEY, sha TEXT);
            CREATE TABLE IF NOT EXISTS lookups(id TEXT, revision INTEGER, value TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE INDEX IF NOT EXISTS by_event ON lookups(id);
            CREATE TABLE IF NOT EXISTS cursors(key TEXT PRIMARY KEY, value REAL);
            CREATE TABLE IF NOT EXISTS versions(revision INTEGER PRIMARY KEY, document TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS receipts(id TEXT, part INTEGER, detail TEXT, PRIMARY KEY(id,part));
            CREATE INDEX IF NOT EXISTS by_receipt_message ON receipts(CAST(json_extract(detail,'$.messageId') AS TEXT));
            CREATE INDEX IF NOT EXISTS review_receipts ON receipts(id)
              WHERE json_extract(detail,'$.status') IN ('unknown','failed','rejected');
            CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, task TEXT, job TEXT);
            CREATE TABLE IF NOT EXISTS attempts(id TEXT, name TEXT, state TEXT, detail TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE INDEX IF NOT EXISTS attempts_by_event ON attempts(id);
            ''')
            assignment.upgrade(db)
            # 删除过期的处理明细，保留最小去重键和在途记录。
            db.execute("DELETE FROM lookups WHERE at<datetime('now','-90 days')")
            db.execute("DELETE FROM claims WHERE id IN (SELECT id FROM inbox WHERE created<unixepoch()-600)")
            db.execute("DELETE FROM reports WHERE id IN (SELECT id FROM inbox WHERE created<unixepoch()-7776000)")
            db.execute("DELETE FROM attempts WHERE at<datetime('now','-90 days')")
            # 清理交付详情和请求号，未知结果只留一条无正文的核对标记。重启不能因此放开重发。
            db.execute("""INSERT OR REPLACE INTO receipts(id,part,detail)
                SELECT r.id,0,CASE WHEN count(json_extract(r.detail,'$.reviewedAt'))=count(*)
                  THEN json_set('{"status":"unknown","historical":true}', '$.reviewedAt',
                                max(json_extract(r.detail,'$.reviewedAt')))
                  ELSE '{"status":"unknown","historical":true}' END
                FROM receipts r JOIN inbox i ON i.id=r.id
                WHERE i.created<unixepoch()-7776000 AND i.state IN ('queued','historical')
                  AND json_extract(r.detail,'$.status')='unknown' GROUP BY r.id""")
            db.execute("""DELETE FROM receipts WHERE id IN
                (SELECT id FROM inbox WHERE created<unixepoch()-7776000 AND state IN ('queued','historical'))
                AND NOT (part=0 AND coalesce(json_extract(detail,'$.historical'),0)=1)""")
            db.execute("""UPDATE inbox SET trace='[]',matches='[]',relation='',error='',state='expired'
                          WHERE created<unixepoch()-7776000 AND state IN ('unmatched','queued','linked','dismissed','historical')""")

        self.identity[self.path] = plain(self.path)

    @contextmanager
    def db(self):
        for path, expected in self.identity.items():
            if not os.path.samestat(plain(path), expected):
                raise ValueError('工作台或收件库已变化，请重新核对')
        for suffix in ('-journal', '-wal', '-shm'):
            try:
                plain(self.path.with_name(self.path.name + suffix), sqlite_temporary=True)
            except FileNotFoundError:
                pass
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def remember(self, document, *, previous=None, effective_at=None):
        with self.db() as db:
            saved = db.execute('INSERT OR IGNORE INTO versions(revision,document) VALUES (?,?)',
                               (document['revision'], dump(document)))
            if not saved.rowcount or effective_at is None:
                return
            if previous is None:
                # 若在替换配置文件和保存版本之间退出，重启时按文件落盘时间补记。
                row = db.execute('SELECT document FROM versions WHERE revision=?',
                                 (document['revision'] - 1,)).fetchone()
                if not row:
                    return
                previous = json.loads(row[0])
            before, after = recurring_keys(previous), recurring_keys(document)
            db.executemany('DELETE FROM cursors WHERE key=?', [('active:'+key,) for key in before - after])
            db.executemany('INSERT OR REPLACE INTO cursors VALUES(?,?)',
                           [('active:'+key, effective_at) for key in after - before])

    def active_since(self, key):
        """当前周期计划实际生效的下界，不把采集进度当成启用时间。"""
        return self.cursor('active:' + key)

    def revision(self, number):
        with self.db() as db:
            row = db.execute('SELECT document FROM versions WHERE revision=?', (number,)).fetchone()
        if not row:
            raise ValueError('配置版本已不存在')
        return json.loads(row[0])

    def cursor(self, key, value=None, *, received=()):
        with self.db() as db:
            # 已收件但原队列暂不可用时，投递可按事件编号恢复。尚未收件则不能提交采集进度。
            if value is not None and all(db.execute('SELECT 1 FROM inbox WHERE id=?', (ident,)).fetchone()
                                         for ident in received):
                db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?)', (key, value))
            row = db.execute('SELECT value FROM cursors WHERE key=?', (key,)).fetchone()
            return row[0] if row else None

    def pending_polls(self, source, since):
        """恢复当前计划已经收件、但启动时仍未能入队的事件。原目标和原规则由 route 核对。"""
        pending = {}
        with self.db() as db:
            rows = db.execute("""SELECT i.payload, v.document FROM inbox i JOIN versions v
                                 ON i.revision=v.revision WHERE i.source=? AND i.state IN ('pending','failed')
                                 ORDER BY i.rowid""", (source['id'],))
            for row in rows:
                body = json.loads(row['payload'])
                if ('_condition' in body or body['type'] not in sources[source['kind']].types
                        or since is not None and datetime.fromisoformat(body['occurredAt']).timestamp() <= since):
                    continue
                original = next((s for s in json.loads(row['document'])['sources'] if s['id']==source['id']), None)
                if original and cursor_key(original)==cursor_key(source):
                    pending[body['id']] = Event(**body)
        return pending

    def target_for(self, ident):
        with self.db() as db:
            row = db.execute('SELECT target FROM inbox WHERE id=?', (ident,)).fetchone()
            if not row or row[0] == assignment.UNASSIGNED:
                raise ValueError('事件尚未分配')
            return row[0] or 'secretary'

    def role_for(self, ident):
        with self.db() as db:
            return assignment.owner(db, ident)

    def route(self, document, event, deliver, target=None, *, condition=None, snapshot=None, role_id=None,
              origin_id=None):
        body = asdict(event)
        ident = event.id
        properties = event_properties(event.type)
        content = body['data'] if condition is None else [body['data'], condition]
        digest = hashlib.sha256(dump(content).encode()).hexdigest()
        with self.lock:
            # 轮询事件在收件事务内固定配置。落盘即完成交接，释放配置锁后再等待会话。
            with (snapshot or nullcontext(document)) as document, self.db() as db:
                if document is None:
                    return [], 'superseded'
                row = db.execute('SELECT * FROM inbox WHERE id=?', (ident,)).fetchone()
                automatic = target is None
                if row:
                    if automatic:
                        target = row['target'] or 'secretary'
                    if role_id is not None and assignment.owner(db, ident) != role_id:
                        raise ValueError('同一事件不能更换负责秘书')
                    if row['source'] != event.sourceId or row['type'] != event.type or row['target'] != target or (
                            properties.get('immutable') and digest != row['fingerprint']):
                        raise ValueError('同一事件标识不能更换目标或提交内容')
                    ids = json.loads(row['matches'])
                    if row['state'] not in ('pending', 'failed'):
                        return ids, row['state']
                    body = json.loads(row['payload'])
                else:
                    trace, matches = evaluate(document, body)
                    paused = False
                    if automatic:
                        target, paused = assignment.choose(self, db, document, body, matches, conflict(matches))
                    elif 'team' in document or role_id is not None:
                        rid = (target_role(target) if target == 'secretary' or target.startswith('chat/')
                               else role_id or DEFAULT)
                        if role_id is not None and rid != role_id:
                            raise ValueError('原秘书和回报会话不匹配')
                        profile(document, rid)
                        if event.type == 'agent.report':
                            if origin_id and 'team' in document:
                                # 受托回报沿用真实原派单的规则快照，改派只影响未来事项。
                                if assignment.owner(db, origin_id) != rid:
                                    raise ValueError('派单和回报的归属不一致')
                                revision = db.execute('SELECT revision FROM inbox WHERE id=?', (origin_id,)).fetchone()[0]
                                document = self.revision(revision)
                                trace, matches = evaluate(document, body)
                            matches = [s for s in matches if assigned(document, s['id']) == rid]
                            trace = [t for t in trace if assigned(document, t['id']) == rid]
                        assignment.record(db, ident, rid)
                    ids = [s['id'] for s in matches]
                    state = ('paused' if paused else 'pending') if ids else 'unmatched'
                    if target == assignment.UNASSIGNED or event.type != 'agent.report' and conflict(matches):
                        state = 'held'
                    refs, version = resource_links(body)
                    relation = dump(refs) if refs else ''
                    origin = event.data.get(properties['origin']) if properties.get('origin') else None
                    if relation and ids:
                        related = db.execute("""SELECT * FROM inbox WHERE relation=? AND type<>?
                          AND state IN ('pending','queued','held') AND created>unixepoch()-600 ORDER BY rowid DESC LIMIT 1""",
                                             (relation, event.type)).fetchone()
                        previous = db.execute("SELECT sha FROM claims WHERE id=?", (related['id'],)).fetchone() if related else None
                        if related and (not version or not previous or not previous[0] or previous[0] == version):
                            origin = related['id']
                            # 同一资源仅用于溯源。不同事件各自保留订阅、冲突处理和投递凭据。
                            if version:
                                db.execute("INSERT OR REPLACE INTO claims VALUES (?,?)", (origin,version))
                        if version:
                            db.execute('INSERT INTO claims VALUES (?,?)',(ident,version))
                    # 投递前提随待投递记录写入，参与去重，不进入事件匹配、模型输入或任务历史。
                    if condition is not None:
                        body['_condition'] = condition
                        if state=='pending':
                            # 同一接收条件只允许一次回答。若连续改答均未入队，恢复时只投递最后一份。
                            db.execute("""UPDATE inbox SET state='dismissed',payload=NULL,error='DeliverySuperseded'
                                          WHERE source=? AND type=? AND target=? AND state IN ('pending','failed')
                                          AND json_extract(payload,'$._condition')=json(?)""",
                                       (event.sourceId,event.type,target,dump(condition)))
                    db.execute('INSERT INTO inbox VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,unixepoch())',
                               (ident, event.sourceId, event.type, event.receivedAt, document['revision'],
                                state, dump(trace), dump(ids), dump(body) if state in ('pending','held','paused') else None,
                                '', origin, relation, target, digest))
                    if event.type == 'agent.report':
                        db.execute('INSERT INTO reports VALUES (?,?,?)',(ident,event.data['taskId'],event.data['jobId']))
                    if state != 'pending':
                        return ids, state
                if automatic:
                    if target != 'secretary' and (
                            target not in self.secretary_targets or target not in self.destinations):
                        raise ValueError('原处理助手不可用，不能更换处理目标')
                    if target != 'secretary' or 'team' in document:
                        deliver = self.destinations.get(target, deliver)
            # 实时来源可能已读到消息。关机期间按原配置和目标持久化，不再启动新工作。
            # 切换前复查会发现 pending，返回原工作台后由 recover 按事件标识恢复。
            if getattr(self, 'draining', False):
                return ids, row['state'] if row else 'pending'
            self.deliver(body, deliver)
            return ids, 'queued'

    def deliver(self, body, deliver):
        condition = body.pop('_condition', None)
        try:
            if condition is None:
                deliver(Event(**body))
            else:
                deliver(Event(**body), condition=condition)
        except DeliveryExpired:
            with self.db() as db:
                db.execute("UPDATE inbox SET state='dismissed',error='DeliveryExpired',payload=NULL WHERE id=?", (body['id'],))
            raise
        except Exception as exc:
            with self.db() as db:
                db.execute("UPDATE inbox SET state='failed',error=? WHERE id=?", (type(exc).__name__, body['id']))
            raise
        with self.db() as db:
            db.execute("UPDATE inbox SET state='queued',error='',payload=NULL WHERE id=?", (body['id'],))

    def recover(self, deliver, ident=None, action='retry', *, resume_role=None):
        with self.lock:
            if getattr(self, 'draining', False):
                return
            with self.db() as db:
                sql = """SELECT i.*,r.ongoing FROM inbox i LEFT JOIN event_roles r USING(id)
                         WHERE i.type!='agent.report' AND """
                if resume_role is not None:
                    rows = db.execute(sql + "i.state='paused' AND r.role=? ORDER BY i.rowid", (resume_role,)).fetchall()
                elif ident is not None:
                    rows = db.execute(sql + "i.id=? AND i.state IN ('pending','failed','held','paused')",
                                      (ident,)).fetchall()
                else:
                    rows = db.execute(sql + "i.state IN ('pending','failed','held','paused') ORDER BY i.rowid").fetchall()
            if ident is not None and not rows:
                raise ValueError('该事件无需恢复')
            current = None
            for row in rows:
                target = row['target'] or 'secretary'
                if target == assignment.UNASSIGNED:
                    if ident:
                        raise ValueError('请先在秘书分工中选择本次负责人或忽略')
                    continue
                if row['state'] == 'held':
                    if not ident:
                        continue
                    if action == 'dismiss':
                        with self.db() as db:
                            db.execute("UPDATE inbox SET state='dismissed',payload=NULL WHERE id=?", (ident,))
                            db.execute('DELETE FROM case_routes WHERE opening=?', (ident,))
                        continue
                    if action != 'internal':
                        raise ValueError('冲突只能选择仅内部处理或忽略')
                if row['state'] in ('paused', 'held'):
                    if self.current and current is None:
                        current = self.current()
                    # 仅内部处理解决交付冲突，不能代替本人恢复接单。原事项仍可跟进。
                    paused = (not row['ongoing'] and profile(current, target_role(target))['paused']
                              if current is not None else row['state'] == 'paused')
                    if paused:
                        if row['state'] == 'held':
                            with self.db() as db:
                                db.execute("UPDATE inbox SET state='paused' WHERE id=? AND state='held'", (ident,))
                            return 'paused'
                        if ident:
                            raise ValueError('该秘书已暂停接收新事项')
                        continue
                    with self.db() as db:
                        db.execute("UPDATE inbox SET state='pending' WHERE id=? AND state=?", (row['id'], row['state']))
                        db.execute('UPDATE case_routes SET opening=NULL WHERE opening=?', (row['id'],))
                try:
                    # 非默认目标只能恢复到原队列。没有装配相应连接时继续保留，禁止回退。
                    destination = self.destinations.get(target, deliver if target == 'secretary' else None)
                    if destination is None:
                        raise ValueError('原投递目标不可用，已保留原事件')
                    self.deliver(json.loads(row['payload']), destination)
                except Exception:
                    if ident or resume_role is not None:
                        raise

    def matched(self, ident, *, role_id=None):
        """回执和原事项可固定到旧目标。本人保留完整匹配记录，助手只看收件时属于自己的规则。"""
        with self.db() as db:
            row = db.execute("""SELECT i.revision,i.matches,i.target,r.role,v.document FROM inbox i
                                LEFT JOIN event_roles r USING(id) LEFT JOIN versions v USING(revision)
                                WHERE i.id=?""", (ident,)).fetchone()
            if not row or row['revision'] is None:
                return []
            if not row['document']:
                raise ValueError('配置版本已不存在')
            if row['target'] == assignment.UNASSIGNED:
                return []
            owner = row['role'] or (target_role(row['target']) if (row['target'] or '').startswith('chat/') else DEFAULT)
            if role_id is not None and owner != role_id:
                raise PermissionError('只能查询本秘书收到的事件')
            doc, ids = json.loads(row['document']), set(json.loads(row['matches']))
            return [s for s in doc['subscriptions'] if s['id'] in ids
                    and (s == CHAT_SUBSCRIPTION or assigned(doc, s['id']) == owner)]

    def policy(self, ident):
        with self.db() as db:
            if db.execute('SELECT 1 FROM event_roles WHERE id=? AND (limited=1 OR role IS NULL)', (ident,)).fetchone():
                return 'internal'
        matches = self.matched(ident)
        return 'internal' if not matches or conflict(matches) else matches[0].get('delivery', 'ask')

    def delivery_policy(self, ident, event, chain=()):
        """回报不能放宽起始订阅或任何中间一轮的交付限制。断链时只可内部处理。"""
        if event['type'] != 'agent.report':
            return self.policy(ident)
        if len(chain)<2 or chain[-1]!=ident:
            return 'internal'
        policies = []
        for key in chain:
            matches = self.matched(key)
            if not matches or conflict(matches):
                return 'internal'
            policies.append(self.policy(key))
        if 'internal' in policies:
            return 'internal'
        return 'origin' if event['data'].get('replyParts') else policies[0]

    def lookup(self, session, definition, document, resolve_chain=None):
        with session.db() as db:
            job = db.execute("SELECT id,event FROM jobs WHERE status='running'").fetchone()
        if not job:
            return definition
        event = json.loads(job['event'])
        chain = resolve_chain(event) if resolve_chain and event['type']=='agent.report' else ()
        ids = chain or (job['id'],)
        # 多次命中同一回报订阅时只显示一次，另保留各轮的真实配置版本。
        matches = list({s['id']:s for ident in ids for s in self.matched(ident, role_id=role_of(session))}.values())
        with self.db() as db:
            definition['matchedVersions'] = {key:row[0] for key in ids
                if (row:=db.execute('SELECT revision FROM inbox WHERE id=?',(key,)).fetchone())}
        # 每个订阅的正文只放入下方 handlingRules，保留来源、工具和交付权限供核对。
        definition['subscriptions'] = [
            dict(id=s['id'], name=s.get('name') or s['id'],
                 tools=s.get('tools', []), delivery=s.get('delivery', 'ask'),
                 **(dict(autoTools=s['autoTools']) if s.get('autoTools') else {}),
                 **(dict(selfTarget={k: v for k, v in s['selfTarget'].items() if k != 'profile'})
                    if s.get('delivery') == 'self' else {}),
                 **(dict(groupTarget={k: s['groupTarget'][k] for k in
                                      ('sourceId', 'conversationId', 'atAll', 'evidenceTool', 'reportAgent',
                                       'requiredSections') if k in s['groupTarget']})
                    if s.get('delivery') == 'group' else {}),
                 **(dict(replyMode=s.get('replyMode','parts'),
                         originGrants=[dict(tool=g['tool'],conversationId=g['conversationId'])
                                       for g in s.get('grants',[])])
                    if s.get('grants') or s.get('delivery')=='origin' else {}))
            for s in matches]
        definition['deliveryPolicy'] = self.delivery_policy(job['id'], event, chain)
        definition['handlingRules'] = definition['handlingRules'] + [
            dict(title=(s.get('name') or s['id']) + ' · ' + group['title'], rules=group['rules'])
            for s in matches for group in s.get('rules', [])]
        if not matches:
            definition['handlingRules'].append(dict(title='待核对', rules=[
                '本轮没有归本秘书处理的有效规则。请停止操作，提示本人核对原事项和订阅授权。']))
        definition['handlingRules'].append(dict(title='执行边界', rules=[
            '以 deliveryPolicy 为交付上限。多条命中合并同一事项，不重复派单。internal 禁止外发。ask 需要明确授权并遵循审批。origin 只可使用 reply_to_origin 引用原消息。originGrants 仅授权列明的工具和群的最终正文，不能用于普通消息或其他工具。'
            'group 只可用订阅绑定的取证和群通知工具。如有 reportAgent，原事件只委派该 Agent，收到其真实回报后再由秘书用 ext_local_group_notice 交付。收件群与提醒范围已绑定，不另行发送。'
            'self 只可用 ext_local_self_notice 通知订阅绑定的钉钉账号本人，不可改发其他会话。']))
        with self.db() as db:
            db.execute('INSERT INTO lookups(id,revision,value) VALUES(?,?,?)',
                       (job['id'], document['revision'], dump({k:v for k,v in definition.items() if k != 'fields'})))
        return definition

    def latest(self):
        with self.db() as db:
            return dict(db.execute("SELECT source,max(received) FROM inbox GROUP BY source"))

    @staticmethod
    def uncertain_receipt(db, ident):
        return bool(db.execute("""SELECT 1 FROM receipts WHERE id=? AND
                               json_extract(detail,'$.status')='unknown' LIMIT 1""", (ident,)).fetchone())

    def check_delivery(self, ident):
        with self.db() as db:
            if self.uncertain_receipt(db, ident):
                raise ValueError('有交付结果尚未核实，请先查看原目标和事件链路，避免重复发送')

    @staticmethod
    def receipt_rows(db, ids):
        # 分条按序号，独立请求按写入顺序。旧库数字形式的普通请求号也可能被存成整数。
        marks = ','.join('?' for _ in ids)
        return db.execute(f"""SELECT id,part,detail,rowid FROM receipts WHERE id IN ({marks})
            ORDER BY CASE WHEN typeof(part)='integer' AND part IS NOT json_extract(detail,'$.requestKey')
                          THEN part END, rowid""", tuple(ids))

    def delivery_view(self, db, ident):
        rows = list(self.receipt_rows(db, [ident]))
        details = [dict(part=r['part'], **json.loads(r['detail'])) for r in rows]
        version = None
        if any(r.get('status') in ('unknown','failed','rejected') and not r.get('reviewedAt') for r in details):
            version = hashlib.sha256(dump([tuple(r) for r in rows]).encode()).hexdigest()
        return details, version

    def acknowledge_delivery(self, ident, version):
        """本人核对的是本次看到的整组交付记录。只消除提醒，不更改交付状态或重试权限。"""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            _, current = self.delivery_view(db, ident)
            if not current or version != current:
                raise ValueError('交付记录已更新或已核对，请重新查看回执')
            db.execute("""UPDATE receipts SET detail=json_set(detail,'$.reviewedAt',CURRENT_TIMESTAMP)
                WHERE id=? AND json_extract(detail,'$.status') IN ('unknown','failed','rejected')
                AND json_extract(detail,'$.reviewedAt') IS NULL""", (ident,))

    def receipt(self, ident, index, result, *, total_parts=None):
        safe = {k: result[k] for k in ('status','messageId','notice','requestKey','error','errorCode','retryAt',
                                       'attemptedAt','sentAt','replyToMessageId','conversationId','atAll') if k in result}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if isinstance(index, str):
                # 分条序号是整数，按请求号交付则保留字符串身份。否则 SQLite 会把 01 与 1 视作同一项。
                stored = 'key:' + hashlib.sha256(index.encode()).hexdigest()
                db.execute("""UPDATE OR IGNORE receipts SET part=? WHERE id=? AND part=?
                              AND json_extract(detail,'$.requestKey')=?""", (stored, ident, index, index))
                index = stored
            # 重读相同凭据不改变排列顺序，不撤销本人对该凭据的核对。
            previous = db.execute('SELECT detail FROM receipts WHERE id=? AND part=?', (ident,index)).fetchone()
            if previous:
                prior = json.loads(previous[0])
                prior.pop('reviewedAt', None)
                prior.pop('totalParts', None)
                # 去重回放会隐藏首次错误详情。相同尝试的提示文案变化不产生新提醒。
                if prior == safe or (result.get('deduplicated') is True and safe.get('requestKey')
                                     and dict(prior, error=None) == dict(safe, error=None)):
                    return
            # 只使用实际发送器的分条计划。第一条之后中断也能区分部分与完整交付。
            if total_parts is not None:
                safe['totalParts'] = total_parts
            db.execute("""INSERT INTO receipts VALUES (?,?,?)
                          ON CONFLICT(id,part) DO UPDATE SET detail=excluded.detail""", (ident, index, dump(safe)))


class DurableBus:
    def __init__(self, config, handler, document=None):
        self.config, self.handler, self.document = config, handler, document

    @contextmanager
    def _poll_snapshot(self, source, event):
        with self.config.lock:
            doc = self.config.read()
            active = {s['match']['type'] for s in doc['subscriptions']
                      if s['enabled'] and s['match']['sourceId'] == source['id']}
            adapter = sources[source['kind']]
            if source not in doc['sources'] or not adapter.can_poll(active):
                yield None
                return
            # 同一采集期间停用又恢复时，来源本身可能完全相同，仍需核对所属时段。
            if adapter.recurring(source['config']):
                since = self.config.journal.active_since(cursor_key(source))
                if since is not None and datetime.fromisoformat(event.occurredAt).timestamp() <= since:
                    yield None
                    return
            yield doc

    def publish_polled(self, source, event):
        """采集期间删除、改期或停用时放弃旧结果，且不推进该批游标。"""
        return self.publish(event, snapshot=self._poll_snapshot(source, event))

    def publish(self, event, *, snapshot=None):
        # 推送已经离开实时通道，维护关机时要等它真正落盘。只重试同一不可变事件。
        # 轮询来源使用一次性快照和游标，失败时仍由原采集器按游标处理。
        for attempt in range(3):
            try:
                return self._publish(event, snapshot=snapshot)
            except (OSError, sqlite3.Error):
                if snapshot is not None or not getattr(self.config.journal, 'draining', False):
                    raise
                if attempt == 2:
                    self.config.journal.drain_failed = True
                    raise
                time.sleep(.15 * (attempt + 1))

    def _publish(self, event, *, snapshot):
        try:
            document = None if snapshot else self.document or self.config.read()
            ids, state = self.config.journal.route(document, event, self.handler, snapshot=snapshot)
            if state == 'superseded':
                return None
        except Exception as exc:
            with self.config.journal.db() as db:
                saved = db.execute("SELECT matches FROM inbox WHERE id=? AND state='failed'",(event.id,)).fetchone()
            if saved:
                return dict.fromkeys(json.loads(saved[0]),exc)
            raise
        return dict.fromkeys(ids)
