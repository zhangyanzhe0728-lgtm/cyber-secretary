"""可选联调，仅运行本机 Codex 进程与本机模拟模型，使用临时工作区。"""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from configuration import ConfigStore
from guide import prepare, ROOT
from sessions.codex import CodexSession
from sessions.agents import AgentTasks
from web.server import make_server
from web.workspace import workspace


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        if self.headers.get('Content-Encoding') == 'zstd':
            from zstandard import ZstdDecompressor
            data = ZstdDecompressor().decompress(data, max_output_size=16*1024*1024)
        body = json.loads(data)
        self.server.received.append(body)
        if workflow := getattr(self.server, 'workflow', None):
            action = workflow(body['input'])
            self.server.calls = [action] if action else []
        hold = getattr(self.server,'hold',None)
        if hold:
            self.server.hold=None
            hold[0].set()
            if not hold[1].wait(30):
                raise TimeoutError('模拟响应未及时释放')
        index = len(self.server.received)
        text = f'local-echo-ok-{index}'
        item = dict(type='message', id=f'msg_echo_{index}', role='assistant', status='completed',
                    content=[dict(type='output_text', text=text, annotations=[])])
        result = dict(id=f'resp_echo_{index}', object='response', status='completed', output=[item],
                      usage=dict(input_tokens=10, output_tokens=5, total_tokens=15))
        items = [('response.created', dict(response=dict(result, output=[], status='in_progress'))),
                 ('response.output_item.added', dict(output_index=0, item=dict(item, content=[]))),
                 ('response.output_text.delta', dict(item_id=item['id'], output_index=0, content_index=0, delta=text)),
                 ('response.output_item.done', dict(output_index=0, item=item)),
                 ('response.completed', dict(response=result))]
        if self.server.calls:
            # 引导可能使 Codex 放弃尚未完成的模型输出。新请求先重新查原事件规则。
            name, arguments = self.server.calls[0] if hold else self.server.calls.pop(0)
            namespace='mcp__secretary_events'
            if not any(t.get('name')==namespace for t in body['tools']):
                name=namespace+'__'+name
                namespace=None
            args=json.dumps(arguments,ensure_ascii=False)
            item=dict(type='function_call',id=f'fc_{index}',call_id=f'call_{index}',name=name,
                      arguments=args,status='completed')
            if namespace:
                item['namespace']=namespace
            result['output']=[item]
            items=[('response.created', dict(response=dict(result, output=[], status='in_progress'))),
                   ('response.output_item.added',dict(output_index=0,item=dict(item,arguments='',status='in_progress'))),
                   ('response.function_call_arguments.delta',dict(item_id=item['id'],output_index=0,delta=args)),
                   ('response.function_call_arguments.done',dict(item_id=item['id'],output_index=0,arguments=args)),
                   ('response.output_item.done',dict(output_index=0,item=item)),
                   ('response.completed',dict(response=result))]
        payload = ''.join('event: '+k+'\ndata: '+json.dumps(dict(type=k, **d))+'\n\n' for k,d in items).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length',str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def submit(server, cfg, session, sequence, **overrides):
    port = server.server_port
    data = dict(op='ownerMessage', text=f'synthetic-chat-{sequence}', threadId=session.thread_id, enable=sequence==1,
                requestKey=f'echo-chat-{sequence}', revision=cfg.read()['revision'])
    data.update(overrides)
    if data['op']=='steerTurn':
        data.pop('enable')
    elif data['enable']:
        data['connection']='provider'
    client = HTTPConnection('127.0.0.1', port, timeout=18)
    try:
        client.request('POST', '/api/workspace', json.dumps(data),
                       {'Content-Type':'application/json', 'Origin': f'http://127.0.0.1:{port}',
                        'X-Event-Config':'1', 'Sec-Fetch-Site':'same-origin'})
        response = client.getresponse()
        ticket = json.loads(response.read())
        assert response.status == 200, ticket
        return ticket
    finally:
        client.close()


def completed(live, ticket, on_request=None):
    assert ticket['state'] == 'queued'
    return completed_job(live, ticket['id'], on_request)


def completed_job(live, ident, on_request=None):
    deadline = time.monotonic()+55
    while time.monotonic()<deadline:
        state = live.snapshot()
        if state['requests']:
            if not on_request:
                raise AssertionError('Unexpected approval in isolated probe: '+str([r['method'] for r in state['requests']]))
            on_request(state['requests'])
        job = next(j for j in state['jobs'] if j['id'] == ident)
        if job['status'] not in ('pending','running'):
            break
        time.sleep(.2)
    assert job['status']=='completed' and 'local-echo-ok' in job['answer'], (job['status'], job['error'][:400])
    return job


def tool_result(output):
    """从原生工具回执中读取结构化结果，兼容文本数组及 MCP 文本封装。"""
    if isinstance(output, list):
        output = '\n'.join(part.get('text', '') for part in output)
    value, _ = json.JSONDecoder().raw_decode(output[output.index('{'):])
    if 'text' in value and value.get('type') == 'text':
        return json.loads(value['text'])
    return value


def check_choices(model,live,server,cfg):
    """在原生会话中查资料、展示问题、回复，再走一次实际工具桥。"""
    before=cfg.read()
    model.calls=[('get_event_definition',dict(type='owner.message')),
                 ('inspect_setup',{}),('inspect_setup',dict(topic='minutes')),
                 ('propose_setup',dict(mode='ask',baseRevision=before['revision'],
                                       question='需要哪些内容？',options=['决定事项','负责人','截止时间'],multiple=True))]
    completed(live,submit(server,cfg,live,8,text='我想调整会议纪要的内容。'))
    question=cfg.setup.visible(live)
    assert question and question['mode']=='ask' and question['multiple']
    outputs = [m['output'] for m in model.received[-1]['input'] if m.get('type') == 'function_call_output']
    knowledge, pending = map(tool_result, outputs[-2:])
    reference = (ROOT / 'guides/knowledge/minutes.md').read_bytes().decode('utf-8-sig').strip()
    assert knowledge == dict(topic='minutes', reference=reference)
    assert pending['status'] == 'awaiting_answer'
    model.calls=[('get_event_definition',dict(type='owner.message')),('inspect_setup',{})]
    response=submit(server,cfg,live,9,answerTo=question['id'],text='负责人、截止时间')
    completed(live,response)
    assert submit(server,cfg,live,9,answerTo=question['id'],text='负责人、截止时间')==response
    assert '负责人、截止时间' in json.dumps(model.received[-1]['input'],ensure_ascii=False)
    assert cfg.read()==before and cfg.setup.visible(live) is None and not model.calls
    print('OK: native knowledge lookup and choice round trip without saving or duplicate submission')


def check_live_steering(model,live,server,cfg):
    before=len(live.history()['items'])
    first_request=len(model.received)
    ready, release = threading.Event(),threading.Event()
    model.hold=(ready,release)
    model.calls=[('get_event_definition',dict(type='owner.message')),('inspect_setup',dict(example='guide'))]
    initial=submit(server,cfg,live,4,text='你能做什么？')
    try:
        assert ready.wait(20)
        state=live.snapshot()
        active=state['activeTurn']
        assert active and active['jobId']==initial['id']
        waiting=submit(server,cfg,live,5)
        priority=submit(server,cfg,live,6,priority=True)
        args=dict(op='steerTurn',jobId=active['jobId'],turnId=active['turnId'],text='synthetic-steer-short')
        result=submit(server,cfg,live,7,**args)
        assert result['state']=='accepted' and result['turnId']==state['turnId'],result
        assert submit(server,cfg,live,7,**args)==result
        assert live.snapshot()['counts']['pending']==2
    finally:
        release.set()
    original=completed(live,initial)
    assert original['turn_id']==active['turnId']
    completed(live,priority)
    completed(live,waiting)
    values=[json.dumps(request['input'],ensure_ascii=False) for request in model.received[first_request:]]
    seen=lambda text:next(i for i,v in enumerate(values) if text in v)
    assert seen('synthetic-steer-short') < seen('synthetic-chat-6') < seen('synthetic-chat-5')
    assert seen('mcp.context7.com/mcp') < seen('synthetic-chat-6')
    assert 'synthetic-steer-short' not in values[0]
    items=live.history()['items']
    assert len(items)==before+3 and len(items[before]['guidance'])==1
    assert items[before]['guidance'][0]['state']=='accepted'
    assert cfg.setup.visible(live) is None
    assert submit(server,cfg,live,7,**args)==result
    print('OK: native turn/steer on the same turn, guide delivered, priority before queued chat, no duplicate turn')


def check_reminder(model, live, server, cfg, agents):
    from events.runtime import EventRuntime
    from probe_reminder import check

    def prepare_calls(actions):
        assert not model.calls
        model.calls = actions

    def owner(seq, text):
        ticket = submit(server, cfg, live, seq + 9, text=text)
        assert ticket['state'] == 'queued'
        return ticket['id']

    runtime = EventRuntime(cfg, live.enqueue)
    with patch.object(cfg.setup, 'applied_revision', lambda: runtime.applied_revision):
        check(runtime, live, prepare=prepare_calls, submit=owner,
              finish=lambda ident: completed_job(live, ident),
              click=lambda **args: workspace(args, cfg, live, agents, None))
    assert not model.calls


def main():
    with TemporaryDirectory() as tmp, patch.dict(os.environ), ThreadingHTTPServer(('127.0.0.1', 0), Echo) as model:
        model.received = []
        model.calls = []
        directory = Path(tmp).resolve()
        home = directory / 'codex-home'
        home.mkdir()
        os.environ['CODEX_HOME'] = str(home)
        for key in list(os.environ):
            if key.startswith(('OPENAI_', 'CODEX_APP_', 'CYBER_SECRETARY_')):
                os.environ.pop(key)
        os.environ['NO_PROXY'] = '127.0.0.1,localhost'
        cfg = ConfigStore(directory / 'data' / 'config.json')
        plan = json.loads((ROOT/'examples/minutes.json').read_text('utf-8'))
        doc = cfg.read()
        doc['secretary'].update(cwd=str(directory), modelProvider='echo', enabled=False, model='gpt-5.1-codex')
        cfg.save(doc)

        class EchoSession(CodexSession):
            def thread_params(self, settings, **kwargs):
                params = super().thread_params(settings, **kwargs)
                params['config'].update({'web_search':'disabled', 'model_providers.echo': dict(
                    name='Echo', base_url=f'http://127.0.0.1:{model.server_port}/v1',
                    wire_api='responses', requires_openai_auth=False, supports_websockets=False)})
                return params

        live = EchoSession(cfg, cfg.path.parent)
        agents = AgentTasks(cfg, cfg.path.parent)
        agents.secretary = live
        with make_server(cfg, None, 0, live, agents, 'mock-bridge') as server:
            live.agent_bridge = dict(url=f'http://127.0.0.1:{server.server_port}/api/agent-tools/call', token='mock-bridge')
            for service in (model, server):
                threading.Thread(target=service.serve_forever, daemon=True).start()
            try:
                live.start()
                if '--workflows' in sys.argv:
                    from probe_workflows import codex
                    codex(model, live, server, cfg, agents)
                    return
                first = completed(live, submit(server, cfg, live, 1))
                thread = live.thread_id
                assert thread and first['answer'] == 'local-echo-ok-1'
                second = completed(live, submit(server, cfg, live, 2))
                assert second['answer'] == 'local-echo-ok-2' and live.thread_id == thread
                context = json.dumps(model.received[-1])
                assert all(s in context for s in ('synthetic-chat-1', 'local-echo-ok-1', 'synthetic-chat-2',
                                                  'owner.message', thread))
                assert len(live.history()['items']) == 2
                assert live.tool_status()['state'] == 'connected'
                print('OK: two chat messages via the local HTTP API, one Codex thread, previous question and answer in context')
                before = cfg.read()
                model.calls = [('get_event_definition',dict(type='owner.message')),
                               ('inspect_setup',dict(example='minutes')),
                               ('propose_setup',dict(mode='create',baseRevision=before['revision'],plan=plan))]
                completed(live, submit(server,cfg,live,3))
                review = cfg.setup.visible(live)
                assert cfg.read()==before and review and review['state']=='ready', 'Missing review'
                assert 'awaiting_confirmation' in json.dumps(model.received[-1]['input'])
                result = cfg.setup.decide(live,dict(op='setupDecision',id=review['id'],threadId=thread,action='apply'))
                assert result['savedRevision']==before['revision']+1
                expected=prepare(before,plan)
                for s in expected['subscriptions']:
                    if s['id'] in ('notes-check','notes-feedback'):
                        s['autoTools']=['send_inbox_message']
                assert cfg.read()==dict(expected,revision=result['savedRevision'])
                print('OK: native tools, proposal, matching samples, explicit confirmation and saved configuration')
                model.calls = [('get_event_definition',dict(type='manual.request')),
                               ('send_inbox_message',dict(kind='action',title='请核对会议纪要',purpose='minutes',
                                 caseKey='sample-meeting',requestKey='echo-delivery-01',
                                 body='模拟纪要，周五演示',choices=['无误','需修改']))]
                ticket = workspace(dict(op='manualRequest', sourceId='notes', requestKey='echo-0001',
                                        text='synthetic-meeting-note'), cfg, live, agents, None)
                completed(live, ticket)
                assert 'synthetic-meeting-note' in json.dumps(model.received[-1]) and live.thread_id == thread
                deadline=time.monotonic()+20
                status=live.tool_status()
                while status['state']=='pending' and time.monotonic()<deadline:
                    time.sleep(.2)
                    status=live.tool_status()
                assert status['state']=='connected' and 'send_inbox_message' in json.dumps(status), status['state']
                assert not model.calls and cfg.mailbox.listing()['unread']==1
                with cfg.mailbox.db() as db:
                    row=db.execute('SELECT id FROM letters').fetchone()
                letter=cfg.mailbox.detail(row[0])
                assert letter['body']=='模拟纪要，周五演示' and letter['state']=='pending'
                print('OK: same Codex thread reloaded the new tool and delivered one local inbox message')
                without_auto=cfg.read()
                for sub in without_auto['subscriptions']:
                    if sub['id']=='notes-check':
                        sub['autoTools']=[]
                cfg.save(without_auto)
                model.calls = [('get_event_definition',dict(type='manual.request')),
                               ('send_inbox_message',dict(kind='notice',title='本机逐次确认',purpose='minutes',
                                caseKey='sample-request',requestKey='echo-delivery-02',body='仅测试本机确认'))]
                ticket=workspace(dict(op='manualRequest', sourceId='notes', requestKey='echo-0002',
                                      text='synthetic-second-note'), cfg, live, agents, None)
                decisions=[]
                def approve_local(requests):
                    request,=requests
                    params=request['params']
                    meta=params['_meta']
                    assert (request['method']=='mcpServer/elicitation/request' and params['serverName']=='secretary_events'
                            and meta['tool_name']=='send_inbox_message' and meta['tool_params']['requestKey']=='echo-delivery-02'
                            and params['threadId']==thread and not decisions)
                    result=dict(threadId=thread,turnId=params['turnId'],tool=meta['tool_name'],decision='accept')
                    port=server.server_port
                    client=HTTPConnection('127.0.0.1',port,timeout=4)
                    try:
                        client.request('POST','/api/secretary/respond',json.dumps(dict(id=request['id'],response=result)),
                            {'Content-Type':'application/json','Origin':f'http://127.0.0.1:{port}',
                             'X-Event-Config':'1','Sec-Fetch-Site':'same-origin'})
                        response=client.getresponse()
                        assert response.status==200 and json.loads(response.read())['ok']
                    finally:
                        client.close()
                    decisions.append(result)
                completed(live, ticket, approve_local)
                assert len(decisions)==1 and cfg.mailbox.listing()['unread']==2 and live.thread_id==thread
                print('OK: manual mode required one in-page approval and delivered one more test letter')
                check_live_steering(model,live,server,cfg)
                check_choices(model,live,server,cfg)
                if '--reminder' in sys.argv:
                    check_reminder(model, live, server, cfg, agents)
            finally:
                live.close()
                server.shutdown()
                model.shutdown()


if __name__ == '__main__':
    main()
