"""仅主人主动提交发布一次回执。先保存，后按当时订阅投递，重投需要显式操作。"""
import json
import sqlite3
import sys

from events.impl.inbox import InboxResponded, RESPONDED
from . import ownership
from .storage import Storage, digest, encode, field, image_bytes, latest, letter, one, post, stamp, uid


def _reply_data(db, info, response):
    # 同一事件恢复投递时必须保持提交时的内容。版本信的最新标题可能已经改变。
    title = info['title']
    if info['kind'] == 'thread':
        title = one(db, 'SELECT title FROM thread_versions WHERE letter=? AND reply=?',
                    info['id'], response['id'])['title']
    return dict(messageId=info['id'], responseId=response['id'], originEventId=info['origin'],
                originSubscriptionId=info['subscription'], purpose=info['purpose'], title=title,
                caseKey=info['case_key'], action=response['action'], text=response['text'], choice=response['choice'],
                attachmentId=response['attachment'], draftId=response['draft'], confirmationId=response['confirmation'])


class Mailbox(Storage):
    @staticmethod
    def case_keys(event, doc, matches):
        """同一事项在第一次写信前也要固定目标。键只含核实后的本地标识。"""
        from integrations.case_tools import bound_resources
        return {sid: digest([sid, purpose, key]) for sid, purpose, key in bound_resources(event, doc, matches)}

    def continuation(self, event, doc, matches):
        """路由只读查询。原信或已核验的本机回执可以续接原目标，正文不能指定秘书。"""
        # 原目标只能决定投递去向。即使本轮可见的规则已清空，也要先核验回执。
        # 规则正文和工具授权在 Journal.matched 按收件时的分工另行裁剪。
        from integrations.case_tools import bound_resources, verified_origin
        origin = verified_origin(self.config.journal, event, doc)
        if origin:
            target = self.config.journal.target_for(origin)
            return {s['id']: target for s in matches}
        required = 'team' in doc
        with self.db() as db:
            db.execute('BEGIN')
            if event['type'] == RESPONDED:
                _, message = self._response(db, event)
                target = ownership.original(self, db, message, required=required)
                return {s['id']: target for s in matches} if target else {}
            targets = {}
            for sid, purpose, key in bound_resources(event, doc, matches):
                row = db.execute("""SELECT id,origin FROM letters WHERE subscription=?
                                    AND purpose=? AND case_key=? AND kind='thread'""",
                                 (sid, purpose, key)).fetchone()
                if row:
                    target = ownership.original(self, db, row, required=required)
                    if target:
                        targets[sid] = target
            return targets

    def _stage(self, db, response, key, document):
        event_id = uid()
        db.execute('INSERT INTO outbox VALUES (?,?,?,?,?,?)',
                   (event_id, response, document['revision'], stamp(), 'saved', key))
        return event_id

    def submit(self, args, deliver):
        if set(args) - {'id', 'requestKey', 'text', 'choice', 'image', 'action', 'draftId', 'values', 'version'}:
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
                if info['kind'] not in ('action', 'thread'):
                    raise ValueError('该通知只需知悉')
                if info['kind'] == 'thread':
                    if action != 'reply' or image or (text and choice):
                        raise ValueError('请单独提交文字反馈或选择确认当前版本')
                elif 'version' in args:
                    raise ValueError('普通回执不接受事项版本')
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
                if info['kind'] == 'thread':
                    from .threads import bind_reply
                    bind_reply(db, info, args.get('version'), choice, response)
                attachment = uid() if image else ''
                if image:
                    db.execute('INSERT INTO images VALUES (?,?,?,?)', (attachment, *image, now))
                db.execute('INSERT INTO responses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           (response, message, now, key, signature, action, text, choice, attachment,
                            draft_id, confirmation, encode(edits)))
                db.execute("UPDATE letters SET state='submitted',updated=?,unread=0 WHERE id=?", (now, message))
                event_id = self._stage(db, response, key, document)
        return self.publish(event_id, deliver)

    def _thread_delivery(self, db, entry):
        """投递和本地回写分两次提交。重投前以路由日志为准，不能恢复已过期的投递。"""
        with self.config.journal.db() as journal:
            trace = journal.execute('SELECT state FROM inbox WHERE id=?', (entry['id'],)).fetchone()
        if not trace and entry['state'] in ('saved', 'failed'):
            return entry['state']
        if not trace or trace[0] not in ('queued', 'unmatched', 'failed'):
            raise ValueError('原投递已过期或尚待核实，请先查看事件记录')
        if trace[0] != entry['state']:
            db.execute('UPDATE outbox SET state=? WHERE id=?', (trace[0], entry['id']))
        return trace[0]

    def redeliver(self, args, deliver, *, unhandled=None):
        key = field(args.get('requestKey'))
        response = field(args.get('responseId'))
        document = self.config.read()
        with self.db(True) as db:
            row = latest(db, field(args.get('id')))
            if row['id'] != response:
                raise ValueError('只可重投当前回执')
            info = letter(db, row['letter'])
            if info['kind'] == 'thread':
                current = one(db, 'SELECT reply FROM thread_versions WHERE letter=? ORDER BY seq DESC LIMIT 1',
                              info['id'])
                if info['state'] != 'submitted' or current['reply'] != response:
                    raise ValueError('原信已处理或已更新，不能重投此回执')
            entry = one(db, 'SELECT * FROM outbox WHERE response=? ORDER BY rowid DESC LIMIT 1', response)
            if entry['request'] != key and args.get('eventId', entry['id']) != entry['id']:
                raise ValueError('回执已重新投递，请刷新后核对最新结果')
            self.config.journal.check_delivery(entry['id'])
            state = self._thread_delivery(db, entry) if info['kind'] == 'thread' else entry['state']
            # 投递回写失败也可能已产生任务。只有查不到任务或已核实结束时才允许补投。
            if (entry['request'] != key and state in ('failed', 'unmatched', 'saved')
                    and unhandled and unhandled(entry['id']) is False):
                raise ValueError('请先在原助手核对这一轮的处理结果')
            if entry['request'] == key or state in ('saved', 'failed'):
                event_id = entry['id']
            elif state == 'unmatched' or (
                    state == 'queued' and unhandled and unhandled(entry['id'])
                    and info['state'] == 'submitted'):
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
            data = _reply_data(db, info, row)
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

    def _response(self, db, event):
        """路由前和调用工具时，均核验同一份本人回执。"""
        entry = one(db, 'SELECT * FROM outbox WHERE id=?', event['id'])
        row = one(db, 'SELECT * FROM responses WHERE id=?', entry['response'])
        msg = letter(db, row['letter'])
        current = one(db, 'SELECT id FROM outbox WHERE response=? ORDER BY rowid DESC LIMIT 1', row['id'])
        if (event['type'] != RESPONDED or entry['state'] == 'unmatched' or event['sourceId'] != self.config.inbox_source_id
                or current['id'] != event['id'] or event.get('data') != _reply_data(db, msg, row)
                or latest(db, row['letter'])['id'] != row['id']):
            raise PermissionError('本次回执不匹配或已由新版本替换')
        return row, msg

    def bound(self, db, event, *, threaded=False):
        """附件及表单只准通过当前真实回执访问，工具不接收任意路径或记录 ID。"""
        row, msg = self._response(db, event)
        ownership.check(self, db, msg, self.config.journal.target_for(event['id']))
        if (msg['kind'] == 'thread') != threaded:
            raise PermissionError('当前工具不能处理此类型的回执')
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
            updated = post(db, msg['id'], row['id'], body, state, event_id=event['id'], subscription=subscription)
            db.execute('INSERT INTO sends VALUES (?,?,?,?)', (subscription, key, signature, msg['id']))
        self.notify(msg['id'], updated)
        return dict(messageId=msg['id'], status=state)
