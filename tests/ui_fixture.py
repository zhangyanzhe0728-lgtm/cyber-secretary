"""浏览器测试专用工作台。模拟外部进程边界，使用合成消息和临时目录。"""
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import Mock, patch
from urllib.request import Request, build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import main
from sessions.codex import CodexConnection, CodexSession
from sessions.agent_cli import Cancelled, ConnectionIssue
from sessions.codebuddy import CodeBuddy
from vendor import codex as distribution
from directory_fixture import Directory, alternative_guide


class LocalLogin:
    """只模拟本机 CLI、下载和浏览器回调。接入状态、接口和工作台使用正式实现。"""
    installed = False
    logged_in = False
    installs = 0
    logins = 0
    opens = 0
    session = None

    def install(self, cancel, progress):
        self.installs += 1
        progress(46)
        if self.installs == 1:
            cancel.wait(10)
            raise InterruptedError()
        if self.installs == 2:
            raise OSError('模拟中断')
        self.installed = True

    def open(self, url, new):
        assert url == 'https://auth.openai.com/example' and new == 2
        self.opens += 1
        if self.logins == 2 and self.opens == 2:
            self.logged_in = True
            self.session.login_completed(self.session.process, {'loginId':'test-2','success':True})
        return True


local_login = LocalLogin()


class ChatFixture(CodeBuddy):
    def __init__(self):
        self.case = os.environ.get('SECRETARY_UI_FIRST')
        self.available = self.case in ('both','slow','codebuddy','login','codexOnly','buddyOnly','limited') or (
            os.environ.get('SECRETARY_UI_CONNECTIONS') == '1' or os.environ.get('SECRETARY_UI_GUIDANCE') == '1')
        self.logged = self.available and self.case not in ('login', 'codexOnly')
        self.installer = self

    def current_package(self):
        return True

    def install(self, cancel, progress):
        progress(54)
        if cancel.wait(.65):
            raise InterruptedError()
        self.available = True

    def installed(self):
        return self.available

    def check(self):
        if not self.logged:
            raise ConnectionIssue('login')

    def check_access(self, cancel):
        self.check()

    def authorize(self, cancel):
        if cancel.wait(.8):
            raise InterruptedError()
        self.logged = True

    def run_turn(self, prompt, before_send, cancel, timeout, tools):
        doc = json.loads(prompt)
        assert 'Codex 专用草稿' not in prompt
        if doc['event']['data'].get('text') == '模拟发送前登录过期':
            if not getattr(self, 'expired', False):
                self.expired, self.logged = True, False
            self.check()
            before_send()
            bridge_call(tools.session, 'get_event_definition', type='owner.message')
            return '已收到重试。'
        before_send()
        if doc['event']['data'].get('text') == '模拟提交后连接中断':
            raise ConnectionIssue('protocol')
        if scenario:
            return simulate_scenario(tools.session, doc['event'])
        if os.environ.get('SECRETARY_UI_TOOL_TASKS') == '1':
            event = doc['event']
            if event['type']=='owner.message':
                simulate = simulate_guidance if os.environ.get('SECRETARY_UI_GUIDANCE') == '1' else simulate_setup
                return simulate(tools.session, event['data']['text'])
            bridge_call(tools.session, 'get_event_definition', type=event['type'])
            if event['type']=='dingtalk.message.received':
                assert event['data']['messageId']=='mock-message'
                options = dict(caseKey=event['id'], purpose='group-watch', title='项目协作群 · 上线时间',
                               body='程诺请你确认上线时间。')
            else:
                assert event['type'] == 'timer.tick'
                options = dict(caseKey=event['data']['slot'], purpose='weekly', title='周报提醒',
                               body='请整理本周工作并写周报。')
            receipt = bridge_call(tools.session, 'send_inbox_message', kind='notice',
                                  requestKey=event['id'], **options)
            assert receipt['status']=='sent'
            return '已将提醒发到站内信。'
        args = {'type': doc['event']['type']}
        assert tools.confirm('get_event_definition', args)
        tools.invoke('get_event_definition', args)
        if doc['event']['data']['text'] == '停止测试':
            if cancel.wait(25):
                raise Cancelled()
            raise AssertionError('缺少停止请求')
        if doc['history']:
            return '已按上次对话整理成一句话。'
        return '周三　小林提交初稿。周五　小周核对数据。'


class BrowserDirectory(Directory):
    def login(self, stop, active):
        if stop.wait(2.5):
            return False
        return super().login(stop, active)


def stream_start(stream):
    stream.inbox.put((stream, 'ready', None))
    stream.inbox.put((stream, 'transport', dict(state='connected')))
    when = '2030-01-01T00:00:00Z'
    message = dict(type=stream.event_type, conversation_id='c-101', message_id='mock-message',
                   sender_open_dingtalk_id='u-01', sender='程诺', content='请确认上线时间。', event_time=when)
    for msg in (dict(message, message_id='miss', content='收到'), message, message):
        stream.inbox.put((stream, 'message', (msg, when)))


def connect(session, timeout=60):
    if not local_login.installed:
        raise distribution.MissingCLI()
    local_login.session = session
    if session.process is None:
        session.process = Mock()
        session.process.poll.return_value = None


def prepare(session, settings):
    thread = 'test-thread' if session.identity_task_id == 'secretary' else 'test-child'
    if getattr(session, 'role_id', 'default') != 'default':
        thread += '-' + session.role_id
    session.thread_id = session.meta('threadId', thread)
    session.active_settings = settings
    session.process = Mock()
    session.process.poll.return_value = None


def bridge_call(session,name,**arguments):
    bridge = session.agent_bridge
    turn = getattr(session, 'active_turn', None)
    if turn:
        if not turn.confirm(name, arguments):
            raise Cancelled()
        if name=='send_inbox_message' and os.environ.get('SECRETARY_UI_ATTENTION')=='1':
            # 留出可重复的观察窗口，确认仅批准并未交付。
            for _ in range(600):
                if delivered.exists():
                    break
                time.sleep(.05)
            else:
                raise AssertionError('没有放行模拟投递')
            # 独立的多条消息交付。只写临时路由日志，核对时不能重发或替原会话做决定。
            journal = session.config.journal
            with journal.db() as db:
                db.execute("""INSERT INTO inbox(id,source,type,received,state,trace,matches,revision)
                      VALUES ('fixture-send','mock','manual.request',?,'queued','[]','[]',1)""",
                           (time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),))
            for i in range(1,5):
                key = 'reply-0'+str(i)
                journal.receipt('fixture-send', key, dict(requestKey=key, notice='合成记录 '+str(i),
                                                           status='unknown' if i==4 else 'sent'))
        bridge = dict(bridge, token=turn.token)
    request = Request(bridge['url'], data=json.dumps(dict(name=name,arguments=arguments)).encode(),
                      headers={'Content-Type':'application/json','X-Event-Config':'1',
                               'Authorization':'Bearer '+bridge['token']})
    with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
        return json.load(response)


def reminder_step(event, count, last):
    """三种助手共用一组隔离模型选择。试配、定时器和站内信走工作台服务。"""
    if not count:
        return 'get_event_definition', dict(type=event['type'])
    data = event['data']
    if event['type']=='timer.tick':
        if count>1:
            assert last['status']=='sent' and last['messageId']
            return '提醒已送至本人站内信。'
        # 等待前端验证入队状态，期间没有送达凭据。
        until = time.monotonic() + 20
        marker = delivered.with_name('allow-recurring') if data['schedule']=='核对进度' else delivered
        while not marker.exists() and time.monotonic() < until:
            time.sleep(.1)
        return 'send_inbox_message', dict(kind='notice', requestKey=event['id'], caseKey=data['slot'],
                purpose='reminder', title=data['schedule'], body='请记得' + data['schedule'] + '。原定时间 ' + data['slot'])
    assert event['type']=='owner.message'
    assert data['zone']
    if count==1:
        return 'inspect_setup', {}
    asking = data['text']=='三天后提醒我给小林发报价单'
    if count>2:
        if data['text']=='暂停核对进度':
            return '请核对要暂停的订阅。'
        return '请选一个时间。' if asking else '请核对这条站内信提醒。'
    if data['text']=='暂停核对进度':
        ident, = [s['id'] for s in last['subscriptions'] if s['name']=='核对进度']
        return 'propose_setup', dict(baseRevision=last['baseRevision'], mode='pause', ids=[ident])
    if asking:
        return 'propose_setup', dict(baseRevision=last['baseRevision'], mode='ask',
                    question='什么时候提醒你？', options=['下午六点', '晚上七点'])
    if data['text']=='每周三提醒我检查清单':
        schedule = dict(title='检查清单', days='3', time='20:00', missed='skip')
    elif data['text']=='每天 16:30 提醒我核对进度':
        schedule = dict(title='核对进度', days='1,2,3,4,5,6,7', time='16:30', missed='skip')
    else:
        times = {'下午六点':'18:00', '晚上七点':'19:00', '三天后 16:30 提醒我给小林发报价单':'16:30', '错过就跳过':'12:00'}
        schedule = dict(title='给小林发报价单', date=trigger.date().isoformat(), time=times[data['text']],
                        missed='skip' if data['text']=='错过就跳过' else 'latest')
    return 'propose_setup', dict(baseRevision=last['baseRevision'], mode='schedule',
                                 schedule=dict(schedule, zone='Asia/Shanghai'))


def workflow_step(event, count, last):
    """仅替代模型的决策。流程卡、接收范围、试配与原信更新走工作台服务。"""
    if not count:
        return 'get_event_definition', dict(type=event['type'])
    from integrations.workflows import examples
    sample = next(item for item in examples() if item['id']=='minutes')
    steps = {s['id']: s for s in sample['demo']}
    if event['type'] == 'owner.message':
        text = event['data']['text']
        if text in (steps['first']['event'], steps['group']['event']):
            step = next(s for s in steps.values() if text == s['event'])
            return step['body'] + ' ' + step['evidence']
        if count == 1:
            return 'inspect_setup', {}
        if count == 2:
            text = event['data']['text']
            params = dict(baseRevision=last['baseRevision'], mode='workflow')
            if text == '请帮我改通知':
                params.update(workflow='writing', answers=dict(name='例会通知'))
            elif text == '请优先评审交互':
                params.update(workflow='review', answers=dict(focus='interaction'))
            elif text in (steps['group']['intent'], steps['people']['event']):
                params.update(workflow=sample['id'], answers=dict(layout='owner'))
            return 'propose_setup', params
        if last.get('status') in ('awaiting_confirmation','unchanged'):
            return last['note']
        return '可以先体验示例，再按需要配置。'
    assert event['type'] in ('manual.request', 'inbox.responded')
    if count == 1:
        return 'ext_local_read_case', {}
    if count == 2:
        if (event['data'].get('text') in (steps['second-group']['event'],steps['fixed-group']['event'])
                or event['data'].get('choice') == steps['done']['event'].rstrip('。')):
            phase = 'done' if last['canComplete'] else 'fixed-group' if last['case'] else 'second-group'
            step = steps[phase]
            body = step['body'] + (' '+step['evidence'] if not last['case'] else '')
            state = 'done' if last['canComplete'] else 'attention' if last['case'] else 'working'
            return 'ext_local_update_case', dict(receipt=last['receipt'], title=step['title'],body=body,state=state)
        if last['canComplete']:
            state, body = 'done', '你已确认这份通知。'
        elif not last['case']:
            state, body = 'attention', '各位同事，例会安排在周三上午。'
        elif event['data']['text'] == '改到下午':
            state, body = 'working', '请补充具体时间。'
        else:
            state, body = 'attention', '各位同事，例会改到周三下午三点。'
        return 'ext_local_update_case', dict(receipt=last['receipt'], title='例会通知', body=body, state=state)
    assert last['messageId'] and last['version']
    return '已更新原信。'


def simulate_scenario(session, event):
    value = None
    for count in range(4):
        step = scenario(event, count, value)
        if isinstance(step, str):
            return step
        name, arguments = step
        value = bridge_call(session, name, **arguments)


def model_scenario(prompt, count, messages):
    step = scenario(prompt['event'], count, json.loads(messages[-1]['content']) if count else None)
    return None if isinstance(step, str) else step


def simulate_setup(session, message):
    """只在测试里模拟模型的选项和工具参数。工具认证、试配、保存走正式服务。"""
    def call(name, **arguments):
        return bridge_call(session,name,**arguments)

    call('get_event_definition',type='owner.message')
    state = call('inspect_setup', example='weekly')
    if message=='请配置协作摘要':
        assert 'digest' in state['connectionGuides']
        call('propose_setup',baseRevision=state['baseRevision'],mode='connect',guide='digest')
        return '请确认授权，选择需要的摘要格式和接收范围。'
    if message=='帮我盯一下钉钉群的消息。':
        call('propose_setup',baseRevision=state['baseRevision'],mode='connect',guide='group-inbox')
        return '可以。先连接要使用的账号，接下来我会帮你选群、筛选消息，再用示例检查。'
    if message=='每周提醒我写周报':
        return '每周几、几点提醒？我建议用北京时间，只发站内信。如果电脑关机，错过就跳过，可以吗？'
    if message=='帮我接入 GitLab':
        call('propose_setup',baseRevision=state['baseRevision'],mode='connect',connector='gitlab')
        return '请在这里连接需要查看的项目，令牌只放在本机环境变量里。'
    if message=='暂停周报提醒':
        call('propose_setup',baseRevision=state['baseRevision'],mode='pause',ids=['weekly-reminder'])
        return '请核对要暂停的订阅。'
    plan = state['example']
    if message=='改成周四，其他不变':
        plan=state['recent']['previousRequest']['plan']
        plan['sources'][0]['config']['days']='4'
        for sample in plan['samples']:
            sample['event']['data']['slot']='2030-01-03T16:30:00+08:00'
    plan['subscriptions'][0]['name']='周报提醒'
    plan['subscriptions'][0]['rules'][0]['rules'][0]=('调用 send_inbox_message。kind=notice，purpose=weekly，'
        'caseKey 取 data.slot，requestKey 取本次事件 id。标题“周报提醒”，正文“请整理本周工作并写周报”。')
    receipt=call('propose_setup',baseRevision=state['baseRevision'],mode='create',plan=plan)
    assert receipt['status']=='awaiting_confirmation'
    return '已用两个样本试配。只有这个定时计划会触发提醒，不会向其他人发送消息。请核对下方方案。'


def simulate_guidance(session, text):
    """只由 --guidance 夹具选择工具。测试用文字不在运行代码中匹配。"""
    def call(name, **args):
        return bridge_call(session, name, **args)
    call('get_event_definition', type='owner.message')
    state = call('inspect_setup')
    def propose(mode, **args):
        return call('propose_setup', mode=mode, baseRevision=state['baseRevision'], **args)
    if text in ('帮我确定两个偏好','按照建议'):
        first = '先确认第一次提醒的时间？'
        second = '再确认后续提醒的频率？'
        if text=='按照建议' and state['recent']['previousRequest']['question']==second:
            return '已收到两次选择。'
        propose('ask',question=first if text!='按照建议' else second,options=['按照建议','另选'])
        return '请确认这次偏好。'
    if text=='帮我盯着项目协作群里程诺的消息，发站内信给我。':
        assert 'group-inbox' in state['knowledge']
        note = call('inspect_setup', topic='group-inbox')
        assert '站内信' in note['reference']
        fields = state['connectionGuides']['group-inbox']['prefill']
        choices = [fields['condition']['choices'][key] for key in ('mention','keyword','any')]
        assert propose('ask', question='程诺发的哪些消息需要提醒你？', options=choices)['status']=='awaiting_answer'
        return '我会把提醒发到你的站内信。还需要确定消息范围。'
    if text=='仅 @我':
        assert state['recent']['previousRequest']['mode']=='ask'
        propose('connect', guide='group-inbox', prefill=dict(group='项目协作群',senders=['程诺'],
                                                            condition='mention',action='notice'))
        return '只在程诺 @你时提醒。请核对钉钉账号、群和成员。'
    if text=='每次给你会议纪要时，帮我整理。':
        propose('ask', question='每次需要整理哪些内容？', options=['决定事项','负责人','截止时间'], multiple=True)
        return '我可以把每次提交的纪要整理成一份清单。'
    if text=='负责人、截止时间，缺失的标为待确认':
        assert state['recent']['previousRequest']['multiple']
        plan = call('inspect_setup',example='minutes')['example']
        plan['subscriptions'][0]['rules'][0]['rules'].append(text)
        propose('create', plan=plan)
        return '请核对这份试配方案。'
    if text=='帮我自动调节台灯的亮度。':
        assert not any('台灯' in topic for topic in state['knowledge'].values())
        return '当前没有能控制台灯的工具。建议先在设备自带的应用里设置亮度计划。'
    raise AssertionError(text)


def respond(session, method, params, timeout=None):
    if method == 'account/read':
        if os.environ.get('SECRETARY_UI_FIRST')=='slow':
            time.sleep(3.6)
        return dict(account=dict(type='chatgpt',planType='plus') if local_login.logged_in else None,
                    requiresOpenaiAuth=True)
    if method == 'account/rateLimits/read':
        used = 100 if os.environ.get('SECRETARY_UI_FIRST')=='limited' else 28
        return {'rateLimits':{'primary':{'usedPercent':used}}}
    if method == 'account/login/start':
        local_login.logins += 1
        local_login.opens = 0
        return dict(type='chatgpt',loginId=f'test-{local_login.logins}',authUrl='https://auth.openai.com/example')
    if method == 'account/login/cancel':
        return {'status':'canceled'}
    if method=='turn/steer':
        assert params['threadId']==session.thread_id and params['expectedTurnId']==session.turn_id
        assert '只保留三点' in params['input'][0]['text']
        finish(session,session.turn_id,'好的，这份简报只保留三点。')
        return dict(turnId=params['expectedTurnId'])
    if method=='turn/interrupt':
        assert params['threadId']==session.thread_id and params['turnId']==session.turn_id
        session.notifications.put(dict(method='turn/completed', params=dict(threadId=session.thread_id,
                                         turn=dict(id=session.turn_id, status='interrupted'))))
        return {}
    if method == 'thread/loaded/list':
        return dict(data=[session.thread_id])
    if method in ('model/list', 'mcpServerStatus/list'):
        return dict(data=[])
    assert method == 'turn/start' and params['threadId'] == session.thread_id
    event = json.loads(params['input'][0]['text'])
    turn = event['id']
    if scenario:
        finish(session,turn,simulate_scenario(session,event))
        return dict(turn=dict(id=turn))
    if event['type']=='dingtalk.message.received':
        assert event['data']['messageId']=='mock-message'
        bridge_call(session,'get_event_definition',type=event['type'])
        result=bridge_call(session,'send_inbox_message',kind='notice',requestKey=turn,caseKey=turn,
                           purpose='group-watch',title='项目协作群 · 上线时间',body='程诺请你确认上线时间。')
        assert result['status']=='sent'
        finish(session,turn,'已将待办发到站内信。')
        return dict(turn=dict(id=turn))
    if event['type']=='agent.message':
        finish(session,turn,'第一轮已完成。还需要补一份材料，等待下一轮核对。')
        return dict(turn=dict(id=turn))
    if event['type']=='manual.request':
        bridge_call(session,'get_event_definition',type='manual.request')
        if os.environ.get('SECRETARY_UI_DELIVERY')=='1':
            args=dict(kind='notice',purpose='fixture',title='事件通知',caseKey=turn,requestKey=turn,body=event['data']['text'])
        else:
            bridge_call(session,'inspect_note',callerTaskId='secretary',callerThreadId=session.thread_id,
                        message='核对项目交付清单',requestKey='task-'+turn)
            args=dict(kind='notice',purpose='note',title='核对进度',caseKey=turn,requestKey=turn,body='已提交清单核对任务。')
        session.requests['0']=dict(id=0,method='mcpServer/elicitation/request',params={
            'threadId':session.thread_id,'turnId':turn,'serverName':'secretary_events','mode':'form',
            '_meta':dict(codex_approval_kind='mcp_tool_call',tool_name='send_inbox_message',tool_params=args,
                         tool_description='将本次进度发送给本人。'),'requestedSchema':dict(type='object',properties={})})
        session.fixture_question=session.requests['0']['params']
        return dict(turn=dict(id=turn))
    assert event['type']=='owner.message'
    if os.environ.get('SECRETARY_UI_GUIDANCE')=='1':
        if event['data']['text']=='询问格式':
            session.requests['9']=dict(id=9,method='item/tool/requestUserInput',params={
                'threadId':session.thread_id,'turnId':turn, 'itemId':'question','isBlocking':True,
                'questions':[dict(id='format',header='格式',question='怎样呈现？',
                    options=[dict(label='要点',description='便于浏览'),dict(label='段落',description='连续说明')]),
                    dict(id='note',header='补充',question='补充说明',options=None),
                    dict(id='local',header='本机',question='授权方式',isSecret=True)]})
            session.fixture_question=session.requests['9']['params']
        else:
            finish(session,turn,simulate_guidance(session, event['data']['text']))
        return dict(turn=dict(id=turn))
    if event['data']['text']=='请帮我整理本周进展，写成一份简报。':
        return dict(turn=dict(id=turn))
    if event['data']['text']=='你能做什么？':
        bridge_call(session,'get_event_definition',type='owner.message')
        data=bridge_call(session,'inspect_setup',example='guide')
        assert 'mcp.context7.com/mcp' in data['guide'] and '会议纪要' in data['guide']
        finish(session,turn,'我可以帮你整理会议纪要、提取待办，或每周五发站内信提醒你写周报。接入钉钉后，还可以帮你留意群里提到你的消息。')
        return dict(turn=dict(id=turn))
    text = ('可以，发来你这周完成的工作、遇到的问题和下周的计划，我来帮你整理成周报。'
            if '周报' in event['data']['text'] else '收到，我会按这个要求整理。')
    if event['data']['text'] in ('每周提醒我写周报','周五下午四点半，按你说的办','每周五 16:30 提醒我写周报。用北京时间，只发站内信，错过跳过。','改成周四，其他不变','暂停周报提醒','帮我接入 GitLab','帮我盯一下钉钉群的消息。','请配置协作摘要'):
        text = simulate_setup(session, event['data']['text'])
    finish(session,turn,text)
    return dict(turn=dict(id=turn))


def approve(session,message):
    # 客户端持有发出的请求。工作台要在传输前消费请求，工具回调时仍需读取实际配置。
    assert str(message['id']) not in session.requests
    params=session.fixture_question
    if message['id']==9:
        assert message['result']['answers']=={'format':{'answers':['要点，最多三项']},'note':{'answers':['仅内部使用']},
                                             'local':{'answers':['本机处理']}}
        finish(session,params['turnId'],'已收到格式要求。')
        return
    assert message['id']==0 and message['result']==dict(action='accept',content={})
    result=bridge_call(session,'send_inbox_message',**params['_meta']['tool_params'])
    assert result['status']=='sent'
    finish(session,params['turnId'],'已发往站内信。' if os.environ.get('SECRETARY_UI_DELIVERY')=='1'
           else '第一轮核对已委派，进度已发往站内信。')


def finish(session,turn,text):
    reply = dict(type='agentMessage', text=text, id='answer')
    session.notifications.put(dict(method='item/completed', params=dict(threadId=session.thread_id, turnId=turn, item=reply)))
    session.notifications.put(dict(method='turn/completed', params=dict(threadId=session.thread_id,
                                                                        turn=dict(id=turn, status='completed'))))


if __name__ == '__main__':
    reminders = os.environ.get('SECRETARY_UI_REMINDERS') == '1'
    workflows = os.environ.get('SECRETARY_UI_WORKFLOWS') == '1'
    scenario = workflow_step if workflows else reminder_step if reminders else None
    if '--config' not in sys.argv or Path(sys.argv[sys.argv.index('--config') + 1]).exists():
        raise SystemExit('仅允许使用全新的测试配置')
    if os.environ.get('SECRETARY_UI_CONTROL') == 'stdin':
        import _thread
        import threading
        def wait_for_parent():
            sys.stdin.read()
            _thread.interrupt_main()
        threading.Thread(target=wait_for_parent, daemon=True).start()
    directory = nullcontext()
    if os.environ.get('SECRETARY_UI_GROUP_WATCH') == '1':
        folder = Path(sys.argv[sys.argv.index('--config') + 1]).parent / 'guides'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'digest.json').write_text(json.dumps(alternative_guide()), encoding='utf-8')
        if os.environ.get('SECRETARY_UI_FIRST') != 'codebuddy':
            local_login.installed = local_login.logged_in = True
        demo = BrowserDirectory()
        demo.installed = demo.logged_in = False
        directory = demo.mocks()
        directory.enter_context(patch('integrations.dingtalk.DingTalkStream.start', stream_start))
    if workflows:
        from dataclasses import replace
        from events import adapters
        demo = BrowserDirectory()
        demo.installed = demo.logged_in = False
        directory = demo.mocks()
        # 浏览器只核对来源、试配结果与确认后的授权，不连接任何项目或消息流。
        directory.enter_context(patch.dict(os.environ, SECRETARY_UI_PROJECT='offline-fixture-only'))
        directory.enter_context(patch.dict(adapters.sources, gitlab=replace(adapters.sources['gitlab'], poll=lambda *_: ())))
        directory.enter_context(patch('integrations.gitlab_reader._client', side_effect=AssertionError('仅试配，不访问项目')))
    if os.environ.get('SECRETARY_UI_MODEL') == '1':
        from probe_model import serve_model, MemoryVault
        if not isinstance(directory, ExitStack):
            directory = ExitStack()
        directory.enter_context(patch('sessions.model_store.SystemVault', return_value=MemoryVault()))
        model = serve_model(directory)
        if scenario:
            model.next_call = model_scenario
        model.secret = 'browser-fixture-only'
        print('MODEL_PORT=' + str(model.server_port), flush=True)
    if reminders or os.environ.get('SECRETARY_UI_TOOL_TASKS') == '1':
        from datetime import datetime, timedelta
        if reminders:
            from zoneinfo import ZoneInfo
            trigger = (datetime.now(ZoneInfo('Asia/Shanghai')) + timedelta(days=3)).replace(hour=16,minute=30,second=15)
            delivered = Path(sys.argv[sys.argv.index('--config') + 1]).parent / 'allow-delivery'
        class TestClock:
            @staticmethod
            def now(tz):
                if reminders:
                    return trigger.astimezone(tz)
                return datetime(2030, 1, 4, 8, 30, 15, tzinfo=tz)
        import events.adapters
        events.adapters.datetime = TestClock
    connections = os.environ.get('SECRETARY_UI_CONNECTIONS') == '1'
    if os.environ.get('SECRETARY_UI_DELIVERY')=='1':
        import guide
        from configuration import ConfigStore
        cfg=ConfigStore(Path(sys.argv[sys.argv.index('--config')+1]))
        plan=json.loads((guide.ROOT/'examples/delivery.json').read_text('utf-8'))
        doc=guide.prepare(cfg.read(),plan)
        doc['secretary']['enabled']=True
        cfg.save(doc)
    if os.environ.get('SECRETARY_UI_ATTENTION')=='1':
        from configuration import ConfigStore
        from inbox import threads
        path = Path(sys.argv[sys.argv.index('--config')+1])
        delivered = path.parent/'allow-delivery'
        # 和实际工作台一样先创建配置与事件库，再准备合成信件。
        box = ConfigStore(path).mailbox
        for key, title, body, label in [
            ('build', '流水线 #42 · 等待重试', '打包失败，同一条流水线重试后会在这里更新。', ''),
            ('review', '合并请求 !83 · 等待复审', '还有两处问题，等待提交人再次请求评审。', ''),
            ('draft', '周四分享会通知', '本周四下午 2 点，项目组将举行半小时的分享会，欢迎参加。', '确认定稿')]:
            threads.write(box, 'test-'+key, 'event-'+key, '示例项目', purpose='example', case_key=key,
                          request_key=key, title=title, state='attention', expected='', body=body,
                          resource_version='1', confirm_label=label)
    first = os.environ.get('SECRETARY_UI_FIRST')
    if connections or first in ('both','slow','codexOnly','limited'):
        local_login.installed = local_login.logged_in = True
    elif first == 'buddyOnly':
        local_login.installed = True
    with (directory, patch('sessions.codex.codex_command', return_value=['mock'],
                           side_effect=distribution.MissingCLI if first in ('empty','codebuddy','login') else None),
          patch('sessions.codebuddy.CodeBuddy', ChatFixture),
          patch.object(distribution, 'current_package', return_value=distribution.PACKAGES['win32','x64']),
          patch.object(distribution, 'install', local_login.install),
          patch('sessions.first_use.webbrowser.open',local_login.open),
          patch.object(CodexSession, 'prepare_thread', prepare),
          patch.object(CodexConnection, 'connect', connect),
          patch.object(CodexSession, 'send', approve),
          patch.object(CodexConnection, 'rpc', respond)):
        main()
