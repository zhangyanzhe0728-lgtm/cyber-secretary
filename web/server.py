"""仅为事件源和订阅配置提供本地页面及接口。"""

from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import subprocess
import secrets
import socket
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from configuration import ConfigurationConflict
from sessions.dispatch import approval_current
from sessions.codex import CONFIG_FIELDS
from sessions.text_session import LocalSession
from sessions.config import session_defaults
from sessions.instructions import instruction_bundle
from sessions.tools import TOOL_DEFINITIONS
from sessions.tool_config import AGENT_CONTROL_DEFINITIONS, REPORT_TOOL_DEFINITION, agent_definition, validate_agent_tools
from sessions.transparency import RUNTIME_RULES, LOCAL_RULES
from events.catalog import event_types
from web.workspace import workspace
from web.receipts import OriginalSecretary
from sessions.dispatch import invoke
from events.impl.dingtalk import DingTalkAccount
from integrations import workflows
from integrations.dingtalk import account_nicknames, list_conversations, list_members

STATIC = Path(__file__).parent / 'static'
POST_LIMIT = 1 << 20
CONFIG_LIMIT = 8 << 20
CONFIG_EDIT_BYTES = 128 << 10


def check_retry(session, action):
    """失败前可能已失去登录。握手不持有投递锁，更新队列仍须匹配原轮次。"""
    if action != 'retry' or not isinstance(session, LocalSession):
        return
    access = getattr(session, 'account_access', session.first_use)
    state = access.handle({'action': 'status'})
    if state['phase'] != 'ready':
        state = access.check_now()
    if state['phase'] != 'ready' or state.get('quota') == 'limited':
        raise ValueError('请先连接原助手，再重试')


def review_session(agents, secretary, document):
    """核对原助手和本次接管。过期的审批不能唤醒旧任务或触发重新接管。"""
    task = agents.task(document['taskId'])
    chats = getattr(secretary, 'conversations', None)
    if chats:
        current = chats.current(document.get('selection'))
        if (agents.for_task(task).secretary is not current or type(document.get('cycle')) is not int
                or task['cycle'] != document['cycle']):
            raise ConfigurationConflict('待处理事项已变化，请回到原助手重新核对')
    session = agents.sessions.get(task['id'])
    if task['completion'] or not session or session.task_cycle != task['cycle']:
        raise ConfigurationConflict('该事项已结束或正在恢复，请刷新核对')
    return session


def review_state(config, session, state):
    if state.get('requests'):
        state['requests'] = [r if approval_current(config, session, r) else dict(r, revoked=True)
                             for r in state['requests']]
    return state


@contextmanager
def approval_guard(config, session, request):
    # 只在本机核实并消费这一份请求时持配置锁。向 CLI 传输答复时不阻塞工具回调。
    with config.lock:
        if not approval_current(config, session, request):
            raise PermissionError('当前工具或订阅授权已变化，请拒绝本次操作并重新核对')
        yield


def respond(config, session, document):
    response = document['response']
    with session.lock:
        request = getattr(session, 'requests', {}).get(str(document['id']))
        if not request:
            raise ValueError('该请求已结束，请刷新页面')
        accepting = isinstance(response, dict) and response.get('decision')=='accept'
        guard = approval_guard(config, session, request) if accepting else None
        session.respond(document['id'], response, guard=guard)


@contextmanager
def locked_task(agents, secretary, document):
    # 操作的最终检查与切换助手、确认完成和重新接管互斥。
    chats = getattr(secretary, 'conversations', None)
    with agents.lock, (chats.lock if chats else nullcontext()):
        session = review_session(agents, secretary, document)
        with session.lock:
            yield session


@contextmanager
def task_resolution(agents, secretary, session, document):
    # 握手和远程查询在锁外。先占用原会话，再核对授权，避免等待队列写锁时已撤权。
    with locked_task(agents, secretary, document) as current, agents.config.lock:
        if current is not session:
            raise ConfigurationConflict('该轮次已变化，请回到原助手核对')
        task = agents.task(document['taskId'])
        manager = agents.for_task(task)
        manager.check_resolution(task, session, document['jobId'], retry=document['action']=='retry')
        yield


@contextmanager
def original_resolution(config, chats, target, document):
    with (chats.lock if chats else nullcontext()), target.lock:
        if chats and chats.current(document.get('selection')) is not target:
            raise ConfigurationConflict('请回到原助手核对')
        if document['action']=='retry':
            ident = document['id']
            config.journal.check_delivery(ident)
            with config.mailbox.guard_retry(ident):
                yield
        else:
            yield


class WorkspaceServer(ThreadingHTTPServer):
    # 页面首次加载会并发请求脚本、样式和状态，避免本机默认的 5 个待接连接被占满。
    request_queue_size = 64
    # Windows 的 SO_REUSEADDR 允许第二个工作台同时绑定正在使用的端口。
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def server_close(self):
        portal = getattr(self.RequestHandlerClass, 'voice_portal', None)
        if portal:
            portal.close()
        super().server_close()

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(config, runtime, port=8876, secretary=None, agents=None, agent_token='', messenger=None):
    handler = workspace_handler(config, runtime, secretary, agents, agent_token, messenger)
    return WorkspaceServer(('127.0.0.1', port), handler)


def workspace_handler(config, runtime, secretary=None, agents=None, agent_token='', messenger=None, *, maintenance=None):
    instance_id = maintenance.instance if maintenance else secrets.token_hex(16)
    original, managers = secretary, agents
    hub = getattr(original, 'conversations', None)
    if hub and not getattr(config, 'voice', None):
        from web.phone import VoicePortal
        config.voice = VoicePortal(config, hub, maintenance)
    if runtime and hasattr(config, 'setup'):
        config.setup.applied_revision = lambda: runtime.applied_revision

    class Handler(BaseHTTPRequestHandler):
        def handle_one_request(self):
            from sessions.conversations import browser_tab
            token = browser_tab.set(None)
            try:
                return super().handle_one_request()
            finally:
                browser_tab.reset(token)

        def workspace_context(self, path):
            if path == '/api/agent-tools/call':
                # 助手调用只由服务签发的会话凭据绑定。浏览器选项不能控制工具身份。
                return original, managers
            if self.headers.get('Authorization'):
                raise PermissionError('工具凭据不可用于工作台操作')
            tab = self.headers.get('X-Secretary-Tab')
            if tab is not None:
                from sessions.conversations import browser_tab
                if not re.fullmatch(r'[a-f0-9]{32}', tab):
                    raise ValueError('会话页面标识无效，请刷新工作台')
                browser_tab.set(tab)
            role = self.headers.get('X-Secretary-Role', 'default')
            if role == 'default':
                return original, managers
            if not hub:
                raise ValueError('该秘书不可用')
            primary = hub.for_role(role).primary
            return primary, managers.for_secretary(primary) if managers else None

        def log_message(self, *_):
            pass

        def reply(self, value, status=200, mime='application/json; charset=utf-8'):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Workspace-Instance', instance_id)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
            try:
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                # 页面刷新可能取消轮询。断开的连接上不能再次发送错误响应。
                self.close_connection = True

        def guard(self, write=False):
            hosts = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
            if self.headers.get('Host') not in hosts:
                raise PermissionError('只允许本机访问')
            if write:
                marker = self.headers.get('X-Event-Config')
                if (marker not in ('1', '2') or marker == '2' and self.headers.get('X-Workspace-Instance') != instance_id
                        or self.headers.get_content_type() != 'application/json'):
                    raise PermissionError('需要配置页面的 JSON 请求头')
                if self.headers.get('Origin') not in (None, *('http://' + host for host in hosts)):
                    raise PermissionError('拒绝跨站写入')

        def do_GET(self):
            try:
                self.guard()
                path = urlparse(self.path).path
                secretary, agents = self.workspace_context(path)
                if path == '/api/version':
                    from desktop import VERSION
                    current = hub and self.headers.get('X-Workspace-Instance') == instance_id
                    return self.reply(maintenance.status(secretary.role_id if current else None) if maintenance else
                                      dict(desktop=False, version=VERSION, instance=instance_id))
                if (self.headers.get('X-Workspace-Instance', instance_id) != instance_id
                        or path.startswith('/api/') and self.headers.get('Sec-Fetch-Mode') in ('cors', 'same-origin')
                        and not self.headers.get('X-Workspace-Instance')):
                    raise PermissionError('工作台已重启，请刷新页面再继续。')
                if maintenance and maintenance.paused:
                    if path == '/api/dingtalk/account-nicknames':
                        return self.reply({})
                    if path == '/api/secretary/options':
                        return self.reply(dict(account=None, models=[]))
                    if path.startswith('/api/dingtalk/'):
                        raise PermissionError('请先核对并恢复工作台。')
                if path == '/api/starter':
                    return self.reply({'configPath': str(config.path), 'format': 1})
                if path == '/api/config':
                    return self.reply(config.read())
                if path == '/api/status':
                    status = runtime.snapshot()
                    if maintenance and maintenance.paused:
                        status['paused'] = True
                        for source in config.read()['sources']:
                            entry = status['sources'].setdefault(source['id'], {})
                            entry.update(state='paused', error='')
                    return self.reply(status)
                if path == '/api/event-types':
                    return self.reply(event_types())
                if path == '/api/workflow-examples':
                    return self.reply(workflows.examples())
                if path == '/api/secretary/config-fields':
                    return self.reply(CONFIG_FIELDS)
                if path == '/api/session-settings':
                    return self.reply({'defaults': session_defaults(), 'fields': CONFIG_FIELDS, 'rules': RUNTIME_RULES, 'localRules': LOCAL_RULES})
                if path == '/api/session-runtime' and secretary:
                    query = parse_qs(urlparse(self.path).query)
                    task_id, job_id = query.get('taskId', [None])[0], query.get('jobId', [None])[0]
                    if task_id and agents:
                        if hub and agents.role_for_task(agents.task(task_id)) != secretary.role_id:
                            raise PermissionError('请回到原秘书查看任务')
                        return self.reply(agents.runtime_details(task_id, job_id))
                    chats = getattr(secretary, 'conversations', None)
                    session = secretary
                    if chats:
                        session = chats.for_job(job_id) if job_id else chats.session(query.get('provider', [chats.key])[0])
                    return self.reply(session.runtime_details(job_id))
                if path == '/api/secretary/tools':
                    return self.reply(TOOL_DEFINITIONS + AGENT_CONTROL_DEFINITIONS + [REPORT_TOOL_DEFINITION])
                if path == '/api/agent-tasks' and agents:
                    query = parse_qs(urlparse(self.path).query)
                    chats = getattr(secretary, 'conversations', None)
                    open_only = query.get('open')==['1']
                    if chats and 'selection' in query:
                        # 切换助手时旧页面的晚到轮询可以丢弃，不能读到新会话的请求。
                        selected = query['selection'][0]
                        if selected != chats.selection:
                            return self.reply({'stale': True})
                        provider = selected.split(':', 1)[0]
                        tasks = agents.list(open_only=open_only, provider=provider)
                        return self.reply(tasks if selected==chats.selection else {'stale': True})
                    return self.reply(agents.list(open_only=open_only))
                if path == '/api/secretary/tools-status' and secretary:
                    chats = getattr(secretary, 'conversations', None)
                    return self.reply((chats.processor() if chats else secretary).tool_status())
                if path == '/api/secretary/status' and secretary:
                    # 向导应核对所有具备执行能力的队列，不因切换而忽略积压。
                    if (hasattr(secretary, 'conversations') and
                            parse_qs(urlparse(self.path).query).get('scope') == ['conversation']):
                        chats = secretary.conversations
                        state = chats.snapshot()
                        if hub and not (maintenance and maintenance.paused):
                            state['phoneDrafts'] = config.voice.draft_count(chats.role_id)
                        session = chats.sessions.get(state['conversation']['provider'], chats.primary)
                        return self.reply(review_state(config, session, state))
                    chats = getattr(secretary, 'conversations', None)
                    processor = chats.processor() if chats else secretary
                    state = processor.snapshot()
                    if chats:
                        state.update(counts=chats.backlog(), automationProvider=processor.provider,
                                     initialProcessor=chats.initial_processor())
                    if hasattr(config, 'setup'):
                        state['setupReview'] = config.setup.visible(processor)
                    return self.reply(review_state(config, processor, state))
                if path == '/api/secretary/history' and secretary:
                    query = parse_qs(urlparse(self.path).query)
                    before = int(query['before'][0]) if 'before' in query else None
                    after = int(query['after'][0]) if 'after' in query else None
                    session = secretary.conversations.processor() if hasattr(secretary, 'conversations') else secretary
                    if hasattr(secretary, 'conversations'):
                        with config.journal.lock:
                            chats = secretary.conversations
                            selection = query.get('selection', [chats.selection])[0]
                            if 'provider' in query:
                                chats.check_selection(selection)
                                session = chats.session(query['provider'][0])
                            elif 'selection' in query:
                                session = chats.current(selection)
                    watch = [int(item) for item in query['watch'][0].split(',')] if 'watch' in query else None
                    page = session.history(before, after, watch)
                    failed = [job for job in page['items'] if job['status']=='failed']
                    if failed:
                        old = config.mailbox.superseded([job['id'] for job in failed])
                        with config.journal.db() as db:
                            for job in failed:
                                job['superseded'] = job['id'] in old
                                job['unknownReceipt'] = config.journal.uncertain_receipt(db, job['id'])
                    return self.reply(page)
                if path == '/api/secretary/options' and secretary:
                    chats = getattr(secretary, 'conversations', None)
                    if chats and not chats.providers[chats.primary_key].installed():
                        return self.reply(dict(account=None, models=[]))
                    return self.reply(secretary.options())
                if path == '/api/dingtalk/account-nicknames':
                    if not config.read()['dingtalk']['accounts']:
                        return self.reply({})
                    names = account_nicknames()
                    return self.reply({item['profile']: names[item['profile']]
                                       for item in config.read()['dingtalk']['accounts'] if item['profile'] in names})
                if path in ('/api/dingtalk/conversations', '/api/dingtalk/members'):
                    query = parse_qs(urlparse(self.path).query)
                    account_id = query.get('accountId', [''])[0]
                    keyword = query.get('q', [''])[0].strip()
                    page = int(query.get('page', ['1'])[0])
                    if len(keyword) > 128:
                        raise ValueError('查询关键词不能超过 128 个字符')
                    account = next((item for item in config.read()['dingtalk']['accounts'] if item['id'] == account_id), None)
                    if account is None:
                        raise ValueError('请选择有效账号')
                    if path == '/api/dingtalk/members':
                        conversation_id = query.get('conversationId', [''])[0].strip()
                        if not conversation_id or len(conversation_id) > 256:
                            raise ValueError('请选择有效群聊')
                        return self.reply(list_members(DingTalkAccount(**account), conversation_id))
                    return self.reply(list_conversations(DingTalkAccount(**account), keyword, page))
                files = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
                         '/secretary.js': ('secretary.js', 'text/javascript'), '/tools.js': ('tools.js', 'text/javascript'),
                         '/connections.js': ('connections.js', 'text/javascript'),
                         '/manual.js': ('manual.js', 'text/javascript'),
                         '/session-settings.js': ('session-settings.js', 'text/javascript'),
                         '/runtime.js': ('runtime.js', 'text/javascript'),
                         '/delivery.js': ('delivery.js', 'text/javascript'),
                         '/style.css': ('style.css', 'text/css')}
                for name in ('workspace.js','business.js','activity.js','workspace.css','inbox.css','attention.js','inbox.js','reports.js','connectors.js','choices.js','setup.js','setup.css','setup-guide.js','setup-guide.css','first-use.js','first-use.css','model-api.js','model-api.css','schedule.js','schedule.css','workflows.js','workflows.css','examples.js','examples.css'):
                    files['/'+name]=(name, 'text/css' if name.endswith('.css') else 'text/javascript')
                files['/version.css'] = ('version.css', 'text/css')
                files['/team.css'] = ('team.css', 'text/css')
                files['/team.js'] = ('team.js', 'text/javascript')
                for name in ('speech.js', 'dictation.js', 'phone.js', 'dictation.css', 'phone.css'):
                    files['/'+name] = (name, 'text/css' if name.endswith('.css') else 'text/javascript')
                files['/version.js'] = ('version.js', 'text/javascript')
                if path in files:
                    filename, mime = files[path]
                    content = (STATIC / filename).read_bytes()
                    if path == '/':
                        meta = f'<meta name="workspace-instance" content="{instance_id}">'
                        content = content.replace(b'<head>', b'<head>' + meta.encode(), 1)
                    return self.reply(content, mime=mime + '; charset=utf-8')
                self.reply({'error': 'Not found'}, 404)
            except ConfigurationConflict as exc:
                self.reply({'error': str(exc)}, 409)
            except PermissionError as exc:
                self.reply({'error': str(exc)}, 403)
            except (ValueError, TypeError, KeyError) as exc:
                self.reply({'error': str(exc)}, 400)
            except sqlite3.Error:
                self.reply({'error': '工作台记录暂时无法读取，请稍后重试。'}, 503)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                self.reply({'error': f'会话查询失败：{exc}'}, 502)

        def do_POST(self):
            admitted = False
            try:
                # 在解析或处理前读完有上限的正文。Windows 关闭未读完的套接字会让客户端丢失 403。
                path = urlparse(self.path).path
                length = int(self.headers.get('Content-Length', 0))
                if path == '/api/config' and length > POST_LIMIT:
                    # 逐项确认会使配置长大。只有整份回写可按已保存的 UTF-8 文件大小留出编辑余量。
                    if length > CONFIG_LIMIT or length > config.path.stat().st_size + CONFIG_EDIT_BYTES:
                        raise ValueError('配置正文过大，请精简配置或分批修改')
                elif not 0 < length <= POST_LIMIT:
                    raise ValueError('配置正文需在 1 字节至 1 MB 之间')
                body = self.rfile.read(length)
                self.guard(write=True)
                secretary, agents = self.workspace_context(path)
                if path not in ('/api/phone','/api/transcribe','/api/version','/api/workspace','/api/config','/api/model-api', '/api/secretary/first-use', '/api/secretary/respond', '/api/secretary/resolve',
                                '/api/agent-tools/call', '/api/agent-tools/definition', '/api/agent-tasks/respond', '/api/agent-tasks/resolve', '/api/secretary/rebuild', '/api/session-instructions/preview'):
                    return self.reply({'error': 'Not found'}, 404)
                document = json.loads(body)
                if not isinstance(document, dict):
                    raise ValueError('请求正文必须为对象')
                if (path in ('/api/phone','/api/transcribe','/api/version','/api/model-api','/api/secretary/first-use','/api/secretary/respond','/api/agent-tasks/respond','/api/agent-tasks/resolve') or (path == '/api/workspace'
                        and document.get('op') in ('team', 'inbox', 'deliveryCheck', 'acknowledgeDelivery', 'connections', 'ownerMessage', 'ownerReceipt', 'manualReceipt', 'steerTurn', 'setupDecision', 'setupConnection', 'confirmTask', 'reopenTask', 'stop'))):
                    if (self.headers.get('Origin') != 'http://' + self.headers.get('Host', '')
                            or self.headers.get('Sec-Fetch-Site') != 'same-origin'):
                        raise PermissionError('仅允许从本机工作台提交')
                instance = self.headers.get('X-Workspace-Instance')
                # 源码服务也可能复用安装版的端口。保留无浏览器上下文的本机配置命令。
                if not maintenance and (instance is not None or self.headers.get('Sec-Fetch-Mode')) and instance != instance_id:
                    raise PermissionError('工作台已重启，请刷新页面再继续。')
                if path == '/api/version':
                    if not maintenance:
                        return self.reply({'error': '请使用安装版管理版本。'}, 404)
                    return self.reply(maintenance.handle(document, instance))
                if maintenance:
                    maintenance.admit(path, document, instance)
                    admitted = True
                if path in ('/api/phone', '/api/transcribe'):
                    if instance != instance_id or not hub:
                        raise PermissionError('请在当前工作台重新打开语音设置')
                    if path == '/api/transcribe':
                        from web import transcribe
                        return self.reply(transcribe.handle(document))
                    return self.reply(config.voice.desktop(secretary.role_id, document))
                if path == '/api/model-api':
                    chats = getattr(secretary, 'conversations', None)
                    if not chats:
                        return self.reply({'error': '秘书服务未启动'}, 503)
                    try:
                        result = chats.models.handle(document)
                    except (ConfigurationConflict, ValueError) as exc:
                        return self.reply({'error': str(exc)}, 409 if isinstance(exc, ConfigurationConflict) else 400)
                    except Exception as exc:
                        from sessions.agent_cli import ConnectionIssue
                        error = str(exc) if isinstance(exc, ConnectionIssue) else '连接操作未完成，请在工作台核对原连接'
                        return self.reply({'error': error}, 502)
                    return self.reply(result)
                if path == '/api/secretary/first-use':
                    if not secretary:
                        return self.reply({'error': '秘书服务未启动'}, 503)
                    if 'provider' in document:
                        chats = getattr(secretary, 'conversations', None)
                        key = document.pop('provider')
                        if not chats or not isinstance(key, str) or key not in chats.providers:
                            raise ValueError('未知的会话助手')
                        return self.reply(chats.session(key).first_use.handle(document))
                    return self.reply(secretary.first_use.handle(document))
                if path == '/api/workspace':
                    return self.reply(workspace(document,config,secretary,agents,messenger))
                if path == '/api/agent-tools/definition':
                    validate_agent_tools([document], check_references=False)
                    return self.reply(agent_definition(document))
                if path == '/api/session-instructions/preview':
                    kind, fields = document.get('kind'), document.get('fields')
                    if kind not in ('secretary', 'agent') or not isinstance(fields, dict) or set(fields) - {'developerInstructions', 'eventInstructions', 'baseInstructions'}:
                        raise ValueError('指令预览参数无效')
                    if any(not isinstance(value, str) or len(value) > 100000 for value in fields.values()):
                        raise ValueError('指令需为不超过 100000 字符的文本')
                    context = None
                    chats = getattr(secretary, 'conversations', None)
                    owner = (chats.session(document['provider']) if chats and document.get('provider')
                             else chats.processor() if chats else secretary)
                    thread_id = owner.thread_id if kind == 'secretary' and owner else None
                    task_id = 'secretary' if kind == 'secretary' else '{{taskId}}'
                    if kind == 'agent':
                        context = {'taskId': task_id, 'callerTaskId': '{{callerTaskId}}',
                                   'callerThreadId': '{{callerThreadId}}', 'callerJobId': '{{callerJobId}}'}
                        fields = {**fields, 'eventInstructions': ''}
                    return self.reply(instruction_bundle(fields, thread_id or '{{threadId}}', task_id, context))
                if path == '/api/secretary/rebuild' and secretary:
                    from sessions.task_lifecycle import has_open_children
                    if agents:
                        with agents.lock:
                            if has_open_children(agents.for_secretary(secretary),'secretary',secretary.thread_id):
                                raise ValueError('还有未确认完成的事项，请在「事项」中核对并结束后再重建秘书会话')
                            accepted = secretary.request_rebuild(document.get('threadId'))
                    else:
                        accepted = secretary.request_rebuild(document.get('threadId'))
                    return self.reply(accepted)
                if path == '/api/agent-tools/call' and agents:
                    authorization = self.headers.get('Authorization', '')
                    token = authorization.removeprefix('Bearer ')
                    child = next((h.primary for h in hub.roles.values() if h is not hub
                                  and h.primary.agent_bridge.get('token') and authorization.startswith('Bearer ')
                                  and secrets.compare_digest(token, h.primary.agent_bridge['token'])), None) if hub else None
                    if agent_token and secrets.compare_digest(authorization, 'Bearer ' + agent_token):
                        caller_id = 'secretary'
                    elif child:
                        secretary, agents, caller_id = child, managers.for_secretary(child), 'secretary'
                    else:
                        if token and authorization.startswith('Bearer ') and hasattr(agents, 'turn_bridges'):
                            with agents.bridge_lock:
                                turn = agents.turn_bridges.get(token)
                            if turn:
                                return self.reply(turn.invoke(document['name'], document['arguments']))
                        caller_id = agents.caller_for_token(token)
                        if hub:
                            agents = agents.for_task(agents.task(caller_id))
                            secretary = agents.secretary
                    return self.reply(invoke(config, agents, secretary, messenger, caller_id,
                                             document['name'], document['arguments']))
                if path == '/api/agent-tasks/respond' and agents:
                    with locked_task(agents, secretary, document) as session:
                        request = session.requests.get(str(document['requestId']))
                        if not request:
                            raise ValueError('该请求已结束')
                        if request['method'] == 'item/tool/requestUserInput':
                            agents.answer_question(session, document['requestId'], document.get('answers'))
                        elif request['method'] in ('mcpServer/elicitation/request', 'workspace/toolApproval'):
                            respond(config, session, {'id':document['requestId'], 'response':document.get('response')})
                        elif request['method'] in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
                                                   'item/permissions/requestApproval'):
                            if document.get('decision') not in ('accept', 'decline'):
                                raise ValueError('审批选项无效')
                            accepting = document['decision'] == 'accept'
                            guard = approval_guard(config, session, request) if accepting else None
                            response = {'decision': document['decision']}
                            if request['method'] == 'item/permissions/requestApproval':
                                response = {'permissions': request['params']['permissions'] if accepting else {}, 'scope':'turn'}
                            session.respond(document['requestId'], response, guard=guard)
                        else:
                            raise ValueError('此请求类型暂不支持页面处理，请查看原会话')
                    return self.reply({'ok': True})
                if path == '/api/agent-tasks/resolve' and agents:
                    session = review_session(agents, secretary, document)
                    guard = task_resolution(agents, secretary, session, document)
                    action, status = document['action'], document['status']
                    if status not in ('failed', 'uncertain'):
                        raise ValueError('请核对要处理的事项结果')
                    if isinstance(session, LocalSession):
                        turn = document.get('turnId')
                        if not isinstance(turn, str) or not turn:
                            raise ValueError('缺少原轮次，请刷新事项')
                        check_retry(session, action)
                        session.resolve_job(document['jobId'], action, turn, status, guard=guard)
                    else:
                        if type(document.get('queueVersion')) is not int:
                            raise ValueError('缺少排队版本，请刷新事项')
                        session.resolve_job(document['jobId'], action, expected=(status, document['queueVersion']), guard=guard)
                    return self.reply({'ok': True})
                if path == '/api/secretary/respond' and secretary:
                    chats = getattr(secretary, 'conversations', None)
                    if chats:
                        with chats.lock:
                            session = chats.current(document.get('selection', chats.primary_key))
                            respond(config, session, document)
                    else:
                        respond(config, secretary, document)
                    return self.reply({'ok': True})
                if path == '/api/secretary/resolve' and secretary:
                    chats = getattr(secretary, 'conversations', None)
                    target = chats.for_job(document['id']) if chats else secretary
                    guard = original_resolution(config, chats, target, document)
                    if target is not secretary:
                        if (self.headers.get('Origin') != 'http://' + self.headers.get('Host', '')
                                or self.headers.get('Sec-Fetch-Site') != 'same-origin'):
                            raise PermissionError('仅允许从本机工作台提交')
                        with chats.lock:
                            if chats.current(document.get('selection')) is not target:
                                raise ConfigurationConflict('请先返回原会话')
                            if (set(document) != {'id','action','selection','status','turnId'}
                                    or document['status'] not in ('failed','uncertain')
                                    or not isinstance(document['turnId'], str) or not document['turnId']):
                                raise ValueError('请核对要处理的轮次和当前结果')
                        check_retry(target, document['action'])
                        target.resolve_job(document['id'], document['action'], document['turnId'], document['status'], guard=guard)
                    elif chats:
                        with chats.lock:
                            if chats.current(document.get('selection')) is not target:
                                raise ConfigurationConflict('请先返回原会话')
                            if (set(document) != {'id','action','selection','status','queueVersion'}
                                    or type(document['queueVersion']) is not int):
                                raise ValueError('请核对要处理的消息和当前结果')
                        # 原生会话可能需要查询未知轮次，等待时不占用投递锁。
                        target.resolve_job(document['id'], document['action'],
                                           expected=(document['status'], document['queueVersion']), guard=guard)
                    else:
                        target.resolve_job(document['id'], document['action'], guard=guard)
                    return self.reply({'ok': True})
                if hasattr(secretary, 'conversations'):
                    chats = secretary.conversations.root
                    current = config.read()
                    if current.get('automationProvider') != document.get('automationProvider'):
                        if 'automationProvider' not in document:
                            raise ConfigurationConflict('请保留已选择的自动任务助手')
                        processor = chats.session(document['automationProvider'])
                        if chats.providers[processor.provider].text_only:
                            raise ConfigurationConflict('请选择能执行自动任务的助手')
                        if current.get('automationProvider') or processor is not chats.primary:
                            state = processor.first_use.handle({'action': 'status'})
                            # 命令行可在从未打开页面的实例中启用已登录的工具助手。
                            if state['phase'] == 'idle' and isinstance(processor, LocalSession):
                                state = processor.first_use.check_now()
                            if (state['phase'] not in ('chatgpt', 'apiKey', 'provider', 'ready')
                                    or state.get('quota') == 'limited'):
                                raise ConfigurationConflict('请先连接所选的自动任务助手')
                return self.reply(config.save(document))
            except ConfigurationConflict as exc:
                self.reply({'error': str(exc)}, 409)
            except OriginalSecretary as exc:
                self.reply({'error': str(exc), 'originalRole': exc.role_id}, 403)
            except PermissionError as exc:
                self.reply({'error': str(exc)}, 403)
            except (ValueError, TypeError, KeyError) as exc:
                self.reply({'error': str(exc)}, 400)
            except sqlite3.Error:
                self.reply({'error': '本机数据读写失败，请刷新核对原记录后使用相同标识重试'}, 503)
            except OSError:
                self.reply({'error': '文件操作失败，请刷新核对'}, 500)
            except (RuntimeError, TimeoutError) as exc:
                self.reply({'error': str(exc)}, 502)
            finally:
                if admitted:
                    maintenance.leave()

    Handler.voice_portal = getattr(config, 'voice', None)
    return Handler
