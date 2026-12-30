"""用本机真实 CodeBuddy Code 连接合成模型，走正式收件、MCP、试配、订阅和回报路径。"""
from contextlib import ExitStack
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))  # 被安装版测试导入时保留安装包的程序目录优先级
from configuration import ConfigStore
from events import adapters
from sessions import codebuddy, task_lifecycle
from sessions.agents import AgentTasks
from sessions.agent_cli import ConnectionIssue, registered
from sessions.config import session_defaults
from sessions.conversations import Conversations
from web.server import make_server


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def prompt_for(messages):
    for msg in messages:
        if msg.get('role') != 'user':
            continue
        content = msg['content']
        parts = [content] if isinstance(content, str) else [part.get('text', '') for part in content]
        for text in parts:
            start = text.find('{"event":')
            if start >= 0:
                return json.JSONDecoder().raw_decode(text[start:])[0]
    raise AssertionError('未收到本轮输入')


def tool_result(entry):
    value = entry['content']
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, dict):  # 模型 API 直接回填 JSON，MCP 则包在文本块中。
        return value
    return json.loads(value[0]['text'])


class Model(BaseHTTPRequestHandler):
    """只模拟模型决策。未带工具的标题等辅助请求不消耗预设步骤。"""
    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(request)
        supplied = {(t.get('function') or t)['name'] for t in request.get('tools', [])}
        finish = 'stop'
        delta = dict(role='assistant', content='合成回复。')
        if supplied:
            assert all(t.startswith(codebuddy.PREFIX) for t in supplied), supplied
            messages = request['messages']
            prompt = prompt_for(messages)
            event = prompt['event']
            if event['type'] == 'owner.message':
                assert supplied == {codebuddy.PREFIX+n for n in ('get_event_definition', 'inspect_setup', 'propose_setup')}
            if event['data'].get('text') == '等待取消':
                self.server.waiting.set()
                self.server.finished.wait(25)
                return
            if messages[-1]['role'] == 'tool':
                self.server.results.append(messages[-1]['content'])
            index = sum(1 for m in messages if m['role'] == 'tool')
            if not index:
                self.server.turns.append(prompt)
            step = self.server.next_call(prompt, index, messages)
            if step:
                name, args = step
                assert codebuddy.PREFIX+name in supplied, (name, supplied)
                call = dict(index=0, id='fixture_call_'+str(index), type='function',
                            function=dict(name=codebuddy.PREFIX+name, arguments=dump(args)))
                delta = dict(role='assistant', content=None, tool_calls=[call])
                finish = 'tool_calls'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        try:
            for part in [delta, {}]:
                data = dict(id='chatcmpl-local', object='chat.completion.chunk', created=int(time.time()),
                            model=request['model'], choices=[dict(index=0, delta=part,
                            finish_reason=None if part else finish)])
                self.wfile.write(('data: ' + dump(data) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
        except ConnectionError:
            pass


def serve(stack, server):
    stack.enter_context(server)
    thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.05), daemon=True)
    thread.start()
    stack.callback(thread.join, 5)
    stack.callback(server.shutdown)
    return server


def wait(read, seconds=100):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = read()
        if result:
            return result
        time.sleep(.12)
    raise AssertionError('等待助手回执超时')


class Workspace:
    def __init__(self, stack, path):
        self.config = cfg = ConfigStore(path)
        self.hub = hub = Conversations(cfg, registered())
        self.main, self.chat = hub.primary, hub.session('codebuddy')
        self.agents = agents = AgentTasks(cfg, path.parent)
        agents.secretary = self.main
        from events.runtime import EventRuntime
        self.runtime = EventRuntime(cfg, self.main.enqueue)
        self.server = serve(stack, make_server(cfg, self.runtime, 0, self.main, agents))
        agents.bridge_url = f'http://127.0.0.1:{self.server.server_port}/api/agent-tools/call'
        hub.bind(agents, None)
        stack.callback(cfg.setup.connections.close)
        for component in (self.main, hub, agents):
            component.start()
            stack.callback(component.close)

    def click(self, **args):
        return self.post('workspace', args)

    def post(self, route, args):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=45)
        try:
            conn.request('POST', '/api/' + route, dump(args).encode(),
                         {'Content-Type': 'application/json', 'X-Event-Config': '1',
                          'Sec-Fetch-Site': 'same-origin', 'Origin': f'http://127.0.0.1:{conn.port}'})
            result = conn.getresponse()
            value = json.load(result)
            assert result.status == 200, (result.status, value)
            return value
        finally:
            conn.close()

    def submit(self, key, text):
        doc = self.config.read()
        payload = dict(op='ownerMessage', requestKey=key, text=text, connection='ready',
                       selection=self.hub.selection, threadId=self.chat.thread_id,
                       revision=doc['revision'], enable=not doc['secretary']['enabled'])
        receipt = self.click(**payload)
        assert receipt == self.click(**payload)
        return receipt['id']

    def finish(self, ident, status='completed', session=None):
        def latest():
            for row in (session or self.chat).history()['items']:
                if row['id'] == ident and row['status'] not in ('pending', 'running'):
                    assert row['status'] in (status if isinstance(status,tuple) else (status,)), (row['status'], row['error'], row['timeline'])
                    return row
        try:
            return wait(latest)
        except AssertionError:
            target = session or self.chat
            print("本轮状态", [(r["status"], r["timeline"]) for r in target.history()["items"] if r["id"] == ident],
                  list(target.requests), flush=True)
            raise

    def confirm(self):
        ticket = self.hub.snapshot()['setupReview']
        assert ticket and ticket['state'] == 'ready' and not ticket['blockers']
        args = dict(op='setupDecision', action='apply', threadId=self.chat.thread_id, id=ticket['id'])
        saved = self.click(**args)
        assert saved['savedRevision'] == ticket['baseRevision']+1 and saved == self.click(**args)
        return self.config.read()


def weekly_decision():
    plan = json.loads((ROOT/'examples/weekly.json').read_text('utf-8'))

    def decide(prompt, index, messages):
        event = prompt['event']
        if index == 0:
            return 'get_event_definition', dict(type=event['type'])
        if event['type'] == 'owner.message':
            if index == 1:
                return 'inspect_setup', dict(example='weekly')
            if index == 2:
                return 'propose_setup', dict(mode='create', baseRevision=tool_result(messages[-1])['baseRevision'], plan=plan)
        elif index in (1, 2):
            return 'send_inbox_message', dict(kind='notice', purpose='weekly', caseKey=event['data']['slot'],
                requestKey=event['id'], title='本周小结', body='请整理本周进展和下周计划。')

    return decide


def weekly(app, model):
    model.next_call = weekly_decision()
    app.finish(app.submit('fixture-owner-1', '每周五下午四点半提醒我写周报。'))
    assert not app.config.mailbox.listing()['unread'] and len(app.config.read()['subscriptions']) == 1
    assert 'awaiting_confirmation' in dump(model.results)
    doc = app.confirm()
    assert doc['automationProvider'] == app.chat.provider == app.hub.key
    assert not app.config.mailbox.listing()['unread']
    def slot(day):
        when = datetime(2030, 1, day, 8, 30, 15, tzinfo=timezone.utc)
        return list(adapters.timer(doc['sources'][-1], None, when))
    assert not slot(3)
    event, = slot(4)
    for _ in range(2):
        assert app.config.journal.route(doc, event, app.main.enqueue) == (['weekly-reminder'], 'queued')
    row = app.finish(event.id)
    sent, duplicate = [s['result'] for s in row['timeline'] if s.get('tool') == 'send_inbox_message']
    assert sent['status'] == 'sent' and duplicate == dict(sent, status='existing')
    assert app.config.mailbox.listing()['unread'] == 1
    assert app.config.mailbox.detail(sent['messageId'])['body'] == '请整理本周进展和下周计划。'
    assert app.hub.snapshot()['setupReview']['progress']['letter'] == sent['messageId']
    assert model.turns[-1]['history'] == []
    assert not app.main.history()['items']
    print('通过 · 工具试配、确认、定时触发、重复事件、重复调用和站内信凭据', flush=True)


def reminder(app, model):
    if __package__:
        from .probe_reminder import check
    else:
        from probe_reminder import check

    def prepare(actions):
        def decide(prompt, index, messages):
            if index >= len(actions):
                return None
            name, args = actions[index]
            if name == 'propose_setup':
                # 首条消息可能同时启用助手，必须以工具读到的版本为准。
                lookup, reference = [tool_result(m) for m in messages if m['role'] == 'tool'][-2:]
                assert 'reminder' in lookup['knowledge'] and reference['topic'] == 'reminder'
                args = dict(args, baseRevision=lookup['baseRevision'])
            return name, args

        model.next_call = decide

    check(app.runtime, app.chat, prepare=prepare,
          submit=lambda seq, text: app.submit('fixture-reminder-' + str(seq), text),
          finish=app.finish, click=app.click)
    assert app.hub.processor() is app.chat and not app.main.history()['items']


def group_watch(stack, app, model):
    if __package__:
        from .directory_fixture import Directory
    else:
        from directory_fixture import Directory
    from integrations.dingtalk_streams import DingTalkStreams
    from events.routing import DurableBus

    def decide(prompt, index, messages):
        event = prompt['event']
        if index == 0:
            return 'get_event_definition', dict(type=event['type'])
        if event['type'] == 'owner.message':
            if index == 1:
                return 'inspect_setup', {}
            if index == 2:
                return 'propose_setup', dict(mode='connect', guide='group-inbox',
                                             baseRevision=tool_result(messages[-1])['baseRevision'])
        elif index == 1:
            return 'send_inbox_message', dict(kind='notice', caseKey=event['id'], requestKey=event['id'],
                       purpose='group-watch', title='项目协作群提醒', body='程诺提到项目预计延期，请核实。')

    model.next_call = decide
    directory = Directory()
    stack.enter_context(directory.mocks())
    app.finish(app.submit('fixture-owner-2', '帮我盯一下项目协作群，程诺 @我说延期时发站内信。'))
    assert not directory.calls
    previous = model.turns[-1]['history']
    assert previous == [dict(user='每周五下午四点半提醒我写周报。', assistant='合成回复。')]
    card = app.hub.snapshot()['setupReview']
    assert card['mode'] == 'connect'
    def click(action, **kwargs):
        return app.click(op='setupConnection', id=card['id'], action=action, threadId=app.chat.thread_id, **kwargs)
    click('authorize', consent=True)
    access = wait(lambda: (s if (s := click('status'))['stage']=='ready' else None))
    chosen = dict(account=access['items'][0]['id'], group='c-101', senders=['u-01'],
                  action='notice', condition='both', keywords=['延期'])
    click('preview', selection=chosen)
    assert app.config.mailbox.listing()['unread'] == 1
    doc = app.confirm()
    streams = DingTalkStreams()
    stack.callback(streams.close)
    streams.apply(doc, DurableBus(app.config, app.main.enqueue))
    receiver, = streams.receivers.values()
    when = '2030-01-01T10:00:00Z'
    push = dict(type='user_im_message_receive_at', conversation_id='c-101', message_id='101',
                event_time=when, sender_open_dingtalk_id='u-01', content='预计延期')
    for diff in (dict(sender_open_dingtalk_id='u-03'), dict(type='user_im_message_receive_group_all'),
                 dict(conversation_id='c-202'), dict(message_id='102', content='时间未定')):
        receiver.receive(push | diff, when)
    assert len(app.chat.history()['items']) == 3
    for _ in range(2):
        receiver.receive(push, when)
    rows = app.chat.history()['items']
    assert len(rows) == 4
    app.finish(rows[-1]['id'])
    ident = app.hub.snapshot()['setupReview']['progress']['letter']
    assert app.config.mailbox.listing()['unread'] == 2
    assert app.config.mailbox.detail(ident)['body'] == '程诺提到项目预计延期，请核实。'
    print('通过 · 同助手历史、模拟钉钉目录与推送、四类忽略、一次命中和实际站内信', flush=True)


def minutes(app, model):
    """用手动来源和站内信回复拼装两段订阅，分别验证单次拒绝与单次允许。"""
    plan = json.loads((ROOT/'examples/minutes.json').read_text('utf-8'))
    for sub in plan['subscriptions']:
        sub['autoTools'] = []

    def decide(prompt, index, messages):
        event = prompt['event']
        if not index:
            return 'get_event_definition', dict(type=event['type'])
        if event['type'] == 'owner.message':
            if index == 1:
                return 'inspect_setup', dict(example='minutes')
            if index == 2:
                return 'propose_setup', dict(mode='create', baseRevision=tool_result(messages[-1])['baseRevision'], plan=plan)
        elif index == 1:
            if event['type'] == 'manual.request':
                return 'send_inbox_message', dict(kind='action', title='请核对会议纪要', purpose='minutes',
                    requestKey=event['id'], caseKey=event['id'], body='周五演示', choices=['无误','需修改'])
            assert event['type'] == 'inbox.responded' and event['data']['choice'] == '无误'
            return 'send_inbox_message', dict(requestKey=event['data']['responseId'], body='已核对', state='done')

    def answer(ident, choice):
        def approval():
            state = app.chat.snapshot()
            row = next(item for item in state['jobs'] if item['id'] == ident)
            assert row['status'] in ('pending', 'running'), row
            return state['requests']
        pending, = wait(approval)
        params = pending['params']
        assert params['_meta']['tool_name'] == 'send_inbox_message'
        items = app.click(op='inbox', action='list')['items']
        notice, = [m for m in items if m['reason']=='authorize']
        assert notice['section']=='mine' and notice['target']['provider']==app.chat.provider
        assert pending['id'] not in dump(notice) and 'send_inbox_message' not in dump(notice)
        app.post('secretary/respond', dict(selection=app.hub.selection, id=pending['id'],
            response=dict(threadId=app.chat.thread_id, turnId=params['turnId'], tool='send_inbox_message',
                          decision=choice)))
        # 不同官方客户端可能以取消结束这一轮，或在拒绝后正常结束。两者都必须没有写信。
        row = app.finish(ident, ('stopped', 'completed') if choice == 'decline' else 'completed')
        step, = [item for item in row['timeline'] if item.get('tool') == 'send_inbox_message']
        assert not app.chat.snapshot()['requests']
        assert not any(m['id']==notice['id'] for m in app.click(op='inbox', action='list')['items'])
        return step

    model.next_call = decide
    app.finish(app.submit('fixture-minutes', '把我主动提交的纪要整理成待办，收到确认后更新原信。'))
    active = app.confirm()
    assert all(s.get('autoTools') == [] for s in active['subscriptions'][-2:])
    before = app.config.mailbox.listing()['total']
    for choice in ('decline','accept'):
        receipt = app.click(op='manualRequest', sourceId='notes', requestKey='fixture-'+choice, text='周五演示')
        step = answer(receipt['id'], choice)
        if choice == 'decline':
            assert step['status'] == 'declined' and app.config.mailbox.listing()['total'] == before
    message = step['result']['messageId']
    assert app.config.mailbox.listing()['total'] == before + 1
    response = dict(id=message, requestKey='fixture-feedback', choice='无误')
    feedback = app.click(op='inbox', action='respond', response=response)
    assert feedback['delivery'] == 'queued'
    assert answer(feedback['eventId'], 'accept')['result']['status'] == 'done'
    letter = app.click(op='inbox', action='view', id=message)
    assert letter['state'] == 'done' and letter['replies'][0]['processing'] == 'completed'
    assert app.config.mailbox.listing()['total'] == before + 1
    print('通过 · 本人按次拒绝和允许、手动纪要、站内信反馈、原信办结', flush=True)


def delegation(app, model):
    doc = app.config.read()
    doc['sources'].append(dict(id='inspect-notes', name='会议材料', kind='manual', config={}))
    doc['secretary']['availableTools'].append('helper')
    doc['agentTools'].append(dict(session_defaults(), id='helper', name='inspect_note', enabled=True,
        displayName='核查', description='核对给定信息', subscriptionOnly=True, projects=[]))
    for key, match, tools in (
            ('review', {'sourceId':'inspect-notes', 'type':'manual.request'}, ['inspect_note']),
            ('returns', {'sourceId':'agent-tools', 'type':'agent.report', 'data.tool':'inspect_note'}, [])):
        doc['subscriptions'].append(dict(id=key, enabled=True, match=match, delivery='internal', tools=tools,
            rules=[dict(title='核对', rules=['核对材料，回报后确认是否有遗漏。有遗漏则保留原事项。'])]))
    app.config.save(doc)

    def decide(prompt, index, messages):
        event = prompt['event']
        if event['type'] == 'agent.message':
            if not index:
                return 'report_to_caller', dict(taskId=prompt['role'], targetThreadId=app.chat.thread_id,
                                                requestKey='report-1', message='还有两处需补材料。')
        elif not index:
            return 'get_event_definition', dict(type=event['type'])
        elif index == 1:
            if event['type'] == 'manual.request':
                return 'inspect_note', dict(callerThreadId=app.chat.thread_id, callerTaskId='secretary',
                                            requestKey='inspect-1', message='核查这段合成的会议材料并回报。')
            assert event['type'] == 'agent.report'
            if 'instructions' in prompt:
                original = prompt['originalRequest']
                assert original['event']['id'] == event['data']['callerJobId']
                assert original['event']['data']['text'] == '核查材料'
                assert original['rules'][0]['id'] == 'review' and not prompt['history']
            return 'get_agent_result', dict(taskId=event['data']['taskId'], waitSeconds=3)

    model.next_call = decide
    receipt = app.click(op='manualRequest', sourceId='inspect-notes', requestKey='fixture-request', text='核查材料')
    app.finish(receipt['id'])
    task, = app.agents.list()
    child = app.agents.sessions[task['taskId']]
    app.finish(task['jobId'], session=child)
    def report():
        return next((r for r in app.chat.history()['items'] if r['event']['type']=='agent.report'), None)
    row = app.finish(wait(report)['id'])
    assert row['event']['data']['targetThreadId'] == app.chat.thread_id
    assert row['event']['data']['callerJobId'] == receipt['id']
    assert row['event']['data']['result'] == '还有两处需补材料。'
    assert row['timeline'][1]['tool'] == 'get_agent_result' and row['timeline'][1]['status'] == 'completed'
    task, = app.agents.list()
    assert task['provider'] == app.chat.provider == app.hub.key
    assert task['connection'] == 'connected' and task['taskStatus'] == 'open'
    assert lock_held(child.path)
    print('通过 · 受托执行、显式回报、原会话查询、单轮结束后保留事项锁', flush=True)
    return {k: task[k] for k in task_lifecycle.KEYS}


def lock_held(path):
    other = sqlite3.connect(path.with_suffix('.lock'), timeout=0)
    try:
        other.execute('BEGIN IMMEDIATE')
        return False
    except sqlite3.OperationalError as exc:
        assert 'locked' in str(exc)
        return True
    finally:
        other.close()


def probe(folder, model):
    try:
        codebuddy.CodeBuddy().check()
    except ConnectionIssue as exc:
        assert exc.phase == 'login', exc.phase
    else:
        raise AssertionError('空白用户目录不应已有官方登录')
    os.environ.update(CODEBUDDY_API_KEY='local-fixture',
                      CODEBUDDY_BASE_URL=f'http://127.0.0.1:{model.server_port}/v1')
    path = folder / '工作台' / 'config.json'
    with ExitStack() as stack:
        app = Workspace(stack, path)
        assert app.hub.key == 'codebuddy'
        result = app.click(op='connections', action='select', provider='codebuddy', selection=app.hub.selection)
        assert result['current'] == 'codebuddy' and not model.calls
        if '--workflows' in sys.argv:
            from probe_workflows import chat
            chat(app, model)
            return
        weekly(app, model)
        if '--group' in sys.argv:
            group_watch(stack, app, model)
        if '--minutes' in sys.argv:
            minutes(app, model)
        if '--delegate' in sys.argv:
            binding = delegation(app, model)
        if '--reminder' in sys.argv:
            reminder(app, model)
        ident = app.submit('fixture-cancel', '等待取消')
        assert model.waiting.wait(90)
        assert app.chat.interrupt(ident) == 'interrupting'
        app.finish(ident, 'stopped')
        model.finished.set()
        assert not app.main.history()['items']
        assert not app.agents.turn_bridges
        assert all(marker not in dump(model.calls) for marker in
                   ('PRIVATE-PARENT-FILE', 'CYBER_SECRETARY_AGENT_TOKEN', 'local-fixture'))
        print('通过 · 未登录检测、取消回执、工具隔离、凭据不进入模型输入', flush=True)

    if '--delegate' in sys.argv:
        total = len(model.turns)
        with ExitStack() as stack:
            app = Workspace(stack, path)
            child = app.agents.sessions[binding['taskId']]
            assert child.thread_id == binding['threadId'] and lock_held(child.path)
            assert app.click(op='confirmTask', **binding)['confirmedBy'] == 'owner'
            assert not lock_held(child.path)
        with ExitStack() as stack:
            app = Workspace(stack, path)
            assert not app.agents.sessions and not lock_held(child.path)
            assert app.click(op='reopenTask', **binding)['cycle'] == 2
            assert lock_held(child.path) and len(model.turns) == total
        print('通过 · 工作台重启、确认完成、再重启保持释放、显式接管、无任务重放', flush=True)


if __name__ == '__main__':
    program = codebuddy.command()
    if not program:
        raise SystemExit('请先安装官方 CodeBuddy Code CLI，本脚本不会自动下载。')
    with ExitStack() as contexts:
        root = contexts.enter_context(tempfile.TemporaryDirectory(prefix='对话验收 '))
        home = Path(root)
        (home/'AGENTS.md').write_text('PRIVATE-PARENT-FILE', 'utf-8')
        env = {k:v for k,v in os.environ.items() if k.upper() in (
            'SYSTEMROOT','WINDIR','COMSPEC','PATHEXT')}
        folders = [str(Path(env['SYSTEMROOT'])/'System32')] if os.name=='nt' else ['/usr/bin','/bin']
        if len(program)>1 or os.name!='nt':
            folders.append(str(Path(shutil.which('node') or program[0]).parent))
        env.update(HOME=root, USERPROFILE=root, APPDATA=root, LOCALAPPDATA=root, PATH=os.pathsep.join(folders),
                   TEMP=root, TMP=root, TMPDIR=root, CODEBUDDY_CONFIG_DIR=str(home/'.codebuddy'),
                   NO_PROXY='127.0.0.1,localhost', HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1')
        server = serve(contexts, ThreadingHTTPServer(('127.0.0.1', 0), Model))
        server.waiting, server.finished = threading.Event(), threading.Event()
        server.calls, server.turns, server.results = [], [], []
        with (patch.dict(os.environ, env, clear=True), patch.object(codebuddy, 'command', return_value=program),
              patch('tempfile.tempdir', root), patch('sessions.codex.codex_command', side_effect=RuntimeError('未安装')),
              patch('sessions.codex._launch', side_effect=AssertionError('不应启动其他助手')) as launch):
            probe(home, server)
            launch.assert_not_called()
