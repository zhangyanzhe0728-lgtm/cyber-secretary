"""沿真实父子会话核实委派来源。只读历史回报，不恢复已关闭的执行进程。"""
import json


def stored_receipt(ack, ident, target):
    """仅返回标识、收件人和状态均有效的原始回执，含合法的未匹配结果。"""
    if not ack or not ident or not target:
        return None
    try:
        receipt = json.loads(ack['receipt'])
    except (TypeError, ValueError):
        return None
    if (isinstance(receipt, dict) and receipt.get('status') in ('queued', 'unmatched')
            and receipt.get('reportId') == ident == ack['id']
            and receipt.get('targetThreadId') == target and receipt.get('published') is True
            and isinstance(receipt.get('matchedSubscriptions'), list)
            and bool(receipt['matchedSubscriptions']) == (receipt['status'] == 'queued')):
        return receipt
    return None


def valid_receipt(manager, ack, event):
    """只有已投递且正文摘要一致的回执能用于授权。"""
    receipt = stored_receipt(ack, event.get('id'), event.get('data', {}).get('targetThreadId'))
    if not receipt or receipt['status'] != 'queued' or ack['message_hash'] != manager.report_digest(event['data']):
        return False
    if 'team' in manager.config.read():
        try:
            task = manager.bound_task(event['data']['taskId'])
            return manager.report_belongs(task, event['id'])
        except (KeyError, ValueError):
            return False
    return True


def _origin(context):
    return context.get('callerJobId'), context.get('ownerReplyTo')


def _read(session, ident):
    with session.db() as db:
        row = db.execute('SELECT event FROM jobs WHERE id=?', (ident,)).fetchone()
    event = json.loads(row['event']) if row else {}
    if not ident or event.get('id') != ident:
        raise PermissionError('相关轮次缺失或已变化')
    return event


class Trace:
    def __init__(self, manager, db):
        self.manager = manager
        self.db = db
        self.seen = set()
        self.reports = []

    def hop(self, parent_id, parent, report):
        """回报指向直接下级的真实执行轮，不能到另一会话中查找相同的本地轮次 ID。"""
        ident, data = report['id'], report['data']
        if ident in self.seen or not data.get('taskId'):
            raise PermissionError('回报关联重复或缺失')
        self.seen.add(ident)
        self.reports.append(ident)
        task = self.manager.owned_task(data['taskId'], parent_id)
        ack = self.db.execute('SELECT * FROM report_receipts WHERE id=?', (ident,)).fetchone()
        if (report['sourceId'] != self.manager.config.agent_source_id or not parent.thread_id
                or task['caller_thread_id'] != parent.thread_id or data.get('targetThreadId') != parent.thread_id
                or not valid_receipt(self.manager, ack, report)):
            raise PermissionError('回报与原委派或收件凭据不匹配')
        child = self.manager.session(task, inspect_only=True)
        if not child.thread_id or data.get('threadId') != child.thread_id:
            raise PermissionError('执行会话与回报不匹配')
        job = _read(child, data.get('jobId'))
        context = self.context(task, child, job)
        # 兼容旧版汇总回报沿用了下级的本地轮次 ID。始终使用核实后的上级来源。
        if _origin(data) not in (_origin(context), _origin(job['data'])):
            raise PermissionError('回报上游与真实执行轮不匹配')
        return task, context

    def context(self, task, session, event):
        # A 在接到 B 回报后向上汇总时，B 的 callerJobId 只在 A 的会话中有意义。
        # 先核实 B，再沿 A 的轮次回到接收上级委派的消息。每份回报都约束最终交付。
        nested = event['type'] == 'agent.report'
        while event['type'] == 'agent.report':
            _, child_context = self.hop(task['id'], session, event)
            event = _read(session, child_context.get('callerJobId'))
        if event['type'] != 'agent.message':
            raise PermissionError('未找到对应的委派消息')
        context = event['data']
        if event['id'] == self.manager.initial_job_id and context.get('callerJobId') != task['caller_job_id']:
            raise PermissionError('首次委派来源不匹配')
        if nested:
            # 回报轮仅继承关联和接管序号，不继承原消息的图片、回复或其他操作授权。
            return {k: context[k] for k in ('callerJobId', 'ownerReplyTo', 'taskCycle') if k in context}
        return context

    def path(self, task_id, ident, *, delivery, granted_by=None):
        allow_transition = False
        parent = self.manager.secretary
        while ident:
            event = _read(parent, ident)
            if event['type'] != 'agent.report':
                return (ident, *reversed(self.reports))
            if ident == granted_by:
                # A 的回报直接授权新事项 B。续办 B 仍要核实 A 的来路，
                # 但不能越过这份派单，借用 A 更早的工具权限。
                authorized = (ident, *reversed(self.reports))
                self.path(event['data'].get('taskId'), ident, delivery=True)
                return authorized
            if event['data'].get('taskId') != task_id and not allow_transition:
                break
            task, context = self.hop('secretary', parent, event)
            task_id = task['id']
            # 秘书可在 A 的回报中委派普通工具 B。跨事项只能继承交付限制。
            allow_transition = (delivery and not context.get('ownerReplyTo')
                                and not json.loads(task['settings']).get('_subscriptionOnly'))
            ident = context.get('ownerReplyTo') or context.get('callerJobId')
        raise PermissionError('回报无法追溯到原委派，不能沿用订阅授权')
