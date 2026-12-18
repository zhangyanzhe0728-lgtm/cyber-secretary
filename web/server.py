"""仅为事件源和订阅配置提供本地页面及接口。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import secrets
import socket
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from configuration import ConfigurationConflict
from sessions.codex import CONFIG_FIELDS
from sessions.config import session_defaults
from sessions.instructions import instruction_bundle
from sessions.tools import TOOL_DEFINITIONS
from sessions.tool_config import AGENT_CONTROL_DEFINITIONS, REPORT_TOOL_DEFINITION, agent_definition, validate_agent_tools
from sessions.transparency import RUNTIME_RULES
from events.catalog import event_types
from web.workspace import workspace
from sessions.dispatch import invoke
from events.impl.dingtalk import DingTalkAccount
from integrations.dingtalk import account_nicknames, list_conversations, list_members

STATIC = Path(__file__).parent / 'static'


class WorkspaceServer(ThreadingHTTPServer):
    # 页面首次加载会并发请求脚本、样式和状态，避免本机默认的 5 个待接连接被占满。
    request_queue_size = 64
    # Windows 的 SO_REUSEADDR 允许第二个工作台同时绑定正在使用的端口。
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(config, runtime, port=8876, secretary=None, agents=None, agent_token='', messenger=None):
    handler = workspace_handler(config, runtime, secretary, agents, agent_token, messenger)
    return WorkspaceServer(('127.0.0.1', port), handler)


def workspace_handler(config, runtime, secretary=None, agents=None, agent_token='', messenger=None):
    if runtime and hasattr(config, 'setup'):
        config.setup.applied_revision = lambda: runtime.applied_revision

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, value, status=200, mime='application/json; charset=utf-8'):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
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
                if self.headers.get('X-Event-Config') != '1' or self.headers.get_content_type() != 'application/json':
                    raise PermissionError('需要配置页面的 JSON 请求头')
                if self.headers.get('Origin') not in (None, *('http://' + host for host in hosts)):
                    raise PermissionError('拒绝跨站写入')

        def do_GET(self):
            try:
                self.guard()
                path = urlparse(self.path).path
                if path == '/api/starter':
                    return self.reply({'configPath': str(config.path), 'format': 1})
                if path == '/api/config':
                    return self.reply(config.read())
                if path == '/api/status':
                    return self.reply(runtime.snapshot())
                if path == '/api/event-types':
                    return self.reply(event_types())
                if path == '/api/secretary/config-fields':
                    return self.reply(CONFIG_FIELDS)
                if path == '/api/session-settings':
                    return self.reply({'defaults': session_defaults(), 'fields': CONFIG_FIELDS, 'rules': RUNTIME_RULES})
                if path == '/api/session-runtime' and secretary:
                    query = parse_qs(urlparse(self.path).query)
                    task_id, job_id = query.get('taskId', [None])[0], query.get('jobId', [None])[0]
                    return self.reply(agents.runtime_details(task_id, job_id) if task_id and agents else secretary.runtime_details(job_id))
                if path == '/api/secretary/tools':
                    return self.reply(TOOL_DEFINITIONS + AGENT_CONTROL_DEFINITIONS + [REPORT_TOOL_DEFINITION])
                if path == '/api/agent-tasks' and agents:
                    query = parse_qs(urlparse(self.path).query)
                    return self.reply(agents.list(open_only=query.get('open')==['1']))
                if path == '/api/secretary/tools-status' and secretary:
                    return self.reply(secretary.tool_status())
                if path == '/api/secretary/status' and secretary:
                    # 原接口固定代表执行自动任务的主助手。命令行向导据此核对启用前的积压。
                    if (hasattr(secretary, 'conversations') and
                            parse_qs(urlparse(self.path).query).get('scope') == ['conversation']):
                        return self.reply(secretary.conversations.snapshot())
                    state = secretary.snapshot()
                    if hasattr(config, 'setup'):
                        state['setupReview'] = config.setup.visible(secretary)
                    return self.reply(state)
                if path == '/api/secretary/history' and secretary:
                    query = parse_qs(urlparse(self.path).query)
                    before = int(query['before'][0]) if 'before' in query else None
                    after = int(query['after'][0]) if 'after' in query else None
                    session = secretary
                    if hasattr(secretary, 'conversations'):
                        with config.journal.lock:
                            chats = secretary.conversations
                            selection = query.get('selection', [chats.selection])[0]
                            if 'provider' in query:
                                chats.check_selection(selection)
                                session = chats.session(query['provider'][0])
                            elif 'selection' in query:
                                session = chats.current(selection)
                    if 'watch' in query:
                        watch = [int(item) for item in query['watch'][0].split(',')]
                        return self.reply(session.history(before, after, watch))
                    return self.reply(session.history(before, after))
                if path == '/api/secretary/options' and secretary:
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
                         '/session-settings.js': ('session-settings.js', 'text/javascript'),
                         '/runtime.js': ('runtime.js', 'text/javascript'),
                         '/style.css': ('style.css', 'text/css')}
                for name in ('workspace.js','business.js','activity.js','workspace.css','inbox.css','inbox.js','reports.js','connectors.js','choices.js','setup.js','setup.css','setup-guide.js','setup-guide.css','first-use.js','first-use.css'):
                    files['/'+name]=(name, 'text/css' if name.endswith('.css') else 'text/javascript')
                if path in files:
                    filename, mime = files[path]
                    return self.reply((STATIC / filename).read_bytes(), mime=mime + '; charset=utf-8')
                self.reply({'error': 'Not found'}, 404)
            except ConfigurationConflict as exc:
                self.reply({'error': str(exc)}, 409)
            except PermissionError as exc:
                self.reply({'error': str(exc)}, 403)
            except (ValueError, TypeError, KeyError) as exc:
                self.reply({'error': str(exc)}, 400)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                self.reply({'error': f'会话查询失败：{exc}'}, 502)

        def do_POST(self):
            try:
                # 在解析或处理前读完有上限的正文。Windows 关闭未读完的套接字会让客户端丢失 403。
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 1048576:
                    raise ValueError('配置正文需在 1 字节至 1 MB 之间')
                body = self.rfile.read(length)
                self.guard(write=True)
                path = urlparse(self.path).path
                if self.headers.get('Authorization') and path != '/api/agent-tools/call':
                    raise PermissionError('工具凭据不可用于工作台操作')
                if path not in ('/api/workspace','/api/config', '/api/secretary/first-use', '/api/secretary/respond', '/api/secretary/resolve',
                                '/api/agent-tools/call', '/api/agent-tools/definition', '/api/agent-tasks/respond', '/api/agent-tasks/resolve', '/api/secretary/rebuild', '/api/session-instructions/preview'):
                    return self.reply({'error': 'Not found'}, 404)
                document = json.loads(body)
                if not isinstance(document, dict):
                    raise ValueError('请求正文必须为对象')
                if (path in ('/api/secretary/first-use','/api/secretary/respond','/api/agent-tasks/respond') or (path == '/api/workspace'
                        and document.get('op') in ('inbox', 'connections', 'ownerMessage', 'ownerReceipt', 'steerTurn', 'setupDecision', 'setupConnection', 'confirmTask', 'reopenTask', 'stop'))):
                    if (self.headers.get('Origin') != 'http://' + self.headers.get('Host', '')
                            or self.headers.get('Sec-Fetch-Site') != 'same-origin'):
                        raise PermissionError('仅允许从本机工作台提交')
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
                    thread_id = secretary.thread_id if kind == 'secretary' and secretary else None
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
                            if has_open_children(agents,'secretary',secretary.thread_id):
                                raise ValueError('还有未确认完成的事项，请在「事项」中核对并结束后再重建秘书会话')
                            accepted = secretary.request_rebuild(document.get('threadId'))
                    else:
                        accepted = secretary.request_rebuild(document.get('threadId'))
                    return self.reply(accepted)
                if path == '/api/agent-tools/call' and agents:
                    authorization = self.headers.get('Authorization', '')
                    if agent_token and secrets.compare_digest(authorization, 'Bearer ' + agent_token):
                        caller_id = 'secretary'
                    else:
                        caller_id = agents.caller_for_token(authorization.removeprefix('Bearer '))
                    return self.reply(invoke(config, agents, secretary, messenger, caller_id,
                                             document['name'], document['arguments']))
                if path == '/api/agent-tasks/respond' and agents:
                    session = agents.session(agents.task(document['taskId']))
                    request = session.requests.get(str(document['requestId']))
                    if not request:
                        raise ValueError('该请求已结束')
                    if request['method'] == 'item/tool/requestUserInput':
                        agents.answer_question(session, document['requestId'], document.get('answers'))
                    elif request['method']=='mcpServer/elicitation/request':
                        session.respond(document['requestId'],document.get('response'))
                    elif request['method'] in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
                        if document.get('decision') not in ('accept', 'decline'):
                            raise ValueError('审批选项无效')
                        session.respond(document['requestId'], {'decision': document['decision']})
                    elif request['method'] == 'item/permissions/requestApproval':
                        if document.get('decision') not in ('accept', 'decline'):
                            raise ValueError('审批选项无效')
                        permissions = request['params']['permissions'] if document['decision'] == 'accept' else {}
                        session.respond(document['requestId'], {'permissions': permissions, 'scope': 'turn'})
                    else:
                        raise ValueError('此请求类型暂不支持页面处理，请查看原会话')
                    return self.reply({'ok': True})
                if path == '/api/agent-tasks/resolve' and agents:
                    session = agents.session(agents.task(document['taskId']))
                    session.resolve_job(document['jobId'], document['action'])
                    return self.reply({'ok': True})
                if path == '/api/secretary/respond' and secretary:
                    secretary.respond(document['id'], document['response'])
                    return self.reply({'ok': True})
                if path == '/api/secretary/resolve' and secretary:
                    chats = getattr(secretary, 'conversations', None)
                    target = chats.for_job(document['id']) if chats else secretary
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
                            if (document['action'] == 'retry' and
                                    target.first_use.handle({'action':'status'})['phase'] not in ('idle','ready')):
                                raise ValueError('请先连接原助手，再重试')
                            target.resolve_job(document['id'], document['action'], document['turnId'], document['status'])
                    elif chats:
                        with chats.lock:
                            if chats.current(document.get('selection')) is not target:
                                raise ConfigurationConflict('请先返回原会话')
                            if (set(document) != {'id','action','selection','status','queueVersion'}
                                    or type(document['queueVersion']) is not int):
                                raise ValueError('请核对要处理的消息和当前结果')
                        # 原生会话可能需要查询未知轮次，等待时不占用投递锁。
                        target.resolve_job(document['id'], document['action'],
                                           expected=(document['status'], document['queueVersion']))
                    else:
                        target.resolve_job(document['id'], document['action'])
                    return self.reply({'ok': True})
                return self.reply(config.save(document))
            except ConfigurationConflict as exc:
                self.reply({'error': str(exc)}, 409)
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

    return Handler
