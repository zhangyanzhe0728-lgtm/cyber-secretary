"""工具提交表单，主人修改或确认，工具验证原版本。这里只管理版本，不解释字段。"""
from contextlib import contextmanager
import json
from .storage import uid, encode, one, post, stamp


def read_submission(box, event, tool):
    with box.db() as db:
        response, msg = box.bound(db, event)
        if response['choice'] or response['action'] not in ('reply', 'revise'):
            raise PermissionError('本次回复不需要生成草稿')
        prior = db.execute('SELECT id FROM drafts WHERE response=? AND tool=?',
                           (response['id'], tool)).fetchone()
        if prior:
            return dict(existing=prior['id'])
        attached = response['attachment']
        if response['action'] == 'revise':
            original = one(db, 'SELECT * FROM drafts WHERE letter=? AND id=? AND tool=?',
                           msg['id'], response['draft'], tool)
            attached = original['attachment']
        return dict(attachment=attached, text=response['text'], edits=json.loads(response['edits']),
                    image=box.attachment(db, attached)['image'] if attached and not response['draft'] else None)


def present(box, event, tool, submission, *, title, label, fields, values, instruction):
    if set(values) != {f['name'] for f in fields}:
        raise ValueError('草稿结构不完整')
    with box.db(True) as db:
        response, msg = box.bound(db, event)
        old = db.execute('SELECT id FROM drafts WHERE response=? AND tool=?',
                         (response['id'], tool)).fetchone()
        if old:
            return old['id']
        if msg['state'] != 'submitted' or response['action'] not in ('reply','revise'):
            raise ValueError('原回执已处理或已更新')
        version = uid()
        db.execute('INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                   (version, msg['id'], response['id'], submission['attachment'], tool, title,
                    label, encode(fields), encode(values), 'active', stamp(), ''))
        updated = post(db, msg['id'], response['id'], instruction, 'draft', event_id=event['id'])
    box.notify(msg['id'], updated)
    return version


class Confirmation:
    def __init__(self, db, row, draft, event_id):
        self.db, self.row, self.draft = db, row, draft
        self.event_id = event_id
        self.updated = None
        self.values = json.loads(draft['vals'])
        self.result = json.loads(draft['result']) if draft['result'] else None

    def finish(self, result, description, *, state='done', accepted=True, card=None):
        if self.result is not None:
            raise ValueError('该版本已有处理结果')
        self.db.execute("UPDATE drafts SET state=?,result=? WHERE id=?",
                        ('accepted' if accepted else 'rejected', encode(result), self.draft['id']))
        if card:
            self.db.execute('INSERT OR REPLACE INTO cards VALUES (?,?)', (self.row['letter'], encode(card)))
        if accepted and self.draft['attachment']:
            self.db.execute('DELETE FROM images WHERE id=?', (self.draft['attachment'],))
        self.updated = post(self.db, self.row['letter'], self.row['id'], description, state, event_id=self.event_id)
        self.result = result


@contextmanager
def confirmed(box, event, tool):
    """只读取已由本机主人确认的版本。跨库写入必须由工具根据业务唯一标识幂等处理。"""
    with box.db(True) as db:
        row, msg = box.bound(db, event)
        if row['action'] != 'confirm' or not row['confirmation']:
            raise PermissionError('没有本次操作的本人确认记录')
        draft = one(db, 'SELECT * FROM drafts WHERE letter=? AND id=? AND tool=?',
                    msg['id'], row['draft'], tool)
        if draft['state'] not in ('confirmed','accepted','rejected'):
            raise PermissionError('草稿版本已失效')
        confirmation = Confirmation(db, row, draft, event['id'])
        yield confirmation
    if confirmation.updated:
        box.notify(row['letter'], confirmation.updated)
