"""事项显式完成与重新接管。完成凭据绑定原生会话、最新任务轮次和本次接管。"""
from datetime import datetime, timezone
import json
from pathlib import Path

from .report_chain import valid_receipt
from .roles import DEFAULT, role_of


TASKS = """SELECT t.*, c.receipt AS completion FROM tasks t
           LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle"""
OPEN_PROJECTS = """SELECT json_extract(t.settings,'$.cwd') AS cwd
                   FROM tasks t LEFT JOIN task_completions c ON c.task_id=t.id AND c.cycle=t.cycle
                   WHERE t.project!='' AND c.receipt IS NULL"""
KEYS = {'taskId','threadId','jobId','cycle'}


def initialize(db):
    if 'cycle' not in {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}:
        # 旧版 completed 只说明一轮完成，不能倒推整项已确认。
        db.execute('ALTER TABLE tasks ADD COLUMN cycle INTEGER NOT NULL DEFAULT 1')
    db.execute("""CREATE TABLE IF NOT EXISTS task_completions(
                  task_id TEXT NOT NULL, cycle INTEGER NOT NULL, receipt TEXT NOT NULL,
                  PRIMARY KEY(task_id,cycle))""")


def has_open_children(manager, caller, thread=None):
    chats = getattr(manager.secretary, 'conversations', None)
    provider = getattr(manager.secretary, 'provider', None)
    if provider == getattr(chats, 'primary_key', None):
        provider = None
    with manager.db() as db:
        return db.execute(TASKS+""" WHERE t.caller_id=? AND c.receipt IS NULL
            AND (? IS NULL OR t.caller_thread_id=?)
            AND (t.caller_id != 'secretary' OR (COALESCE(json_extract(t.settings,'$._role'),?)=?
            AND json_extract(t.settings,'$._provider') IS ?)) LIMIT 1""",
            (caller,thread,thread,DEFAULT,role_of(manager.secretary),provider)).fetchone() is not None


def _overlaps_data(manager, project):
    workspace = manager.directory.parent.resolve()
    return project.is_relative_to(workspace) or workspace.is_relative_to(project)


def check_team_transition(manager):
    """首次开通分工前核对所有助手的未结项目。调用方持有事项锁直到分工写入。"""
    with manager.db() as db:
        for row in db.execute(OPEN_PROJECTS):
            if _overlaps_data(manager, Path(row['cwd']).resolve()):
                raise PermissionError('未结束的受托项目与工作台数据目录重叠，请先在原事项确认完成再启用秘书分工')


class ProjectOverlap(PermissionError):
    """迁移后旧项目与数据目录发生重叠，只可查看历史。"""


def check_project(manager, db, role, cwd):
    """同一工作台内的显式项目目录跨秘书独占，直到整项确认。调用方持有事项锁。"""
    project = Path(cwd).resolve()
    if 'team' in manager.config.read() and _overlaps_data(manager, project):
        raise ProjectOverlap('受托项目与工作台数据目录必须相互独立，请将工作台迁至独立目录后再试')
    for row in db.execute(OPEN_PROJECTS+" AND COALESCE(json_extract(t.settings,'$._role'),?)!=?", (DEFAULT,role)):
        other = Path(row['cwd']).resolve()
        if (project.is_relative_to(other) or other.is_relative_to(project)
                or (project.exists() and other.exists() and project.samefile(other))):
            raise PermissionError('项目目录由另一位秘书的未完成事项占用，请在原事项确认完成后再试')


def _check_key(request, task):
    if (type(request['cycle']) is not int or request['cycle']!=task['cycle']
            or not isinstance(request['jobId'],str) or not request['jobId']):
        raise ValueError('事项已变化，请重新核对最新轮次')


def record_check(manager, caller, result):
    # 查询结果和确认必须在同一发起人轮次内。新消息、重试或重启后必须重新核对。
    if result['status']!='completed' or result['completion']:
        return
    with manager.lock:
        parent=manager.secretary if caller=='secretary' else manager.sessions.get(caller)
        if not parent or not parent.thread_id:
            return
        with parent.db() as db:
            active=db.execute("SELECT id,turn_id FROM jobs WHERE status='running'").fetchone()
        if active:
            manager.checked_results[result['taskId']]=(caller,parent.thread_id,active['id'],active['turn_id'],
                                                      {key:result[key] for key in KEYS})


def _caller(manager, task, job, request, caller):
    """直接委派方只可在对应原请求或已验证回报轮确认，不能由执行者自行解除。"""
    parent = manager.secretary if caller=='secretary' else manager.sessions.get(caller)
    if (task['caller_id']!=caller or not parent or not parent.thread_id
            or parent.thread_id!=task['caller_thread_id'] or not request['threadId']):
        raise PermissionError('只能由原发起会话确认其直接委派的事项')
    tool = manager.task_tool(task)
    context = manager.job_context(task, job)
    if context.get('taskCycle', 1) != task['cycle']:
        raise PermissionError('该轮结果来自重新接管前，请由本人核对或等待接管后的新结果')
    with parent.db() as db:
        active=db.execute("SELECT id,turn_id,event FROM jobs WHERE status='running'").fetchone()
    if not active:
        raise PermissionError('没有正在处理的相关委派或回报')
    expected=(caller,parent.thread_id,active['id'],active['turn_id'],{key:request[key] for key in KEYS})
    if manager.checked_results.get(task['id'])!=expected:
        raise PermissionError('请在当前轮次先用 get_agent_result 核实最新结果和结束条件')
    event=json.loads(active['event'])
    origin=context.get('ownerReplyTo') or context.get('callerJobId')
    if event['type']=='agent.report':
        data=event['data']
        with manager.db() as db:
            ack=db.execute('SELECT * FROM report_receipts WHERE id=?',(active['id'],)).fetchone()
        if (not valid_receipt(manager, ack, event)
                or event['sourceId']!=manager.config.agent_source_id or data.get('targetThreadId')!=parent.thread_id
                or any(data.get(key)!=request[key] for key in ('taskId','threadId','jobId'))):
            raise PermissionError('仅可确认当前回报对应的最新轮次')
    elif not origin or active['id']!=origin:
        raise PermissionError('当前请求与该任务的最新轮次无关')
    if caller=='secretary' and hasattr(manager.config,'journal'):
        with manager.config.journal.db() as db:
            if not db.execute("SELECT 1 FROM lookups WHERE id=? AND json_extract(value,'$.type')=?",
                              (active['id'],event['type'])).fetchone():
                raise PermissionError('请先核对当前事件规则及结束条件')
    manager.check_subscription(tool,caller,origin=origin,task_id=task['id'])
    return active['id']


def confirm(manager, request, *, caller=None):
    """没有自动完成推断。入队、确认、重新接管和任务创建均在同一个管理器锁下串行。"""
    if not isinstance(request,dict) or set(request)!=KEYS | ({'reason'} if caller else set()):
        raise ValueError('请按最新事项、会话和轮次核对完成操作')
    reason=request.get('reason','本人在工作台确认完成')
    if not isinstance(reason,str) or not 1<=len(reason.strip())<=500:
        raise ValueError('请提供 1–500 字的完成依据')
    actor=caller or 'owner'
    with manager.lock:
        if manager.stopping.is_set():
            raise ValueError('服务正在停止')
        ident=manager.text(request,'taskId')
        task=manager.owned_task(ident,caller) if caller else manager.bound_task(ident)
        _check_key(request,task)
        if task['completion']:
            saved=json.loads(task['completion'])
            if any(saved[key]!=request[key] for key in KEYS):
                raise ValueError('本事项已确认，请查看实际完成凭据')
            return saved
        if has_open_children(manager,ident):
            raise ValueError('仍有未确认完成的下级事项，请先核对下级事项')
        session=manager.sessions.get(ident)
        if not session:
            if ident in manager.blocked_projects:
                raise ProjectOverlap(manager.blocked_projects[ident])
            raise ValueError('事项尚未加载，请刷新后再确认')
        with session.lock, session.db() as jobs:
            latest=jobs.execute('SELECT id,status,event FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()
            if not latest or latest['id']!=request['jobId'] or session.thread_id!=request['threadId']:
                raise ValueError('已有新轮次或会话已变化，请核对最新状态')
            if (session.turn_id or session.requests or session.state=='working'
                    or jobs.execute("SELECT 1 FROM jobs WHERE status IN ('pending','running','uncertain')").fetchone()
                    or latest['status'] not in (('completed',) if caller else ('completed','skipped','stopped'))):
                raise ValueError('还有在途任务、审批或未核实结果，暂不能确认完成')
            trigger=_caller(manager,task,latest,request,caller) if caller else None
            receipt={key:request[key] for key in KEYS}
            receipt.update(confirmedBy=actor,confirmedAt=datetime.now(timezone.utc).isoformat(),
                           reason=reason.strip(),callerJobId=trigger)
            with manager.db() as db:
                db.execute('INSERT INTO task_completions VALUES(?,?,?)',
                           (ident,task['cycle'],json.dumps(receipt,ensure_ascii=False)))
            # 先持久化，再停止进程。若此时重启，已确认事项不重新获取写锁。
            session.stopping.set()
            session.wakeup.set()
        manager.checked_results.pop(ident,None)
        manager.caller_tokens.pop(ident,None)
        session.close()
        manager.sessions.pop(ident,None)
        return receipt


def reopen(manager, request):
    """只能由本机工作台显式重新接管，读取结果和历史不改变接管状态。"""
    if not isinstance(request,dict) or set(request)!=KEYS:
        raise ValueError('重新接管需核对最新事项凭据')
    with manager.lock:
        if manager.stopping.is_set():
            raise ValueError('服务正在停止')
        task=manager.bound_task(manager.text(request,'taskId'))
        _check_key(request,task)
        receipt=json.loads(task['completion'] or '{}')
        if not receipt or not receipt['threadId'] or any(receipt[k]!=request[k] for k in KEYS):
            raise ValueError('没有匹配的已完成会话，请核对原事项')
        parent=manager.secretary if task['caller_id']=='secretary' else manager.sessions.get(task['caller_id'])
        if (not parent or parent.thread_id!=task['caller_thread_id']
                or parent.rebuild_state['state'] in ('pending','running')):
            raise ValueError('请先核对原发起会话，不能将后续回报转给其他会话')
        # 先核实归属和原始队列。目录缺失或被替换时不得消耗本次接管序号。
        history = manager.cold(task, True)
        if (not history or not history['jobs'] or history['threadId'] != request['threadId']
                or history['jobs'][0]['id'] != request['jobId']):
            raise ValueError('受托事项历史与完成凭据不匹配，请先核对工作台备份')
        with manager.db() as db:
            if task['project']:
                check_project(manager, db, manager.role_for_task(task), json.loads(task['settings'])['cwd'])
            db.execute('UPDATE tasks SET cycle=cycle+1 WHERE id=?',(task['id'],))
        manager.session(manager.task(task['id']))
        return dict(taskId=task['id'],cycle=task['cycle']+1)
