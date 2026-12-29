"""单机单主人收件箱。站内信与秘书会话、路由日志的生命周期相互独立。"""
import base64
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
import sqlite3
from uuid import uuid4

from desktop.lease import plain
from . import ownership


def stamp():
    return datetime.now(timezone.utc).isoformat()


def uid():
    return uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def field(value, limit=200, *, optional=False):
    if not isinstance(value, str) or len(value) > limit or (not optional and not value.strip()):
        raise ValueError(f'请检查文字内容，最长 {limit} 字')
    return value.strip()


def image_bytes(value):
    if not value:
        return
    from PIL import Image
    try:
        if not isinstance(value, str) or len(value) > 940000:
            raise ValueError()
        data = base64.b64decode(value, validate=True)
        if len(data) > 680 * 1024:
            raise ValueError()
        with Image.open(io.BytesIO(data), formats=['PNG', 'JPEG']) as im:
            if max(im.size) > 3000 or getattr(im, 'n_frames', 1) != 1:
                raise ValueError()
            im.verify()
        with Image.open(io.BytesIO(data), formats=['PNG', 'JPEG']) as im:
            im.load()
            return 'image/' + im.format.lower(), data
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ValueError('请上传单张完整 PNG 或 JPEG，最长边 3000 像素，最大 680 KB') from None


SCHEMA = """
CREATE TABLE IF NOT EXISTS letters(
 id TEXT PRIMARY KEY, origin TEXT NOT NULL, subscription TEXT NOT NULL, source TEXT NOT NULL, related TEXT,
 kind TEXT, title TEXT, body TEXT, purpose TEXT, case_key TEXT, choices TEXT, expires TEXT,
 created TEXT, updated TEXT, unread INTEGER, state TEXT, UNIQUE(subscription, purpose, case_key));
CREATE TABLE IF NOT EXISTS letter_targets(
 letter TEXT PRIMARY KEY NOT NULL, role_id TEXT NOT NULL, target TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS letters_by_role ON letter_targets(role_id,letter);
CREATE TABLE IF NOT EXISTS cards(letter TEXT PRIMARY KEY, content TEXT);
CREATE TABLE IF NOT EXISTS sends(
 subscription TEXT, request TEXT, signature TEXT, letter TEXT, PRIMARY KEY(subscription, request));
CREATE TABLE IF NOT EXISTS posts(
 id TEXT PRIMARY KEY, letter TEXT, created TEXT, body TEXT, response TEXT, state TEXT);
CREATE INDEX IF NOT EXISTS by_subscription ON letters(subscription);
CREATE INDEX IF NOT EXISTS submitted_by_subscription ON letters(subscription) WHERE state='submitted';
CREATE INDEX IF NOT EXISTS letter_origin ON letters(origin);
CREATE INDEX IF NOT EXISTS letter_counts ON letters(unread,updated);
CREATE INDEX IF NOT EXISTS letter_actions ON letters(id) WHERE state!='done' AND kind!='notice';
CREATE INDEX IF NOT EXISTS by_letter ON posts(letter);
CREATE TABLE IF NOT EXISTS responses(
 id TEXT PRIMARY KEY, letter TEXT, created TEXT, request TEXT UNIQUE, signature TEXT,
 action TEXT, text TEXT, choice TEXT, attachment TEXT, draft TEXT, confirmation TEXT, edits TEXT);
CREATE INDEX IF NOT EXISTS replies ON responses(letter);
CREATE TABLE IF NOT EXISTS outbox(
 id TEXT PRIMARY KEY, response TEXT, revision INTEGER, created TEXT, state TEXT, request TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS attempts ON outbox(response);
CREATE TABLE IF NOT EXISTS images(id TEXT PRIMARY KEY, mime TEXT, bytes BLOB, created TEXT);
CREATE TABLE IF NOT EXISTS drafts(
 id TEXT PRIMARY KEY, letter TEXT, response TEXT UNIQUE, attachment TEXT, tool TEXT,
 title TEXT, label TEXT, fields TEXT, vals TEXT, state TEXT, created TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS versions ON drafts(letter);
CREATE TABLE IF NOT EXISTS preferences(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS thread_versions(
 letter TEXT NOT NULL, seq INTEGER NOT NULL, version TEXT NOT NULL UNIQUE, origin TEXT NOT NULL,
 request TEXT NOT NULL, resource TEXT NOT NULL, label TEXT NOT NULL, title TEXT NOT NULL,
 body TEXT NOT NULL, state TEXT NOT NULL, created TEXT NOT NULL, result TEXT NOT NULL, reply TEXT UNIQUE,
 PRIMARY KEY(letter,seq), UNIQUE(letter,request));
CREATE INDEX IF NOT EXISTS thread_origin ON thread_versions(origin);
CREATE TABLE IF NOT EXISTS update_receipts(
 event TEXT NOT NULL, letter TEXT NOT NULL, created TEXT NOT NULL, subscription TEXT, version TEXT);
CREATE INDEX IF NOT EXISTS event_updates ON update_receipts(event,letter,version);
CREATE INDEX IF NOT EXISTS letter_updates ON update_receipts(letter);
"""


def one(db, sql, *params):
    row = db.execute(sql, params).fetchone()
    if not row:
        raise ValueError('未找到对应信件或记录，请刷新后重试')
    return row


def letter(db, ident):
    return one(db, """SELECT l.*,coalesce(t.role_id,'default') AS role_id FROM letters l
               LEFT JOIN letter_targets t ON t.letter=l.id WHERE l.id=?""", field(ident))


def latest(db, message):
    return one(db, 'SELECT * FROM responses WHERE letter=? ORDER BY rowid DESC LIMIT 1', message)


def post(db, message, response, body, state, *, event_id, subscription=None):
    now = stamp()
    db.execute('INSERT INTO posts VALUES (?,?,?,?,?,?)', (uid(), message, now, body, response, state))
    db.execute('UPDATE letters SET updated=?,unread=1,state=? WHERE id=?', (now, state, message))
    db.execute('INSERT INTO update_receipts VALUES (?,?,?,?,NULL)', (event_id, message, now, subscription))
    return now


def summary(row):
    item = dict(id=row['id'], roleId=row['role_id'], originEventId=row['origin'], originSubscriptionId=row['subscription'],
                source=row['source'], relatedEventIds=json.loads(row['related']), kind=row['kind'],
                preview=row['body'].splitlines()[0][:100],
                title=row['title'], purpose=row['purpose'], caseKey=row['case_key'], expiresAt=row['expires'],
                expired=bool(row['expires'] and row['expires'] <= stamp()), created=row['created'],
                updated=row['updated'], unread=bool(row['unread']), state=row['state'])
    if row['kind'] == 'thread':
        item['canConfirm'] = row['state'] == 'attention' and bool(json.loads(row['choices']))
    return item


class Storage:
    def __init__(self, config):
        self.config = config
        self.notifications = None
        self.path = config.path.with_suffix('.mail.sqlite3').absolute()
        self._identity = {self.path.parent: plain(self.path.parent)}
        if os.path.lexists(self.path):
            self._identity[self.path] = plain(self.path)
        with self.db() as db:
            db.executescript(SCHEMA)
        self._identity[self.path] = plain(self.path)
        self.purge()

    def notify(self, ident, updated):
        """仅在新内容提交成功后调用。重试、已读、回执和历史信件不补发。"""
        if self.notifications:
            self.notifications.enqueue(ident, updated)

    @contextmanager
    def db(self, write=False):
        for part, expected in self._identity.items():
            if not os.path.samestat(plain(part), expected):
                raise ValueError('站内信目录或信箱文件已变化，请核对原工作台')
        for suffix in ('-journal', '-wal', '-shm'):
            try:
                plain(self.path.with_name(self.path.name + suffix), sqlite_temporary=True)
            except FileNotFoundError:
                pass  # SQLite 提交时会立即移除临时日志。
        mode = 'rw' if self.path in self._identity else 'rwc'
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=' + mode, uri=True, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA secure_delete=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    def purge(self):
        with self.db(True) as db:
            db.execute("DELETE FROM images WHERE unixepoch(created) <= unixepoch()-7*86400")

    @staticmethod
    def _superseded(db, candidates):
        # 每个回复可能重投多次，同一封信也可能有新回复。不能只按当前的事件 ID 关联。
        return {r[0] for r in db.execute("""SELECT o.id FROM outbox o
            JOIN responses r ON r.id=o.response JOIN letters l ON l.id=r.letter
            WHERE o.id IN (SELECT value FROM json_each(?)) AND
              (l.state!='submitted' OR EXISTS
               (SELECT 1 FROM responses WHERE letter=l.id AND rowid>r.rowid) OR EXISTS
               (SELECT 1 FROM outbox WHERE response=o.response AND rowid>o.rowid))""",
            (encode(list(candidates)),))}

    def superseded(self, candidates):
        if not candidates:
            return set()
        with self.db() as db:
            return self._superseded(db, candidates)

    @contextmanager
    def guard_retry(self, event_id):
        """原会话重试和原信重新投递互斥。仅在有对应回执时占用信件写事务。"""
        with self.db() as db:
            found = db.execute('SELECT 1 FROM outbox WHERE id=?', (event_id,)).fetchone()
        if not found:
            yield
            return
        with self.db(True) as db:
            if self._superseded(db, [event_id]):
                raise ValueError('原信已处理或回执已重新投递，请核对最新版本')
            yield

    def links(self, event_id):
        with self.db() as db:
            rows = db.execute("""SELECT id,title FROM letters WHERE origin=? OR EXISTS
                (SELECT 1 FROM json_each(letters.related) WHERE value=?) OR id IN
                (SELECT r.letter FROM responses r JOIN outbox o ON o.response=r.id WHERE o.id=?) OR id IN
                (SELECT letter FROM thread_versions WHERE origin=?)""",
                (event_id,event_id,event_id,event_id))
            return [dict(row) for row in rows]

    def deliveries(self, event_id, matches=()):
        """只认本次写信或更新原信的事务凭据。提及、关联、提交回执均不代表已交付。"""
        with self.db() as db:
            rows = db.execute("""
                SELECT id,subscription,created,0 AS seq,0 AS confirmed,NULL AS request,NULL AS case_key,
                       NULL AS reply,0 AS position FROM letters WHERE origin=? AND kind!='thread'
                UNION ALL
                SELECT l.id,coalesce(u.subscription,CASE WHEN p.reply IS NULL THEN l.subscription END),
                       v.created,v.seq,v.state='done' AND v.label!='',v.request,l.case_key,p.reply,v.seq
                    FROM thread_versions v
                    LEFT JOIN thread_versions p ON p.letter=v.letter AND p.seq=v.seq-1
                    LEFT JOIN update_receipts u ON u.event=v.origin AND u.letter=v.letter AND u.version=v.version
                    JOIN letters l ON l.id=v.letter WHERE v.origin=?
                UNION ALL
                SELECT l.id,u.subscription,u.created,NULL,0,NULL,NULL,NULL,u.rowid FROM update_receipts u
                    JOIN letters l ON l.id=u.letter WHERE u.event=? AND u.version IS NULL
                ORDER BY created DESC,position DESC""", (event_id, event_id, event_id))
            result = []
            for row in rows:
                receipt = {k: row[k] for k in ('id','subscription','created','seq','confirmed')}
                if row['reply'] and not receipt['subscription']:
                    # 旧版只保存了版本请求键，不能把反馈轮的交付算给原信创建者。
                    receipt['subscription'] = next((sid for sid in matches
                        if digest([sid, row['case_key'], row['reply']]) == row['request']), None)
                result.append(receipt)
            return result

    def attachment(self, db, ident):
        row = db.execute("""SELECT * FROM images WHERE id=? AND
                           unixepoch(created)>unixepoch()-7*86400""", (ident,)).fetchone()
        if not row:
            raise ValueError('附件已清理或过期，请重新上传')
        return dict(mime=row['mime'], image=base64.b64encode(row['bytes']).decode('ascii'))

    def previous(self, subscription, key, signature, *, origin):
        target = ownership.sender(self.config, origin)
        with self.db() as db:
            r = db.execute('SELECT * FROM sends WHERE subscription=? AND request=?', (subscription,key)).fetchone()
            if r:
                ownership.check_request(self, db, r, target)
                if r['signature'] != signature:
                    raise ValueError('同一 requestKey 不可更换内容')
                return dict(messageId=r['letter'], status='existing')

    def send(self, subscription, origin, source, args, signature=None, *, update_notice=False):
        kind = args.get('kind')
        if kind not in ('notice', 'action'):
            raise ValueError('来信类型需要为 notice 或 action')
        choices = args.get('choices', [])
        if not isinstance(choices, list) or len(choices)>6 or (choices and kind != 'action'):
            raise ValueError('待办最多提供 6 个选项')
        choices = [field(c, 30) for c in choices]
        if len(set(choices)) != len(choices):
            raise ValueError('快捷选项重复')
        deadline = args.get('expiresAt')
        if deadline:
            expiry = datetime.fromisoformat(field(deadline, 60))
            if not expiry.tzinfo or kind != 'action':
                raise ValueError('截止时间仅用于待办，须包含时区')
            deadline = expiry.astimezone(timezone.utc).isoformat()
        title, body = field(args.get('title'), 120), field(args.get('body'), 16000)
        purpose, case = field(args.get('purpose'), 80), field(args.get('caseKey'), 500)
        key, signature = field(args.get('requestKey'), 500), signature or digest(args)
        target = ownership.sender(self.config, origin)
        for related in args.get('relatedEventIds', []):
            if not target or self.config.journal.target_for(related) != target:
                raise PermissionError('只能关联原秘书和原助手收到的事件')
        with self.db(True) as db:
            existing = db.execute('SELECT * FROM sends WHERE subscription=? AND request=?',
                                  (subscription, key)).fetchone()
            if existing:
                ownership.check_request(self, db, existing, target)
                if existing['signature'] != signature:
                    raise ValueError('同一 requestKey 不可更换内容')
                return dict(messageId=existing['letter'], status='existing')
            old = db.execute('SELECT id,kind,origin,related FROM letters WHERE subscription=? AND purpose=? AND case_key=?',
                             (subscription, purpose, case)).fetchone()
            now, ident = stamp(), uid()
            status = 'existing' if old else 'sent'
            if old:
                ownership.check(self, db, old, target)
                if old['kind'] == 'thread':
                    raise PermissionError('请使用原事项的版本更新工具')
                ident = old['id']
                if update_notice:
                    if old['kind'] != 'notice' or kind != 'notice':
                        raise ValueError('仅可更新同一事项的通知')
                    related = json.loads(old['related'])
                    if origin != old['origin'] and origin not in related:
                        # 保留原文和主人的知悉状态，更新标题与预览。每个更新事件最多追加一次。
                        db.execute("""UPDATE letters SET title=?,body=?||body,updated=?,unread=1,
                                      related=? WHERE id=?""", (title, body + '\n\n【此前提醒】\n', now,
                                                               encode([*related, origin]), ident))
                        status = 'updated'
                        db.execute('INSERT INTO update_receipts VALUES (?,?,?,?,NULL)', (origin, ident, now, subscription))
            else:
                if deadline and deadline <= now:
                    raise ValueError('行动时段已结束，不能创建过期待办')
                db.execute('INSERT INTO letters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (ident, origin, subscription, source, encode(args.get('relatedEventIds', [])),
                            kind, title, body, purpose, case, encode(choices), deadline or '',
                            now, now, 1, 'pending'))
                ownership.record(db, ident, target)
                if args.get('card'):
                    db.execute('INSERT INTO cards VALUES (?,?)', (ident, encode(args['card'])))
            db.execute('INSERT INTO sends VALUES (?,?,?,?)', (subscription, key, signature, ident))
        if status != 'existing':
            self.notify(ident, now)
        return dict(messageId=ident, status=status)

    def listing(self, counts=False, role_id=None):
        """仅本机信件。工作台还会按原投递目标核对处理状态和独立的会话请求。"""
        from .listing import read, finish
        return finish(*read(self, counts, role_id), counts)

    def detail(self, ident, mark=False, acknowledge=False):
        with self.db(mark or acknowledge) as db:
            if not (mark or acknowledge):
                # 版本号和显示给主人的正文必须属于同一份快照。
                db.execute('BEGIN')
            info = letter(db, ident)
            if acknowledge:
                if info['kind'] != 'notice':
                    raise ValueError('待办需要提交回执')
                db.execute("UPDATE letters SET unread=0,state='done' WHERE id=?", (ident,))
            elif mark:
                db.execute('UPDATE letters SET unread=0 WHERE id=?', (ident,))
            item = summary(letter(db, ident))
            card = db.execute('SELECT content FROM cards WHERE letter=?',(ident,)).fetchone()
            item.update(body=info['body'], choices=json.loads(info['choices']), card=json.loads(card[0]) if card else None)
            item['posts'] = [dict(r) for r in db.execute(
                'SELECT id,created,body,response,state FROM posts WHERE letter=? ORDER BY rowid', (ident,))]
            item['replies'] = [dict(r) for r in db.execute("""SELECT r.id,r.created,r.text,r.choice,r.action,
                r.attachment,r.draft, i.id IS NOT NULL AS available, o.id AS eventId, o.state AS delivery,
                (SELECT count(*) FROM outbox WHERE response=r.id) AS attempts FROM responses r LEFT JOIN images i
                ON i.id=r.attachment AND unixepoch(i.created)>unixepoch()-7*86400
                JOIN outbox o ON o.rowid=(SELECT max(rowid) FROM outbox WHERE response=r.id)
                WHERE r.letter=? ORDER BY r.rowid""", (ident,))]
            drafts = db.execute('SELECT * FROM drafts WHERE letter=? ORDER BY rowid', (ident,))
            item['drafts'] = [dict(id=r['id'], title=r['title'], state=r['state'], label=r['label'],
                                   created=r['created'], fields=json.loads(r['fields']), values=json.loads(r['vals']),
                                   responseId=r['response']) for r in drafts]
            if info['kind'] == 'thread':
                from .threads import add_detail
                add_detail(db, item)
            else:
                last = db.execute('SELECT event FROM update_receipts WHERE letter=? ORDER BY rowid DESC LIMIT 1',
                                  (ident,)).fetchone()
                if last:
                    item['latestEventId'] = last[0]
            return item
