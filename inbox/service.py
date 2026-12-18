"""仅主人主动提交发布一次回执。先保存，后按当时订阅投递，重投需要显式操作。"""
import json
import sqlite3
import sys

from events.impl.inbox import InboxResponded, RESPONDED
from .storage import Storage, digest, encode, field, image_bytes, latest, letter, one, post, stamp, uid


class Mailbox(Storage):
    def _stage(self, db, response, key, document):
        event_id = uid()
        db.execute('INSERT INTO outbox VALUES (?,?,?,?,?,?)',
                   (event_id, response, document['revision'], stamp(), 'saved', key))
        return event_id

    def submit(self, args, deliver):
        if set(args) - {'id', 'requestKey', 'text', 'choice', 'image', 'action', 'draftId', 'values'}:
            raise ValueError('回执含未知字段')
        message = field(args.get('id'))
        key = field(args.get('requestKey'))
        action = args.get('action', 'reply')
        text = field(args.get('text', ''), 6000, optional=True)
        choice = field(args.get('choice', ''), 30, optional=True)
        image = image_bytes(args.get('image'))
        signature = digest(args)
        document = self.config.read()
        with self.db(True) as db:
            previous = db.execute('SELECT * FROM responses WHERE request=?', (key,)).fetchone()
            if previous:
                if previous['signature'] != signature:
                    raise ValueError('同一请求不能更换回执')
                event_id = one(db, 'SELECT id FROM outbox WHERE response=? ORDER BY rowid DESC LIMIT 1',
                               previous['id'])['id']
            else:
                info = letter(db, message)
                if info['kind'] != 'action':
                    raise ValueError('该通知只需知悉')
                if choice and choice not in json.loads(info['choices']):
                    raise ValueError('请使用原信给出的选项')
                if choice and image:
                    raise ValueError('请选择反馈选项或上传附件，分开提交')
                draft_id = confirmation = ''
                edits = {}
                if action == 'reply':
                    if not (choice or image or text) or 'draftId' in args or 'values' in args:
                        raise ValueError('请填写一项有效的回执内容')
                elif action in ('confirm', 'revise'):
                    if text or image or choice:
                        raise ValueError('草稿操作不能夹带其他内容')
                    draft_id = field(args.get('draftId'))
                    draft = one(db, 'SELECT * FROM drafts WHERE id=? AND letter=?', draft_id, message)
                    last = latest(db, message)
                    current = draft['state'] == 'active' and draft['response'] == last['id']
                    correction = (draft['state'] == 'rejected' and action == 'revise'
                                  and last['action'] == 'confirm' and last['draft'] == draft_id)
                    if not (current or correction):
                        raise ValueError('草稿已更新或已确认，请刷新后核对')
                    if action == 'confirm':
                        if 'values' in args:
                            raise ValueError('请先提交更正，再核对新版本')
                        confirmation = uid()
                    else:
                        edits = args.get('values')
                        if (not isinstance(edits, dict) or set(edits) != set(json.loads(draft['vals']))
                                or any(not isinstance(v, str) or len(v) > 200 for v in edits.values())):
                            raise ValueError('更正字段与原草稿不符')
                else:
                    raise ValueError('未知回执操作')
                if db.execute("SELECT 1 FROM drafts WHERE letter=? AND state='confirmed'", (message,)).fetchone():
                    raise ValueError('还有一份已确认的草稿等待处理，请先核对结果')
                db.execute("UPDATE drafts SET state='superseded' WHERE letter=? AND state IN ('active','rejected')", (message,))
                if confirmation:
                    db.execute("UPDATE drafts SET state='confirmed' WHERE id=?", (draft_id,))
                response, now = uid(), stamp()
                attachment = uid() if image else ''
                if image:
                    db.execute('INSERT INTO images VALUES (?,?,?,?)', (attachment, *image, now))
                db.execute('INSERT INTO responses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           (response, message, now, key, signature, action, text, choice, attachment,
                            draft_id, confirmation, encode(edits)))
                db.execute("UPDATE letters SET state='submitted',updated=?,unread=0 WHERE id=?", (now, message))
                event_id = self._stage(db, response, key, document)
        return self.publish(event_id, deliver)

    def redeliver(self, args, deliver, *, unhandled=None):
        key = field(args.get('requestKey'))
        response = field(args.get('responseId'))
        document = self.config.read()
        with self.db(True) as db:
            row = latest(db, field(args.get('id')))
            if row['id'] != response:
                raise ValueError('只可重投当前回执')
            entry = one(db, 'SELECT * FROM outbox WHERE response=? ORDER BY rowid DESC LIMIT 1', response)
            if entry['request'] == key or entry['state'] in ('saved', 'failed'):
                event_id = entry['id']
            elif entry['state'] == 'unmatched' or (
                    entry['state'] == 'queued' and unhandled and unhandled(entry['id'])
                    and letter(db,row['letter'])['state'] == 'submitted'):
                if db.execute('SELECT 1 FROM outbox WHERE request=?', (key,)).fetchone():
                    raise ValueError('请使用新的重投标识')
                event_id = self._stage(db, response, key, document)
            else:
                raise ValueError('已投递的回执不能重新发布')
        return self.publish(event_id, deliver)

    def publish(self, event_id, deliver):
        with self.db() as db:
            entry = one(db, 'SELECT * FROM outbox WHERE id=?', event_id)
            row = one(db, 'SELECT * FROM responses WHERE id=?', entry['response'])
            info = letter(db, row['letter'])
        data = dict(messageId=info['id'], responseId=row['id'], originEventId=info['origin'],
                    originSubscriptionId=info['subscription'], purpose=info['purpose'], title=info['title'],
                    caseKey=info['case_key'], action=row['action'], text=row['text'], choice=row['choice'],
                    attachmentId=row['attachment'], draftId=row['draft'], confirmationId=row['confirmation'])
        state = entry['state']
        if state in ('saved', 'failed'):
            event = InboxResponded(id=event_id, sourceId=self.config.inbox_source_id,
                                   occurredAt=row['created'], receivedAt=entry['created'], data=data)
            try:
                snapshot = self.config.journal.revision(entry['revision'])
                _, state = self.config.journal.route(snapshot, event, deliver)
            except (ValueError, TypeError, RuntimeError, sqlite3.Error, OSError):
                state = 'failed'
            with self.db(True) as db:
                db.execute("UPDATE outbox SET state=? WHERE id=? AND state IN ('saved','failed')", (state,event_id))
                state = one(db, 'SELECT state FROM outbox WHERE id=?', event_id)['state']
        return dict(messageId=info['id'], responseId=row['id'], eventId=event_id, delivery=state)

    def recover(self, deliver):
        with self.db() as db:
            rows = list(db.execute("SELECT id FROM outbox WHERE state IN ('saved','failed') ORDER BY rowid"))
        for row in rows:
            self.publish(row['id'], deliver)

    def maintain(self, stopping, deliver):
        """重启时补投未完成的写入。明确未命中不补发，失败不影响其他来源。"""
        while not stopping.is_set():
            try:
                self.recover(deliver)
                self.purge()
            except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
                print(f'站内信恢复未完成，稍后重试（{type(exc).__name__}）', file=sys.stderr, flush=True)
            if stopping.wait(3600):
                break

    def bound(self, db, event):
        """附件及表单只准通过当前真实回执访问，工具不接收任意路径或记录 ID。"""
        entry = one(db, 'SELECT * FROM outbox WHERE id=?', event['id'])
        row = one(db, 'SELECT * FROM responses WHERE id=?', entry['response'])
        msg = letter(db, row['letter'])
        data = event['data']
        current = one(db, 'SELECT id FROM outbox WHERE response=? ORDER BY rowid DESC LIMIT 1', row['id'])
        if (event['type'] != RESPONDED or entry['state'] == 'unmatched' or event['sourceId'] != self.config.inbox_source_id
                or current['id'] != event['id'] or data.get('text') != row['text'] or data.get('choice') != row['choice']
                or data.get('responseId') != row['id'] or data.get('messageId') != row['letter']
                or data.get('action') != row['action'] or data.get('confirmationId') != row['confirmation']
                or data.get('draftId') != row['draft'] or data.get('attachmentId') != row['attachment']
                or data.get('originEventId') != msg['origin'] or data.get('originSubscriptionId') != msg['subscription']
                or data.get('caseKey') != msg['case_key'] or data.get('purpose') != msg['purpose']
                or latest(db, row['letter'])['id'] != row['id']):
            raise PermissionError('本次回执不匹配或已由新版本替换')
        return row, msg

    def follow_up(self, subscription, event, args):
        key, signature = field(args.get('requestKey'), 500), digest(args)
        body, state = field(args.get('body'), 16000), args.get('state', 'attention')
        if state not in ('attention','done'):
            raise ValueError('请指定需补充或已处理')
        with self.db(True) as db:
            row, msg = self.bound(db, event)
            existing = db.execute('SELECT * FROM sends WHERE subscription=? AND request=?', (subscription, key)).fetchone()
            if existing:
                if existing['signature'] != signature or existing['letter'] != msg['id']:
                    raise ValueError('同一 requestKey 不可更换内容')
                return dict(messageId=msg['id'], status='existing')
            if msg['state'] in ('draft','done') or row['confirmation']:
                raise ValueError('请先处理当前草稿或查看本次确认结果')
            updated = post(db, msg['id'], row['id'], body, state)
            db.execute('INSERT INTO sends VALUES (?,?,?,?)', (subscription, key, signature, msg['id']))
        self.notify(msg['id'], updated)
        return dict(messageId=msg['id'], status=state)
