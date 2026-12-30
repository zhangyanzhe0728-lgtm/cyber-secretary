"""单轮工作台能力。协议层只翻译消息，是否可执行由这里和公共工具分发器共同核对。"""
from copy import deepcopy
import json
import secrets
import threading
import time

from events.catalog import restricted
from .agent_cli import ConnectionIssue, RejectedRequest
from .dispatch import automatic_tools, invoke
from .tool_config import AGENT_CONTROL_DEFINITIONS
from .tools import mcp_config, tool_output


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def offer(session, settings, event=None, token=''):
    """从同一套 MCP 定义派生本轮清单。仅传工具描述，不传项目目录、子任务模板或工具凭据给模型。"""
    owner = session.identity_task_id == 'secretary'
    bridge = dict(session.agent_bridge, token=token)
    server = mcp_config(settings['mcpServers'], settings.get('_agentTools', []),
                        bridge, secretary=owner)['secretary_events']
    env = server['env']
    definitions = json.loads(env['CYBER_SECRETARY_TOOLS'])
    outputs = getattr(getattr(session, 'engine', None), 'output_types', None)
    if isinstance(outputs, tuple):
        definitions = [d for d in definitions if tool_output(d['name']) in outputs]
    if owner and event:
        if restricted(event['type']):
            grants = {name for sub in session.config.journal.matched(event['id']) for name in sub.get('tools', [])}
            definitions = [d for d in definitions if d['name'] == 'get_event_definition'
                           or d.get('local') and d['name'] in grants]
        else:
            definitions = [d for d in definitions if not d.get('ownerOnly')]
    env['CYBER_SECRETARY_TOOLS'] = encoded(definitions)
    return definitions, server


class ToolTurn:
    def __init__(self, session, job, settings, cancel):
        self.session, self.agents = session, session.agents
        self.cancel, self.turn_id = cancel, session.turn_id
        self.caller = session.identity_task_id
        self.job = job['id']
        self.event = json.loads(job['event'])
        self.settings = settings
        self.deadline = time.monotonic() + settings['timeoutSeconds']
        if self.caller == 'secretary':
            settings['mcpServers']['events']['_autoApproved'] = automatic_tools(self.agents.config, self.event, session)
        self.token = secrets.token_urlsafe(32)
        self.definitions, self.server = offer(session, settings, self.event, self.token)
        self.tools = {d['name']: d for d in self.definitions}
        self.controls = {t['name'] for t in AGENT_CONTROL_DEFINITIONS} | {'report_to_caller'}
        self.delegates = {t['name'] for t in settings.get('_agentTools', []) if t['enabled']}
        self.started = self.closed = False
        self.disconnected = threading.Event()
        self.checked = self.caller != 'secretary'
        self.issued = {}
        self.requests = {}
        self.steps = []
        self.gate = threading.RLock()

    def __enter__(self):
        with self.agents.bridge_lock:
            self.agents.turn_bridges[self.token] = self
        return self

    def __exit__(self, *_):
        with self.agents.bridge_lock:
            self.agents.turn_bridges.pop(self.token, None)
        # 若 CLI 在工具运行中退出，仍要等本次执行离开分发器，才能让下一轮成为 active。
        with self.gate:
            self.closed = True
            self.issued.clear()
        with self.session.lock:
            self.session.requests.clear()

    @property
    def workspace_enabled(self):
        return self.agents.config.secretary_enabled

    def check_submission(self, *, follow_up=False):
        """队列写锁释放后再核对事件授权。仅首个请求可判定本轮尚未提交。"""
        try:
            self.session.check_event(self.event)
        except Exception:
            issue = ConnectionIssue if follow_up else RejectedRequest
            raise issue('restricted') from None

    def guard(self):
        if (not self.started or self.closed or self.disconnected.is_set() or self.session.turn_id != self.turn_id
                or self.session.stopping.is_set() or self.cancel.is_set()
                or time.monotonic() >= self.deadline):
            raise PermissionError('本轮工具请求已结束')
        if not self.workspace_enabled:
            raise PermissionError('秘书已停用，本次操作未执行')

    def automatic(self, name):
        definition = self.tools[name]
        if name == 'get_event_definition' or name in self.controls or definition.get('ownerOnly'):
            return True
        mode = self.server.get('tools', {}).get(name, {}).get('approval_mode')
        if definition.get('allowSubscriptionApproval'):
            return mode == 'approve'
        if definition.get('local') and definition.get('readOnlyHint') is True:
            return True
        if mode == 'approve':
            # 自动站内信、受限通知和原消息回复仍须在 invoke 核对快照、当前授权和真实目标。
            return True
        if name in self.delegates and self.caller == 'secretary':
            return self.delegate_grant(name)
        return False

    def delegate_grant(self, name):
        config = self.agents.config
        from .roles import role_config, role_of
        live = role_config(config.read(), role_of(self.session))['subscriptions']
        return any(s in live and name in s.get('tools', []) for s in config.journal.matched(self.job))

    def confirm(self, name, args):
        """CLI 的 allow_once 只允许转交给工具桥。人工审批凭据不跨轮、不跨参数。"""
        self.guard()
        if not isinstance(args, dict) or name not in self.tools:
            return False
        if name == 'get_event_definition' and self.caller == 'secretary' and args != {'type': self.event['type']}:
            return False
        if not self.checked and name != 'get_event_definition':
            return False
        automatic = self.automatic(name)
        if not automatic:
            ident = secrets.token_hex(20)
            signal = threading.Event()
            params = dict(threadId=self.session.thread_id, turnId=self.turn_id,
                          _meta=dict(tool_name=name, tool_params=deepcopy(args),
                                     tool_description=self.tools[name]['description']))
            with self.session.lock:
                self.requests[ident] = [signal, False]
                self.session.requests[ident] = dict(method='workspace/toolApproval', params=params)
            try:
                while not signal.wait(.1):
                    if self.cancel.is_set():
                        # 先拒绝未决权限，再等 CLI 的取消回执，进程退出仍归结果未知。
                        return False
                    self.guard()
                if not self.requests[ident][1]:
                    self.record(name, 'declined')
                    return False
            finally:
                with self.session.lock:
                    self.session.requests.pop(ident, None)
                    self.requests.pop(ident, None)
        with self.gate:
            self.guard()
            self.issued.setdefault((name, encoded(args)), []).append(automatic)
        return True

    def respond(self, ident, response):
        with self.session.lock:
            self.guard()
            request = self.session.requests.get(ident)
            if not request or ident not in self.requests or not isinstance(response, dict):
                raise ValueError('该工具请求已结束')
            expected = dict(threadId=self.session.thread_id, turnId=self.turn_id,
                            tool=request['params']['_meta']['tool_name'])
            if response not in (dict(expected, decision='accept'), dict(expected, decision='decline')):
                raise ValueError('只能核对本会话、本轮的单次请求')
            self.session.requests.pop(ident)
            result = self.requests[ident]
            result[1] = response['decision'] == 'accept'
            result[0].set()

    def record(self, name, status, result=None):
        # 仅记真实调用状态和简短凭据，不保存工具参数、图片、目录、令牌或完整模型上下文。
        step = dict(type='mcpToolCall', server='secretary_events', tool=name, status=status,
                    id=secrets.token_hex(12))
        if isinstance(result, dict):
            step['result'] = {k: result[k] for k in ('status', 'id', 'taskId', 'reportId', 'letterId', 'messageId', 'revision')
                              if isinstance(result.get(k), (str, int)) and len(str(result[k])) <= 160}
        self.steps.append(step)
        self.persist()

    def persist(self):
        with self.session.db() as db:
            db.execute("UPDATE jobs SET timeline=? WHERE id=? AND turn_id=? AND status='running'",
                       (encoded(self.steps), self.job, self.turn_id))

    def invoke(self, name, args):
        with self.gate:
            self.guard()
            if not isinstance(name, str) or not isinstance(args, dict) or name not in self.tools:
                raise PermissionError('本轮未提供该工具')
            approvals = self.issued.get((name, encoded(args)))
            if not approvals:
                raise PermissionError('缺少当前参数对应的单次许可')
            automatic = approvals.pop(0)
            try:
                if automatic and name in self.delegates and not self.delegate_grant(name):
                    raise PermissionError('原委派授权已变化')
                result = invoke(self.agents.config, self.agents, self.agents.secretary,
                                self.session.messenger, self.caller, name, args)
            except Exception:
                self.record(name, 'failed')
                raise
            if name == 'get_event_definition':
                self.checked = True
            self.record(name, 'completed', result)
            return result

    def finish(self, answer):
        with self.gate:
            if not self.checked or any(self.issued.values()):
                raise ConnectionIssue('tools')
            self.steps.append(dict(type='agentMessage', text=answer))
            self.persist()
