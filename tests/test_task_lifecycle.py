"""多轮事项和原生写锁生命周期。这里只用临时数据库，原生竞争测试见 probe_locks.py。"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from unittest.mock import patch

import guide
from configuration import initial_config
from sessions import task_lifecycle
from sessions.agents import AgentTasks, AgentSession
from sessions.dispatch import invoke
from web.workspace import workspace

if __package__:
    from .test_starter import WorkspaceCase, example
else:
    from test_starter import WorkspaceCase, example


class TaskLifecycleTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        fake=patch.object(AgentSession,'start')
        self.starts=fake.start()
        self.addCleanup(fake.stop)
        self.addCleanup(self.agents.close)
        plan=example()
        plan['agentTools']=[dict(id='helper',name='inspect_note',displayName='核查',
                                 enabled=True,description='核对给定信息',subscriptionOnly=True)]
        plan['availableTools']=['helper']
        plan['subscriptions'][0]['tools'].append('inspect_note')
        doc=guide.prepare(initial_config(),plan)
        doc['secretary']['enabled']=True
        doc['subscriptions'].append(dict(id='returns',enabled=True,delivery='internal',
            match={'sourceId':'agent-tools','type':'agent.report','data.tool':'inspect_note'}))
        self.store.save(doc)
        self.session.thread_id='parent'
        self.origin=self.manual()['id']
        self.running(self.origin)
        self.control('get_event_definition',type='manual.request')
        self.args=dict(callerTaskId='secretary',callerThreadId='parent',message='核对合成样例',requestKey='once')
        self.task_id=self.control('inspect_note',**self.args)['taskId']
        self.child=self.agents.sessions[self.task_id]
        self.child.thread_id=self.child.meta('threadId','synthetic-child')

    def control(self,name,**args):
        return invoke(self.store,self.agents,self.session,None,'secretary',name,args)

    def update(self,status='completed',answer='还有问题，等待下一轮'):
        with self.child.db() as db:
            db.execute('UPDATE jobs SET status=?,answer=? WHERE rowid=(SELECT max(rowid) FROM jobs)',(status,answer))

    def result(self):
        return self.control('get_agent_result',taskId=self.task_id)

    def binding(self):
        data=self.agents.list()[0]
        return {key:data[key] for key in task_lifecycle.KEYS}

    def action(self,op,binding):
        return workspace(dict(binding,op=op),self.store,self.session,self.agents,None)

    def rebuild_manager(self):
        self.agents.close()
        self.agents=AgentTasks(self.store,self.directory)
        self.agents.secretary=self.session
        self.addCleanup(self.agents.close)
        self.agents.start()

    def test_workspace_pause_stops_delegated_submissions_without_changing_the_task_template(self):
        def pause(_settings):
            doc=self.store.read()
            doc['secretary']['enabled']=False
            self.store.save(doc)

        child=self.child
        with patch.object(child,'maintain_thread',side_effect=pause), \
                patch.object(child,'restore_history_timeline'), \
                patch.object(child,'process_job',side_effect=lambda *_: child.stopping.set()) as submit, \
                patch.object(child.wakeup,'wait',side_effect=lambda _:child.stopping.set()):
            child.run()
        submit.assert_not_called()
        self.assertTrue(child.settings()['enabled'])
        self.assertFalse(self.store.secretary_enabled)
        self.assertEqual(child.history()['items'][0]['status'],'pending')

    def test_pause_while_preparing_a_turn_prevents_submission_on_both_queues(self):
        def pause(_settings):
            active=self.store.read()
            active['secretary']['enabled']=False
            self.store.save(active)

        next_event=self.action('manualRequest',dict(sourceId='notes',text='下一条',requestKey='pause-test'))['id']
        for session,ident in ((self.session,next_event),(self.child,self.agents.initial_job_id)):
            with self.subTest(task=session.identity_task_id):
                doc=self.store.read()
                doc['secretary']['enabled']=True
                self.store.save(doc)
                with session.db() as db:
                    job=db.execute("SELECT * FROM jobs WHERE id=? AND status='pending'",(ident,)).fetchone()
                with patch.object(session,'prepare_thread',side_effect=pause), \
                        patch.object(session,'rpc',return_value={'turn':{'id':'unexpected'}}) as rpc, \
                        patch.object(session,'collect_turn'):
                    session.process_job(job,session.settings())
                rpc.assert_not_called()
                with session.db() as db:
                    self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?',(ident,)).fetchone()[0],'pending')

    def test_one_round_and_free_text_never_finish_the_task(self):
        for answer in ('仍有 2 处问题，等修复','已清零','明确结束','本次任务已完成'):
            self.update(answer=answer)
            result=self.result()
            self.assertEqual((result['status'],result['taskStatus']),('completed','open'))
            self.assertIsNone(result['completion'])
            self.assertTrue(task_lifecycle.has_open_children(self.agents,'secretary','parent'))
            self.assertIn(self.task_id,self.agents.sessions)
            self.assertFalse(self.child.stopping.is_set())
        self.assertEqual(self.starts.call_count,1)

    def test_open_recovers_confirmed_stays_cold_queries_do_not_revive(self):
        self.update()
        before=self.binding()
        self.rebuild_manager()
        self.assertEqual(self.starts.call_count,2)
        self.assertEqual(self.binding(),before)
        restored=self.agents.sessions[self.task_id]
        self.assertEqual(restored.snapshot()['counts'],{'completed':1})
        self.assertEqual(restored.thread_id,'synthetic-child')
        receipt=self.action('confirmTask',before)
        self.assertTrue(restored.stopping.is_set())
        self.assertFalse(task_lifecycle.has_open_children(self.agents,'secretary'))
        self.rebuild_manager()
        self.assertEqual(self.result()['completion'],receipt)
        self.assertEqual(self.result()['connection'],'released')
        self.assertEqual(self.control('inspect_note',**self.args)['taskStatus'],'confirmed')
        self.assertEqual(self.agents.runtime_details(self.task_id)['configuration']['state'],'dormant')
        self.assertEqual(self.action('taskDetail',{'taskId':self.task_id})['taskStatus'],'confirmed')
        self.assertEqual(self.starts.call_count,2)
        self.assertFalse(self.agents.sessions)
        with self.assertRaises(ValueError):
            self.control('send_agent_message',taskId=self.task_id,message='续跑',requestKey='again')
        self.action('reopenTask',before)
        self.assertEqual(self.result()['cycle'],before['cycle']+1)
        self.assertEqual(self.result()['threadId'],'synthetic-child')
        self.assertEqual(self.starts.call_count,3)
        with self.assertRaises(ValueError):
            self.action('confirmTask',before)
        with self.assertRaises(ValueError):
            self.action('reopenTask',before)
        self.assertEqual(self.result()['taskStatus'],'open')
        self.assertEqual(self.agents.sessions[self.task_id].snapshot()['counts'],{'completed':1})

    def test_no_confirmation_while_busy_unknown_or_pending_approval(self):
        for status in ('running','pending','uncertain','failed'):
            self.update(status)
            with self.subTest(status=status),self.assertRaises(ValueError):
                self.action('confirmTask',self.binding())
        self.update()
        key=self.binding()
        self.child.requests['pending']={'id':'pending'}
        with self.assertRaises(ValueError):
            self.action('confirmTask',key)
        self.child.requests.clear()
        self.child.turn_id='still-running'
        with self.assertRaises(ValueError):
            self.action('confirmTask',key)
        self.child.turn_id=None
        with self.assertRaises(ValueError):
            self.action('confirmTask',dict(key,threadId='different'))
        self.assertFalse(self.child.stopping.is_set())

    def test_old_confirmation_does_not_release_a_new_round(self):
        self.update()
        old=self.binding()
        self.result()
        self.control('send_agent_message',taskId=self.task_id,message='继续核对',requestKey='next')
        self.assertIs(self.agents.sessions[self.task_id],self.child)
        with self.assertRaises(ValueError):
            self.action('confirmTask',old)
        self.update(answer='新结果已提交')
        latest=self.binding()
        self.assertNotEqual(latest['jobId'],old['jobId'])
        with self.assertRaises(ValueError):
            self.action('confirmTask',old)
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**latest,reason='未核实新结果')
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts=list(executor.map(lambda _:self.action('confirmTask',latest),range(2)))
        self.assertEqual(receipts[0],receipts[1])
        self.assertEqual(receipts[0]['confirmedBy'],'owner')
        self.assertTrue(self.child.stopping.is_set())

    def test_direct_caller_must_check_latest_result_and_current_authority(self):
        self.update()
        key=self.binding()
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**key,reason='还没读结果')
        self.result()
        with self.assertRaises(ValueError):
            self.agents.call('complete_agent_task',dict(key,reason='不能自己确认'),self.task_id)
        with self.assertRaises(ValueError):
            self.control('complete_agent_task',**key,reason=' ')
        self.session.thread_id='new-parent'
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**key,reason='不是原会话')
        self.session.thread_id='parent'
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='notes-check')['enabled']=False
        self.store.save(doc)
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**key,reason='原授权已停用')
        self.assertEqual(self.result()['taskStatus'],'open')

    def test_report_delivery_never_implicitly_closes(self):
        self.update('running')
        ack=self.agents.report_to_caller(self.task_id,'parent','提交结果，等待核对','report')
        self.assertEqual(ack['status'],'queued')
        self.update(answer='已回报')
        self.assertEqual(self.result()['taskStatus'],'open')
        self.running(ack['reportId'])
        self.control('get_event_definition',type='agent.report')
        key=self.binding()
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**key,reason='沿用上一轮查询')
        self.result()
        receipt=self.control('complete_agent_task',**key,reason='已逐项核对本次要求并确认完成')
        self.assertEqual(receipt['confirmedBy'],'secretary')
        self.assertEqual(receipt['callerJobId'],ack['reportId'])
        self.assertEqual(self.result()['connection'],'released')

    def test_other_event_cannot_confirm_even_with_correct_ids(self):
        self.update()
        new=workspace(dict(op='manualRequest',sourceId='notes',text='无关事项',requestKey='other-request'),
                      self.store,self.session,self.agents,None)
        self.running(new['id'])
        self.control('get_event_definition',type='manual.request')
        self.result()
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**self.binding(),reason='无关请求')
        self.assertIn(self.task_id,self.agents.sessions)

    def test_nested_task_must_end_first(self):
        self.update()
        parent=self.binding()
        child_id='e'*32
        with self.agents.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at,
                         caller_id,caller_thread_id,creating_queue) SELECT ?,tool_id,'nested-key',project,message,settings,
                         tool_name,title,created_at,id,'synthetic-child',1 FROM tasks WHERE id=?""",(child_id,self.task_id))
        nested=self.agents.session(self.agents.task(child_id))
        self.assertEqual(self.agents.task(child_id)['creating_queue'],0)
        nested.thread_id=nested.meta('threadId','nested-child')
        with nested.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        with self.assertRaisesRegex(ValueError,'下级'):
            self.action('confirmTask',parent)
        child=self.agents.snapshot(self.agents.task(child_id))
        key={k:child[k] for k in task_lifecycle.KEYS}
        self.action('confirmTask',key)
        self.action('confirmTask',parent)
        self.assertFalse(self.agents.sessions)
        with self.assertRaises(ValueError):
            self.action('reopenTask',key)

    def test_http_only_owner_can_confirm_or_reopen_and_rebuild_is_blocked(self):
        self.update()
        key=self.binding()
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        port=self.server.server_port
        headers={'Content-Type':'application/json','Origin':f'http://127.0.0.1:{port}',
                 'Sec-Fetch-Site':'same-origin','X-Event-Config':'1'}
        def post(status, path='workspace', params=None, **overwrite):
            client=HTTPConnection('127.0.0.1',port,timeout=5)
            try:
                client.request('POST','/api/'+path,json.dumps(params or dict(key,op='confirmTask')),headers|overwrite)
                response=client.getresponse()
                data=json.loads(response.read())
                self.assertEqual(response.status,status,data)
                return data
            finally:
                client.close()
        self.assertIn('未确认完成',post(400,'secretary/rebuild',{'threadId':'parent'})['error'])
        post(403,Authorization='Bearer test-bridge')
        post(403,Origin='https://example.invalid')
        post(403,**{'Sec-Fetch-Site':'cross-site'})
        self.assertEqual(post(200)['confirmedBy'],'owner')
        post(403,params=dict(key,op='reopenTask'),Origin='')
        self.assertEqual(post(200,params=dict(key,op='reopenTask'))['cycle'],2)

    def test_tool_ids_cannot_reuse_builtin_authorizations(self):
        from sessions.tool_config import validate_agent_tools
        tool = self.store.read()['agentTools'][0]
        for reserved in ('get_event_definition','send_inbox_message','report_to_caller','ext_mcp_demo'):
            with self.subTest(reserved=reserved), self.assertRaises(ValueError):
                validate_agent_tools([dict(tool, id=reserved)])

    def test_ordinary_agent_must_still_be_enabled_to_continue(self):
        doc = self.store.read()
        doc['agentTools'][0]['subscriptionOnly'] = False
        self.store.save(doc)
        task = self.control('inspect_note', **dict(self.args, requestKey='regular'))['taskId']
        child = self.agents.sessions[task]
        with child.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        for change in ('disabled','revoked','restricted'):
            doc = self.store.read()
            doc['agentTools'][0].update(enabled=change!='disabled', subscriptionOnly=change=='restricted')
            names = doc['secretary']['availableTools']
            if 'helper' not in names:
                names.append('helper')
            if change=='revoked':
                names.remove('helper')
            self.store.save(doc)
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.control('send_agent_message',taskId=task,message='续跑',requestKey='regular-next')
            self.assertEqual(self.control('get_agent_result',taskId=task)['status'],'completed')
        self.assertEqual(child.snapshot()['counts'],{'completed':1})

    def send_report(self, index):
        self.update('running')
        report = self.agents.report_to_caller(self.task_id, 'parent', '第 %d 次结果'%index, 'round-%d'%index)
        self.update()
        self.running(report['reportId'])
        self.control('get_event_definition', type='agent.report')
        return report['reportId']

    def test_three_rounds_authorized_by_original_event_and_verified_receipts(self):
        for i in range(1,4):
            report = self.send_report(i)
            self.assertEqual(self.result()['status'],'completed')
            if i<3:
                self.control('send_agent_message',taskId=self.task_id,message='继续核对',requestKey='next-%d'%i)
        done=self.control('complete_agent_task',**self.binding(),reason='跟进问题已解决')
        self.assertEqual(done['callerJobId'], report)

    def test_multiple_reports_keep_original_delivery_boundary_and_correct_rounds(self):
        from sessions.dispatch import dispatch
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='returns')['delivery']='ask'
        self.store.save(doc)
        expected={}
        for i in range(1,4):
            job=self.binding()['jobId']
            report=self.send_report(i)
            expected[report]=job
            result=self.control('get_event_definition',type='agent.report')
            self.assertEqual([s['id'] for s in result['subscriptions']],['notes-check','returns'])
            self.assertEqual(result['deliveryPolicy'],'internal')
            self.assertEqual(set(result['matchedVersions']),set(expected)|{self.origin})
            with self.assertRaisesRegex(PermissionError,'限内部处理'):
                dispatch(self.store,self.agents,self.session,None,'secretary','reply_dingtalk_message',{},
                         lambda: self.fail('内部任务不允许调用外发工具'))
            if i<3:
                self.control('send_agent_message',taskId=self.task_id,message='继续',requestKey='continue-%d'%i)
        view=self.action('activity',{})
        self.assertEqual({key:view['jobs'][key]['job'] for key in expected},expected)

    def test_intermediate_report_cannot_drop_internal_restriction(self):
        self.check_intermediate_restriction('agent')

    def test_owner_continue_report_keeps_every_intermediate_restriction(self):
        self.check_intermediate_restriction('owner')

    def test_legacy_owner_reply_with_old_caller_id_follows_verified_report(self):
        self.check_intermediate_restriction('legacy')

    def check_intermediate_restriction(self, mode):
        from sessions.dispatch import dispatch
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='notes-check')['delivery']='ask'
        self.store.save(doc)
        # 新发起的任务允许按次审批，但其首次回报只允许内部处理。
        other=workspace(dict(op='manualRequest',sourceId='notes',text='其他样例',requestKey='other-test-case'),
                        self.store,self.session,self.agents,None)
        self.running(other['id'])
        self.task_id=self.control('inspect_note',**dict(self.args,requestKey='second-case'))['taskId']
        self.child=self.agents.sessions[self.task_id]
        self.child.thread_id=self.child.meta('threadId','synthetic-other')
        report=self.send_report(1)
        expected={other['id'],report}
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='returns')['delivery']='ask'
        self.store.save(doc)
        for i in (2,3):
            if mode=='agent':
                self.control('send_agent_message',taskId=self.task_id,message='跟进',requestKey='more-%d'%i)
            else:
                with self.session.db() as db:
                    db.execute("UPDATE jobs SET status='completed' WHERE id=?",(report,))
                args=dict(id=report,message='继续核对')
                self.assertFalse(self.action('continueReport',args)['duplicate'])
                self.assertTrue(self.action('continueReport',args)['duplicate'])
                with self.child.db() as db:
                    row=db.execute("SELECT id,event FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
                    event=json.loads(row['event'])
                    self.assertEqual(event['data']['ownerReplyTo'],report)
                    if mode=='legacy':
                        event['data']['callerJobId']=other['id']
                        db.execute('UPDATE jobs SET event=? WHERE id=?',(json.dumps(event),row['id']))
                    else:
                        self.assertEqual(event['data']['callerJobId'],report)
            report=self.send_report(i)
            expected.add(report)
            result=self.control('get_event_definition',type='agent.report')
            self.assertEqual(result['deliveryPolicy'],'internal')
            self.assertEqual(set(result['matchedVersions']),expected)
            with self.assertRaisesRegex(PermissionError,'限内部处理'):
                dispatch(self.store,self.agents,self.session,None,'secretary','reply_dingtalk_message',{},
                         lambda: self.fail('中间回报已经禁止外发'))

    def test_ordinary_delegation_from_a_verified_report_can_continue_and_finish(self):
        from sessions.dispatch import dispatch
        doc=self.store.read()
        doc['agentTools'].append(dict(doc['agentTools'][0],id='writer',name='write_note',subscriptionOnly=False))
        doc['secretary']['availableTools'].append('writer')
        next(s for s in doc['subscriptions'] if s['id']=='returns')['tools']=['write_note']
        doc['subscriptions'].append(dict(id='written',enabled=True,delivery='ask',
            match={'sourceId':'agent-tools','type':'agent.report','data.tool':'write_note'}))
        self.store.save(doc)
        first=self.send_report(1)
        self.task_id=self.control('write_note',**dict(self.args,requestKey='new-note'))['taskId']
        self.child=self.agents.sessions[self.task_id]
        self.child.thread_id=self.child.meta('threadId','synthetic-writer')
        report=self.send_report(2)
        definition=self.control('get_event_definition',type='agent.report')
        self.assertEqual(definition['deliveryPolicy'],'internal')
        self.assertEqual(set(definition['matchedVersions']),{self.origin,first,report})
        with self.assertRaisesRegex(PermissionError,'限内部处理'):
            dispatch(self.store,self.agents,self.session,None,'secretary','reply_dingtalk_message',{},
                     lambda: self.fail('不可借新任务放宽交付'))
        with self.assertRaises(PermissionError):
            self.control('inspect_note',**dict(self.args,requestKey='borrow-original'))
        self.control('send_agent_message',taskId=self.task_id,message='补充结果',requestKey='supplement')
        final=self.send_report(3)
        self.result()
        with self.agents.db() as db:
            digest=db.execute('SELECT message_hash FROM report_receipts WHERE id=?',(first,)).fetchone()[0]
            db.execute('UPDATE report_receipts SET message_hash=? WHERE id=?',('invalid',first))
        with self.assertRaisesRegex(PermissionError,'回报来源未核实'):
            self.control('complete_agent_task',**self.binding(),reason='错误来源')
        with self.agents.db() as db:
            db.execute('UPDATE report_receipts SET message_hash=? WHERE id=?',(digest,first))
        done=self.control('complete_agent_task',**self.binding(),reason='核对两份回报')
        self.assertEqual(done['callerJobId'],final)

    def test_nested_report_checks_its_actual_parent_and_closed_child(self):
        doc=self.store.read()
        agent=doc['agentTools'][0]
        doc['agentTools'].append(dict(agent,id='helper-b',name='other_check',subscriptionOnly=False))
        agent['availableTools']=['helper-b']
        doc['subscriptions'].append(dict(id='nested-reports',enabled=True,delivery='internal',
            match={'sourceId':'agent-tools','type':'agent.report','data.tool':'other_check'}))
        for sub in doc['subscriptions']:
            if sub['id'] in ('notes-check','returns'):
                sub['delivery']='ask'
        self.store.save(doc)
        origin=workspace(dict(op='manualRequest',sourceId='notes',text='委派',requestKey='nested-test'),
                         self.store,self.session,self.agents,None)['id']
        self.running(origin)
        self.control('get_event_definition',type='manual.request')
        self.task_id=self.control('inspect_note',**dict(self.args,requestKey='delegation'))['taskId']
        self.child=self.agents.sessions[self.task_id]
        self.child.thread_id=self.child.meta('threadId','assistant-a')
        self.update('running')
        def child_call(name,**args):
            return invoke(self.store,self.agents,self.session,None,self.task_id,name,args)
        nested=child_call('other_check',callerTaskId=self.task_id,callerThreadId='assistant-a',
                          message='核对细节',requestKey='nested-init')['taskId']
        worker=self.agents.sessions[nested]
        worker.thread_id=worker.meta('threadId','assistant-b')
        with worker.db() as db:
            db.execute("UPDATE jobs SET status='running'")
        self.update()
        receipt=self.agents.report_to_caller(nested,'assistant-a','细节已核对','nested-check')
        with worker.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        self.update('running')
        # 上级是省略 _provider 的主队列事项。只应定位本轮、当前会话中的请求。
        with patch.object(self.session,'conversations',create=True) as chats:
            chats.primary_key='codex'
            self.child.requests['old']=dict(method='item/tool/requestUserInput',params=dict(turnId='other'))
            self.child.requests['other']=dict(method='item/tool/requestUserInput',params=dict(threadId='other'))
            for method,reason in [('item/tool/requestUserInput','answer'),('mcpServer/elicitation/request','authorize')]:
                self.child.requests['current']=dict(method=method,params=dict(threadId='assistant-a'))
                check=self.action('deliveryCheck',dict(id=receipt['reportId']))
                self.assertEqual(check['result'],reason)
                link=check['job']['link']
                self.assertEqual((link['provider'],link['task'],link['cycle']),('codex',self.task_id,self.child.task_cycle))
            self.child.requests.clear()
        self.assertEqual(self.action('trace',dict(id=receipt['reportId']))['event']['origin'],origin)
        result=child_call('get_agent_result',taskId=nested)
        child_call('complete_agent_task',**{k:result[k] for k in task_lifecycle.KEYS},reason='下级已交付')
        self.assertNotIn(nested,self.agents.sessions)
        starts=self.starts.call_count
        report=self.send_report(1)
        rules=self.control('get_event_definition',type='agent.report')
        self.assertEqual(set(rules['matchedVersions']),{origin,receipt['reportId'],report})
        self.assertEqual(rules['deliveryPolicy'],'internal')
        with self.session.db() as db:
            event=json.loads(db.execute('SELECT event FROM jobs WHERE id=?',(report,)).fetchone()[0])
        self.assertEqual(event['data']['callerJobId'],origin)
        with self.agents.db() as db:
            old=db.execute('SELECT receipt FROM report_receipts WHERE id=?',(receipt['reportId'],)).fetchone()[0]
            db.execute('UPDATE report_receipts SET receipt=? WHERE id=?',('null',receipt['reportId']))
        with self.assertRaisesRegex(PermissionError,'回报来源未核实'):
            self.control('send_agent_message',taskId=self.task_id,message='再核对',requestKey='bad-return')
        with self.agents.db() as db:
            db.execute('UPDATE report_receipts SET receipt=? WHERE id=?',(old,receipt['reportId']))
        verified=self.result()
        self.control('complete_agent_task',**{k:verified[k] for k in task_lifecycle.KEYS},reason='已核实上级与下级的实际结果')
        self.assertEqual(self.starts.call_count,starts)
        self.assertNotIn(nested,self.agents.sessions)
        detail = self.action('taskDetail', dict(taskId=nested))
        self.assertEqual(detail['rounds'][0]['origin'],origin)
        checked = self.action('deliveryCheck', dict(id=receipt['reportId']))
        self.assertEqual(checked['job']['task'],self.task_id)
        self.assertEqual(checked['job']['status'],'completed')
        self.assertEqual(checked['result'],'finished')
        self.assertEqual(self.starts.call_count,starts)
        self.assertNotIn(nested,self.agents.sessions)
        self.assertNotIn(self.task_id,self.agents.sessions)

    def test_replaying_an_unmatched_report_returns_the_original_receipt(self):
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='returns')['enabled']=False
        self.store.save(doc)
        self.update('running')
        args=(self.task_id,'parent','没有接收订阅','replay-unmatched')
        original=self.agents.report_to_caller(*args)
        self.assertEqual(original['status'],'unmatched')
        self.assertEqual(self.agents.report_to_caller(*args),dict(original,deduplicated=True))
        with self.session.db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM jobs WHERE id=?',(original['reportId'],)).fetchone())

    def test_invalid_receipt_cannot_confirm_continue_or_supply_grants(self):
        report=self.send_report(1)
        self.result()
        args=self.binding()
        with self.agents.db() as db:
            old=db.execute('SELECT receipt FROM report_receipts WHERE id=?',(report,)).fetchone()[0]
        for damaged in ('null','{}','{',json.dumps(dict(json.loads(old),reportId='other')),
                        json.dumps(dict(json.loads(old),targetThreadId='other'))):
            with self.agents.db() as db:
                db.execute('UPDATE report_receipts SET receipt=? WHERE id=?',(damaged,report))
            with self.assertRaisesRegex(ValueError,'回执不完整'):
                self.agents.report_to_caller(self.task_id,'parent','第 1 次结果','round-1')
            self.assertEqual(self.control('get_event_definition',type='agent.report')['deliveryPolicy'],'internal')
            with self.assertRaises(PermissionError):
                self.control('complete_agent_task',**args,reason='凭据不完整')
            with self.session.db() as db:
                db.execute("UPDATE jobs SET status='completed' WHERE id=?",(report,))
            with self.assertRaises(PermissionError):
                self.agents.continue_report(report,'核对')
            self.running(report)
        self.assertEqual(self.result()['taskStatus'],'open')

    def test_followup_requires_intact_receipts_and_live_subscription(self):
        first=self.send_report(1)
        self.control('send_agent_message',taskId=self.task_id,message='跟进',requestKey='second')
        self.send_report(2)
        self.result()
        with self.agents.db() as db:
            saved=db.execute("SELECT message_hash FROM report_receipts WHERE id=?", (first,)).fetchone()[0]
            db.execute("UPDATE report_receipts SET message_hash='wrong' WHERE id=?", (first,))
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**self.binding(),reason='原始回报已损坏')
        with self.agents.db() as db:
            db.execute("UPDATE report_receipts SET message_hash=? WHERE id=?", (saved, first))
        doc=self.store.read()
        next(s for s in doc['subscriptions'] if s['id']=='notes-check')['enabled']=False
        self.store.save(doc)
        with self.assertRaises(PermissionError):
            self.control('send_agent_message',taskId=self.task_id,message='继续核对',requestKey='third')
        with self.assertRaises(PermissionError):
            self.control('complete_agent_task',**self.binding(),reason='原授权已停用')

    def test_owner_followup_cannot_switch_permission_model_on_existing_task(self):
        doc=self.store.read()
        doc['agentTools'][0]['subscriptionOnly']=False
        self.store.save(doc)
        self.task_id=self.control('inspect_note',**dict(self.args,requestKey='ordinary-case'))['taskId']
        self.child=self.agents.sessions[self.task_id]
        self.child.thread_id=self.child.meta('threadId','ordinary-child')
        report=self.send_report(1)
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?",(report,))
        doc=self.store.read()
        doc['agentTools'][0]['subscriptionOnly']=True
        self.store.save(doc)
        with self.assertRaises(PermissionError):
            self.agents.continue_report(report,'继续处理')
        self.assertEqual(self.child.snapshot()['counts'],{'completed':1})

    def test_prior_report_cannot_close_a_reopened_task(self):
        self.send_report(1)
        old = self.binding()
        self.action('confirmTask',old)
        self.action('reopenTask',old)
        self.result()
        with self.assertRaisesRegex(PermissionError,'重新接管'):
            self.control('complete_agent_task',**self.binding(),reason='过期结果')
        self.assertEqual(self.result()['taskStatus'],'open')
        self.action('confirmTask',self.binding())

    def test_uncertain_job_before_long_queue_stays_resolvable(self):
        self.update('running')
        first=self.binding()['jobId']
        for index in range(23):
            self.control('send_agent_message',taskId=self.task_id,message='继续核对',requestKey=str(index))
        with self.child.db() as db:
            db.execute("UPDATE jobs SET status='uncertain' WHERE id=?",(first,))
        for mode in ('live','cold'):
            if mode=='cold':
                self.agents.sessions.pop(self.task_id)
            task=self.agents.list()[0]
            self.assertEqual((task['jobId'],task['status']),(first,'uncertain'))
        self.agents.sessions[self.task_id]=self.child
        with patch.object(self.child,'connect'), patch.object(self.child,'rpc',return_value={'thread':{'status':{'type':'idle'}}}):
            self.child.resolve_job(first,'skip')
        self.assertEqual(self.result()['status'],'pending')

    def test_history_polling_uses_closed_index_and_loads_more_on_request(self):
        self.update()
        key=self.binding()
        self.action('confirmTask',key)
        with self.agents.db() as db:
            for seq in range(101):
                ident='older-%d'%seq
                db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at,
                       caller_id,caller_thread_id) SELECT ?,tool_id,?,project,message,settings,tool_name,title,created_at,
                       caller_id,caller_thread_id FROM tasks WHERE id=?""",(ident,ident,self.task_id))
                db.execute('INSERT INTO task_completions VALUES(?,1,?)',(ident,json.dumps(dict(key,taskId=ident))))
        self.assertEqual(self.agents.list(open_only=True),[])
        before=self.action('activity',{})
        self.assertTrue(before['moreClosed'])
        self.assertEqual(before['tasks'][-1]['taskId'], self.task_id)
        self.assertEqual(before['tasks'][-1]['rounds'][-1]['id'], key['jobId'])
        self.assertNotIn('result', before['tasks'][-1])
        with patch.object(self.agents, 'cold', side_effect=AssertionError('刷新不应读取旧任务正文')):
            self.assertEqual(before,self.action('activity',{}))
            all_items=self.action('activity',dict(closedLimit=200))
            self.assertFalse(all_items['moreClosed'])
            self.assertEqual(len(all_items['tasks']),102)
        self.assertFalse(self.agents.sessions)
        self.action('reopenTask',key)
        self.assertEqual(len(self.agents.list(open_only=True)),1)
        self.control('send_agent_message',taskId=self.task_id,message='再次核对',requestKey='continue')
        self.assertEqual(len(self.action('activity',{})['tasks'][-1]['rounds']),2)

    def test_archive_and_reopen_cannot_overlap(self):
        self.update()
        key=self.binding()
        self.action('confirmTask',key)
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='failed'")
        self.session.request_rebuild('parent')
        for state in ('pending','running'):
            self.session.rebuild_state['state']=state
            with self.assertRaises(ValueError):
                self.action('reopenTask',key)
            with self.assertRaises(ValueError):
                self.session.resolve_job(self.origin,'retry')
        self.session.meta('historyStart','2')
        self.session.thread_id='new-thread'
        self.session.rebuild_state['state']='completed'
        with self.assertRaises(ValueError):
            self.action('reopenTask',key)
        with self.assertRaises(ValueError):
            self.session.resolve_job(self.origin,'retry')
        self.assertFalse(self.session.snapshot()['jobs'])
        with self.session.db() as db:
            self.assertFalse(db.execute("SELECT id FROM jobs WHERE status='pending'").fetchall())

    def test_individual_mcp_approval_cannot_survive_its_turn_or_persist(self):
        self.session.turn_id='one-turn'
        request={'method':'mcpServer/elicitation/request','id':0,'params':{
            'threadId':'parent','turnId':'one-turn','serverName':'secretary_events','mode':'form',
            '_meta':{'tool_name':'send_inbox_message','codex_approval_kind':'mcp_tool_call'},
            'requestedSchema':{'type':'object','properties':{}}}}
        self.session.requests['0']=request
        result=dict(threadId='parent',turnId='one-turn',tool='send_inbox_message',decision='accept')
        with patch.object(self.session,'send') as send:
            for extra in [dict(turnId='stale'),dict(tool='other'),dict(persist='always'),
                          dict(threadId='other'),dict(decision='always')]:
                with self.assertRaises(ValueError):
                    self.session.respond(0,result|extra)
            send.assert_not_called()
            self.session.respond(0,dict(result,decision='decline'))
            send.assert_called_once_with(dict(id=0,result=dict(action='decline',content=None)))
            with self.assertRaises(ValueError):
                self.session.respond(0,result)
