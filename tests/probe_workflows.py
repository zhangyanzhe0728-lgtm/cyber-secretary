"""内置流程的隔离联调。运行本文件验证纯模型 API，另两种助手通过各自探针的 --workflows 运行。"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __package__:
    from . import probe_codebuddy as cases
    from .test_gitlab_reader import gitlab_stub, source as project, update
    from .test_stream import document
else:
    import probe_codebuddy as cases
    from test_gitlab_reader import gitlab_stub, source as project, update
    from test_stream import document

import guide
from events import adapters
from events.impl.dingtalk import DingTalkAccount, DingTalkSource
from integrations import workflows
from integrations.dingtalk import DingTalkReceiver

READ, UPDATE = 'ext_local_read_case', 'ext_local_update_case'


def codex(model, live, server, cfg, agents):
    from events.runtime import EventRuntime
    from probe_local import completed_job, submit, tool_result
    from web.workspace import workspace

    def prepare(decide, decline):
        # Responses API 包含此前各轮记录。仅提取本轮最新的 MCP 工具结果。
        first = len(model.received)

        def step(items):
            if len(model.received) == first + 1 + decline:
                return None  # 原生拒绝回执可能是客户端说明，并非 JSON 工具结果。
            if len(model.received) == first + 1:
                return decide(None)
            output = next(m['output'] for m in reversed(items) if m.get('type') == 'function_call_output')
            try:
                value = tool_result(output)
            except ValueError:
                print('Codex 模拟回执缺少 JSON', repr(output)[:180], flush=True)
                return None
            return decide(value)

        model.workflow = step

    def owner(seq, text):
        ticket = submit(server, cfg, live, seq, text=text)
        assert ticket['state'] == 'queued'
        return ticket['id']

    runtime = EventRuntime(cfg, live.enqueue)
    with patch.object(cfg.setup, 'applied_revision', lambda: runtime.applied_revision):
        check(runtime, live, prepare=prepare, submit=owner,
              finish=lambda ident: completed_job(live, ident),
              respond=lambda **args: cases.Workspace.post(SimpleNamespace(server=server), 'secretary/respond', args),
              click=lambda **args: workspace(args, cfg, live, agents, None))
    assert not model.calls


def chat(app, model):
    def prepare(decide, decline):
        def step(prompt, count, messages):
            if prompt['event']['type'] != 'owner.message':
                assert not prompt['history']
            if count != decline:
                return decide(cases.tool_result(messages[-1]) if count else None)
        model.next_call = step

    check(app.runtime, app.chat, prepare=prepare,
          submit=lambda seq, text: app.submit('fixture-workflow-' + str(seq), text),
          respond=lambda **args: app.post('secretary/respond', dict(selection=app.hub.selection, **args)),
          finish=app.finish, click=app.click)
    assert app.hub.processor() is app.chat and not app.main.history()['items']
    assert not app.agents.turn_bridges


def check(runtime, session, *, prepare, submit, finish, click, respond):
    cfg = runtime.config
    seed = document()
    ding = seed['sources'][0]
    group = ding['config']['conversations'][0]
    group.update(onlyAtMe=True, senders=[dict(id='member', name='示例成员')])
    merge = project()
    pipe = dict(project('pipelines'), id='checks', name='示例流水线')
    doc = cfg.read()
    doc['dingtalk'] = seed['dingtalk']
    doc['sources'].extend([ding, merge, pipe])
    cfg.save(doc)
    initial = cfg.mailbox.listing()['total']

    def pending():
        items = click(op='inbox', action='list')
        counts = click(op='inbox', action='counts')
        assert counts == {k:v for k,v in items.items() if k!='items'}
        assert counts['pending'] == sum(row['section']=='mine' for row in items['items'])
        return items['items']

    def run(kind, send, *actions, decline=False):
        # 让每个模拟模型从真实工具响应取 baseRevision / receipt，不走测试捷径。
        steps = [('get_event_definition', dict(type=kind)), *actions]
        answers, errors = [], []

        def decide(value):
            if value is not None:
                answers.append(value)
            if len(answers) == len(steps):
                return None
            name, args = steps[len(answers)]
            try:
                return name, args(value) if callable(args) else args
            except Exception as exc:
                errors.append(exc)
                return None

        prepare(decide, len(steps) if decline else -1)
        ident = send()
        if decline:
            # 允许 CLI 以取消或正常结束回应拒绝，拒绝的工具不得进入调度器。
            def settled():
                status = next(r['status'] for r in session.history()['items'] if r['id'] == ident)
                return status if status not in ('pending', 'running') else None
            status = cases.wait(settled)
            assert status in ('completed', 'stopped'), status
            steps.pop()
        else:
            finish(ident)
        with cfg.journal.db() as db:
            actual = [tuple(row) for row in db.execute(
                'SELECT name,state FROM attempts WHERE id=? ORDER BY rowid', (ident,))]
        assert actual == [(name, 'ok') for name, _ in steps], (kind, actual, errors)
        assert not errors and len(answers) == len(steps), (kind, errors)
        assert answers[0]['type'] == kind and ident in answers[0]['matchedVersions']
        assert 'offline-fixture-only' not in cases.dump(answers)
        return answers[-2:]

    def enable(seq, key, text, answers, prefill):
        # 使用公开配置中的可编辑需求，补上本轮的具体偏好。示例分支和回执不进入本人消息。
        text = next(d['intent'] for d in workflows.examples() if d['id'] == key) + text
        def propose(lookup):
            assert key in [item['id'] for item in lookup['workflows']]
            return dict(mode='workflow', workflow=key, baseRevision=lookup['baseRevision'], answers=prefill)

        before = cfg.read()['subscriptions']
        _, opening = run('owner.message', lambda: submit(seq, text),
                         ('inspect_setup', {}), ('propose_setup', propose))
        assert opening['status'] == 'workflow_preview'
        assert [r['event']['data']['text'] for r in session.history()['items']
                if r['event']['type'] == 'owner.message'].count(text) == 1
        card = cfg.setup.visible(session)
        assert card['mode'] == 'workflow' and card['workflow'] == key and card['answers'] == prefill
        original = [m for m in pending() if m.get('target', {}).get('kind')=='setup']
        assert len(original)==1 and original[0]['section']=='mine'
        fields = next(item['fields'] for item in card['workflows'] if item['id'] == key)
        for f in fields:
            if f['kind'] == 'select':
                assert answers[f['name']] in {o['value'] for o in f['options']}
        base = cfg.read()
        assert base['subscriptions'] == before
        args = dict(op='setupDecision', threadId=session.thread_id)
        updated = click(**args, id=card['id'], action='prepareWorkflow', workflow=key, answers=answers)
        review = cfg.setup.visible(session)
        assert review['mode'] == 'create' and review['state'] == 'ready' and not review['blockers'], review['blockers']
        assert review['id'] == updated['id'] != card['id'] and review['answers'] == answers
        changed = [m for m in pending() if m.get('target', {}).get('kind')=='setup']
        assert len(changed)==1 and changed[0]['id'] != original[0]['id']
        assert {item['matched'] for item in review['samples']} == {True, False}
        assert cfg.read() == base and cfg.mailbox.listing()['total'] == initial + seq - 1
        args.update(id=updated['id'], action='apply')
        saved = click(**args)
        assert saved == click(**args) and saved['savedRevision'] == base['revision'] + 1
        doc = cfg.read()
        runtime.apply(doc)
        assert cfg.setup.visible(session)['state'] == 'saved'
        assert not any(m.get('target', {}).get('kind')=='setup' for m in pending())
        assert doc['subscriptions'][:len(before)] == before
        selected = doc['subscriptions'][len(before):]
        assert len(selected) == len(review['subscriptions'])
        for sub in selected:
            assert sub['enabled'] and sub['delivery'] == 'internal'
            assert set(sub['tools']) == set(sub['autoTools']) == {READ, UPDATE}
        return selected

    def route(event, sub):
        assert cfg.journal.route(cfg.read(), event, runtime.event_handler) == ([sub['id']], 'queued')
        return event.id

    def business(kind, send, state, title, body, previous=None):
        def respond(facts):
            assert not facts['duplicate']
            if previous:
                assert facts['case']['messageId'] == previous['id']
                assert facts['case']['version'] == previous['version'] and facts['case']['body'] == previous['body']
            else:
                assert not facts['case']
            if state == 'done':
                assert facts['canComplete']
            return dict(receipt=facts['receipt'], state=state, title=title, body=body)

        facts, sent = run(kind, send, (READ, {}), (UPDATE, respond))
        assert sent['status'] == state
        letter = click(op='inbox', action='view', id=sent['messageId'])
        assert letter['version'] == sent['version'] and letter['state'] == state
        receipt = click(op='deliveryCheck', id=letter['latestEventId'])
        assert receipt['result'] == 'inbox', receipt['result']
        assert receipt['letters'][0]['id'] == letter['id']
        assert receipt['letters'][0]['seq'] == letter['sequence']
        assert bool(receipt['letters'][0]['confirmed']) == bool(state=='done' and letter['confirmLabel'])
        matches = [m for m in pending() if m['id']==letter['id']]
        assert len(matches)==1 and matches[0]['version']==letter['version']
        expected = 'closed' if state=='done' else 'mine' if letter['confirmLabel'] else 'following'
        assert matches[0]['section']==expected and letter['section']==expected
        if previous:
            assert letter['id'] == previous['id'] and letter['sequence'] == previous['sequence'] + 1
            assert letter['posts'][-1]['body'] == previous['body']
        else:
            assert letter['sequence'] == 1
        return facts, letter

    def reviews():
        kind = 'dingtalk.message.received'
        source = DingTalkSource(id=ding['id'], name=ding['name'], config=ding['config'])
        account = DingTalkAccount(**seed['dingtalk']['accounts'][0])
        receiver = DingTalkReceiver(source, None, account, seed['dingtalk']['global'], group)
        with gitlab_stub(merge) as calls:
            sub, = enable(1, 'review', '在群里明确请我评审时，侧重核对交互。',
                          dict(chat=ding['id'], project=merge['id'], focus='interaction'), dict(focus='interaction'))
            assert not calls and '交互和异常处理' in cases.dump(sub['rules'])

            def message(seq, text):
                when = '2030-01-01T10:00:00Z'
                data = dict(type=receiver.stream_type, conversation_id=group['id'], message_id=str(seq),
                            event_time=when, sender_open_dingtalk_id='member', content=text)
                return receiver.from_push(data, when)

            facts, first = business(kind, lambda: route(message(1, '@我 帮忙审一下订单服务 !42，尤其是重复下单的问题。'), sub), 'attention',
                                    '初审 !42', '提交时缺少重复点击保护。')
            assert facts['resource']['number'] == '42' and facts['resource']['complete']
            skipped = cfg.journal.route(cfg.read(), message(2, '!42 已改好'), runtime.event_handler)
            assert skipped == ([], 'unmatched'), skipped
            _, same = run(kind, lambda: route(message(3, '再审 !42'), sub), (READ, {}))
            assert same['duplicate'] and same['case']['version'] == first['version'] and 'receipt' not in same
        diff = '@@ -1 +1 @@\n-submit()\n+if (!pending) submit()\n'
        with gitlab_stub(merge, sha='d' * 40, diff=diff):
            facts, last = business(kind, lambda: route(message(4, '请复审 !42'), sub),
                                   'done', '复审 !42', '提交前已有重复点击保护。', first)
            assert facts['resource']['files'][0]['diff'] == diff
            assert first['resourceVersion'] != last['resourceVersion']
        assert cfg.mailbox.listing()['total'] == initial + 1
        print('通过 · 评审试配、进度过滤、同版本去重、新版本复审并更新原信', flush=True)
        return sub['id'], message

    def approvals(sid, message):
        # 撤销单个订阅的自动授权，保留全局本机工具和订阅内可用工具。
        active = cfg.read()
        sub = next(s for s in active['subscriptions'] if s['id'] == sid)
        sub['autoTools'] = []
        runtime.apply(cfg.save(active))
        saved = cfg.read()
        sub = next(s for s in saved['subscriptions'] if s['id'] == sid)
        assert set(sub['tools']) == {READ, UPDATE} and not sub['autoTools']
        assert {'read_case', 'update_case'} <= set(saved['extensions']['local'])
        total = cfg.mailbox.listing()['total']
        kind = sub['match']['type']

        def send(seq, decisions):
            ident = route(message(seq, '请评审 !43'), sub)

            def pending():
                state = session.snapshot()
                job = next(row for row in state['jobs'] if row['id'] == ident)
                assert job['status'] in ('pending', 'running'), (name, job['status'], len(calls))
                return state['requests']

            for name, decision in decisions:
                request, = cases.wait(pending)
                params = request['params']
                meta = params['_meta']
                assert request['method'] in ('mcpServer/elicitation/request', 'workspace/toolApproval')
                assert params['threadId'] == session.thread_id and params['turnId'] == session.turn_id
                assert meta['tool_name'] == name, (name, meta['tool_name'], len(calls))
                progress = click(op='deliveryCheck', id=ident)
                assert progress['result'] == 'authorize', progress['result']
                assert progress['job']['link']['kind'] == 'request'
                assert 'tool_params' not in str(progress)
                assert cfg.mailbox.listing()['total'] == total
                if name == READ:
                    assert not calls, '审批前已经读取 GitLab'
                else:
                    assert meta['tool_params']['receipt'] and any(c.url.path.endswith('/diffs') for c in calls)
                answer = dict(threadId=session.thread_id, turnId=params['turnId'], tool=name, decision=decision)
                assert respond(id=request['id'], response=answer)['ok']
            return ident

        with gitlab_stub(merge, number='43') as calls:
            run(kind, lambda: send(5, [(READ, 'decline')]), (READ, {}), decline=True)
            assert not calls and cfg.mailbox.listing()['total'] == total
        with gitlab_stub(merge, number='43') as calls:
            def change(facts):
                return dict(receipt=facts['receipt'], state='attention', title='初审 !43', body='待核实。')
            run(kind, lambda: send(6, [(READ, 'accept'), (UPDATE, 'decline')]),
                (READ, {}), (UPDATE, change), decline=True)
            assert cfg.mailbox.listing()['total'] == total
        with gitlab_stub(merge, number='43') as calls:
            facts, letter = business(kind, lambda: send(7, [(READ, 'accept'), (UPDATE, 'accept')]),
                                     'attention', '初审 !43', '待核实。')
            assert facts['resource']['number'] == '43' and letter['title'] == '初审 !43'
            assert cfg.mailbox.listing()['total'] == total + 1
        assert not session.snapshot()['requests']
        print('通过 · 取消自动授权后先审读取再审写入，拒读零请求，拒写零投递，下一轮分别同意才交付', flush=True)

    def pipeline():
        kind, branch = 'gitlab.pipeline', 'release'
        with gitlab_stub(pipe, ref=branch) as calls:
            sub, = enable(2, 'pipeline', '跟进 release 分支的流水线失败。',
                          dict(project=pipe['id'], branch=branch, logs='excerpt'), dict(branch=branch))
            assert not calls and sub['caseBinding']['includeLogs']

            def event(state):
                data = update(state=state, title=branch)['data']
                now = datetime.now(timezone.utc)
                return adapters.make_event(pipe, kind, [data['url'], state], now.isoformat(), now, data)

            facts, first = business(kind, lambda: route(event('failed'), sub), 'attention',
                                    '流水线 #42 失败', 'checkout-test 断言失败，期望 90，实际 100。')
            assert not facts['canComplete'] and facts['resource']['jobs'][0]['diagnostics'][0] == 'AssertionError'
        with gitlab_stub(pipe, ref=branch, state='success') as calls:
            facts, last = business(kind, lambda: route(event('success'), sub), 'done',
                                   '流水线 #42 已恢复', '同一流水线重试已通过。', first)
            assert facts['resource']['state'] == 'success' and not any('jobs' in c.url.path for c in calls)
            assert last['resourceVersion'] != first['resourceVersion']
        assert cfg.mailbox.listing()['total'] == initial + 2
        print('通过 · 失败试配、授权日志摘要、同一流水线恢复并更新原信', flush=True)

    def writing():
        entry, reply = enable(3, 'writing', '帮我整理通知，正式精炼，等我定稿。',
                              dict(name='分享会', tone='formal'), dict(tone='formal'))
        assert '正式精炼' in cases.dump(entry['rules']) and reply['caseBinding']['originSubscriptionId'] == entry['id']

        def submit_text():
            return click(op='manualRequest', sourceId=entry['match']['sourceId'],
                         text='周四下午三点开分享会。', requestKey='fixture-first-draft')['id']

        def feedback(letter, **fields):
            answer = dict(id=letter['id'], version=letter['version'],
                          requestKey='fixture-feedback-' + str(letter['sequence']), **fields)
            response = click(op='inbox', action='respond', response=answer)
            assert response['delivery'] == 'queued'
            return response['eventId']

        title = '分享会通知'
        facts, first = business('manual.request', submit_text, 'attention', title, '周四 15 点举行分享会。')
        assert not facts['canComplete'] and first['choices'] == ['确认定稿']
        facts, revised = business('inbox.responded', lambda: feedback(first, text='改为周五。'),
                                  'attention', title, '周五 15 点举行分享会。', first)
        assert not facts['canComplete'] and revised['body'] != first['body']
        _, final = business('inbox.responded', lambda: feedback(revised, choice=revised['choices'][0]),
                            'done', title, '已按本人确认定稿。', revised)
        assert final['body'] == revised['body'] and final['result'] == '已按本人确认定稿。'
        assert len(final['posts']) == 2 and cfg.mailbox.listing()['total'] == initial + 3
        print('通过 · 文稿试配、提交、按反馈改稿、本人确认当前稿，原文和历史版本保留', flush=True)

    def reuse():
        # 与其他流程一样，只模拟模型决策。模板、配置卡、任务、授权和原信均使用本次工作台。
        base = cfg.read()
        total = cfg.mailbox.listing()['total']
        sample = next(d for d in workflows.examples() if d['id']=='minutes')
        first = sample['demo'][0]['event']
        for seq, text in enumerate((first, '改按负责人分组。'), start=31):
            rules, = run('owner.message', lambda: submit(seq, text))
            assert '一次性' in cases.dump(rules['handlingRules'])
            assert cfg.setup.visible(session) is None
        assert cfg.read()==base and cfg.mailbox.listing()['total']==total
        choice = dict(layout='owner')
        proposal = dict(mode='workflow', workflow=sample['id'], answers=choice)

        def topic(lookup):
            assert lookup['baseRevision']==base['revision']
            item = next(w for w in lookup['workflows'] if w['id']==sample['id'])
            assert choice['layout'] in item['fields'][0]['choices']
            proposal.update(baseRevision=lookup['baseRevision'])
            return dict(topic=sample['id'])

        def propose(knowledge):
            assert 'layout' in knowledge['reference'] and knowledge['topic']==sample['id']
            return proposal

        _, opened = run('owner.message', lambda: submit(33, '以后也这样整理。'),
                        ('inspect_setup', {}), ('inspect_setup', topic), ('propose_setup', propose))
        assert opened['status']=='awaiting_confirmation'
        card = cfg.setup.visible(session)
        assert card['state']=='ready' and card['answers']==choice and card['mode']=='create'
        assert [s['matched'] for s in card['samples']]==[True,False,True,False]
        assert cfg.read()==base and cfg.mailbox.listing()['total']==total
        decision = dict(op='setupDecision', threadId=session.thread_id, id=card['id'], action='apply')
        saved = click(**decision)
        assert saved==click(**decision) and saved['savedRevision']==base['revision']+1
        doc = cfg.read()
        runtime.apply(doc)
        entry, reply = doc['subscriptions'][len(base['subscriptions']):]
        assert '按负责人分组' in cases.dump(entry['rules']) and reply['caseBinding']['originSubscriptionId']==entry['id']
        assert all(part not in cases.dump([entry, reply]) for part in (first,'小林','周三','海报'))
        assert cfg.mailbox.listing()['total']==total
        send = dict(op='manualRequest', sourceId=entry['match']['sourceId'],
                    requestKey='meeting-acceptance-A', text='小陈周一发邀请。小许负责复盘，时间待定。')
        title = '试用安排'
        heading = next(s['body'] for s in sample['demo'] if s['id']=='second-group').split('｜')[0]+'｜'
        assert heading == '按负责人分组｜'
        assert heading in cases.dump(entry['rules'])
        facts, letter = business('manual.request', lambda: click(**send)['id'], 'working',
                                 title, heading+'小陈 · 周一发邀请。待确认 · 小许哪天组织复盘？')
        assert not facts['canComplete'] and not letter['choices']
        assert click(**send)['id']==letter['latestEventId']

        def respond_to(msg, **fields):
            result = click(op='inbox', action='respond', response=dict(id=msg['id'], version=msg['version'],
                           requestKey='meeting-response-'+str(msg['sequence']), **fields))
            assert result['delivery']=='queued'
            return result['eventId']

        facts, revised = business('inbox.responded', lambda: respond_to(letter, text='周五复盘。'),
                                  'attention', title, heading+'小陈 · 周一发邀请。小许 · 周五组织复盘。', letter)
        assert not facts['canComplete'] and revised['choices']==[entry['caseBinding']['confirmLabel']]
        _, final = business('inbox.responded', lambda: respond_to(revised, choice=revised['choices'][0]),
                            'done', title, '本人已核对。', revised)
        assert final['body']==revised['body'] and len(final['posts'])==2
        other = dict(send, requestKey='meeting-acceptance-B', text='周四由小安布展。')
        _, another = business('manual.request', lambda: click(**other)['id'], 'attention', '展会', heading+'小安 · 周四布展。')
        assert another['id']!=final['id'] and not another['posts'] and cfg.mailbox.listing()['total']==total+2
        assert click(op='inbox',action='view',id=final['id'])['body']==final['body']
        print('通过 · 临时整理、明确复用、查阅知识、试配、确认、两份独立提交、原信补充和办结', flush=True)

    def delivery_example():
        plan = json.loads((guide.ROOT/'examples/delivery.json').read_text('utf-8'))
        doc = cfg.save(guide.prepare(cfg.read(), plan))
        runtime.apply(doc)
        sub, = plan['subscriptions']
        scope = dict(op='deliveryCheck',subscriptionId=sub['id'],revision=doc['revision'])
        assert click(**scope)['result']=='empty'
        total = cfg.mailbox.listing()['total']
        hit, miss = [next(s['event'] for s in plan['samples'] if bool(s['hits'])==flag) for flag in (True,False)]

        def arrive(sample,key):
            return click(op='manualRequest',sourceId=sample['sourceId'],text=sample['data']['text'],requestKey=key)

        ignored = arrive(miss,'sample-ignored')
        assert ignored['state']=='unmatched' and click(**scope,id=ignored['id'])['result']=='miss'
        tool, = sub['tools']

        def send():
            queued = arrive(hit,'sample-matched')
            ident = queued['id']
            assert queued['state']=='queued' and queued['matches']==[sub['id']]
            def pending():
                state = session.snapshot()
                job = next(row for row in state['jobs'] if row['id'] == ident)
                assert job['status'] in ('pending', 'running'), job['status']
                return state['requests']
            request, = cases.wait(pending)
            approval = click(**scope, id=ident)
            assert approval['result']=='authorize' and approval['job']['link']['kind']=='request'
            assert cfg.mailbox.listing()['total']==total
            assert request['params']['_meta']['tool_name']==tool
            answer = dict(threadId=session.thread_id,turnId=request['params']['turnId'],tool=tool,decision='accept')
            assert respond(id=request['id'],response=answer)['ok']
            return ident

        def args(rules):
            ident, = rules['matchedVersions']
            return dict(kind='notice',purpose='release',caseKey=ident,requestKey=ident,
                        title=sub['name'],body=hit['data']['text'])

        _, sent = run(hit['type'],send,(tool,args))
        assert sent['status']=='sent'
        duplicate = arrive(hit,'sample-matched')
        result = click(**scope,id=duplicate['id'])
        assert result['result']=='inbox' and result['letters'][0]['id']==sent['messageId']
        assert cfg.mailbox.detail(sent['messageId'])['body']==hit['data']['text']
        assert cfg.mailbox.listing()['total']==total+1 and cfg.read()==doc
        print('通过 · 公开配置样本、未匹配、真实队列、原请求批准、单封交付和重复投递', flush=True)

    # 不启动轮询器或钉钉进程。未被合成项目响应拦截的查询直接失败。
    with (patch('integrations.setup_plan.installed', return_value=True),
          patch('integrations.gitlab_reader._client', side_effect=AssertionError('不访问外部项目')),
          patch.dict(os.environ, {merge['config']['tokenEnv']: 'offline-fixture-only'})):
        manual = reviews()
        pipeline()
        writing()
        approvals(*manual)
        reuse()
        delivery_example()


if __name__ == '__main__':
    import unittest
    from test_model_business import ApiOnlyBusiness

    class WorkflowAPI(ApiOnlyBusiness):
        def runTest(self):
            chat(self.app, self.model)

    if not unittest.TextTestRunner().run(WorkflowAPI()).wasSuccessful():
        raise SystemExit(1)
