"""本人对话的两种加急操作。新请求仍经事件队列，补充说明只属当前原生轮次。"""
from datetime import datetime, timezone
import json

from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE


class NativeRejection(RuntimeError):
    """原生服务明确返回了错误。断线、超时没有这样的凭据。"""


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS turn_guidance(
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL, thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
        text TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS guidance_job ON turn_guidance(job_id)')


def next_job(db):
    # 只有本机本人对话可以设置优先级。优先和普通两组中分别维持入队顺序。
    return db.execute("""SELECT * FROM jobs WHERE status='pending'
        ORDER BY CASE WHEN json_extract(event,'$.sourceId')=?
                       AND json_extract(event,'$.type')=?
                       AND json_extract(event,'$.data.priority')=1 THEN 0 ELSE 1 END, rowid
        LIMIT 1""",(CHAT_SOURCE['id'],OWNER_MESSAGE)).fetchone()


def active_turn(db, turn_id):
    if not turn_id:
        return None
    row=db.execute("SELECT id,event FROM jobs WHERE status='running' AND turn_id=?", (turn_id,)).fetchone()
    if row:
        event=json.loads(row['event'])
        summary=event['data'].get('text','') if event['type']==OWNER_MESSAGE else ''
        return dict(jobId=row['id'],turnId=turn_id,sourceId=event['sourceId'],type=event['type'],
                    preview=' '.join(summary.split())[:42])
    return None


def attach_guidance(db, items):
    if not items:
        return
    jobs={item['id']:item for item in items}
    marks=','.join('?' for _ in jobs)
    for row in db.execute(f"""SELECT job_id,text,state,created_at,turn_id FROM turn_guidance
                             WHERE job_id IN ({marks}) ORDER BY rowid""",tuple(jobs)):
        jobs[row['job_id']].setdefault('guidance',[]).append(
            dict(text=row['text'],state=row['state'],createdAt=row['created_at'],turnId=row['turn_id']))


def steer(session, config, ident, data):
    """先持久化请求。永不自动重试或改投下一轮，原生 expectedTurnId 是最终并发校验。"""
    thread, job, turn, text = (data[k] for k in ('threadId','jobId','turnId','text'))
    if not all(isinstance(s,str) and 0<len(s)<=256 for s in (thread,job,turn)):
        raise ValueError('请核对当前秘书会话和执行轮次')
    with config.journal.lock, session.lock, config.lock:
        chats = getattr(session, 'conversations', None)
        if chats and chats.current(data.get('selection', chats.primary_key)) is not session:
            raise ValueError('当前助手不支持补充正在执行的任务')
        if session.identity_task_id!='secretary':
            raise PermissionError('只允许引导秘书本轮')
        with session.db() as db:
            prior=db.execute('SELECT * FROM turn_guidance WHERE id=?',(ident,)).fetchone()
            if prior:
                if (prior['thread_id'],prior['job_id'],prior['turn_id'],prior['text'])!=(thread,job,turn,text):
                    raise ValueError('同一引导标识不能更换轮次或内容')
                return dict(id=ident,state=prior['state'],jobId=job,turnId=turn)
            doc=config.read()
            if not doc['secretary']['enabled'] or data['revision']!=doc['revision']:
                raise ValueError('秘书已停用或配置已更新，请刷新核对')
            if (session.stopping.is_set() or session.rebuild_state['state'] in ('pending','running')
                    or session.state!='working' or session.thread_id!=thread or session.turn_id!=turn
                    or not db.execute("SELECT 1 FROM jobs WHERE id=? AND turn_id=? AND status='running'",
                                      (job,turn)).fetchone()):
                raise ValueError('原轮次已结束或已切换。引导未发送，草稿已保留')
            if session.requests:
                raise ValueError('请先处理本轮待确认的请求，引导不能替代审批')
            if db.execute("SELECT 1 FROM turn_guidance WHERE job_id=? AND state='sending'",(job,)).fetchone():
                raise ValueError('上一条引导还在发送，请稍后核对')
            with config.journal.db() as journal:
                if journal.execute('SELECT 1 FROM inbox WHERE id=?',(ident,)).fetchone():
                    raise ValueError('消息已作为独立请求提交，不能改成引导')
            previous=config.setup.pending_card(thread,job)
            db.execute('INSERT INTO turn_guidance VALUES (?,?,?,?,?,?,?)',
                       (ident,job,thread,turn,text,'sending',datetime.now(timezone.utc).isoformat()))

    # 不能持有会话锁等回执，读线程需要该锁。绝不切换会话或借用新轮次。
    state='unknown'
    try:
        receipt=session.rpc('turn/steer',dict(threadId=thread,expectedTurnId=turn,
                            input=[dict(type='text',text='【本轮引导】\n'+text)]),timeout=12)
        if isinstance(receipt,dict) and receipt.get('turnId')==turn:
            state='accepted'
    except NativeRejection:
        state='rejected'
    except (OSError,RuntimeError):
        pass
    with session.lock, config.lock, session.db() as db:
        if previous and state!='rejected':
            config.setup.expire_card(previous)
        db.execute('UPDATE turn_guidance SET state=? WHERE id=?',(state,ident))
    return dict(id=ident,state=state,jobId=job,turnId=turn)
