"""会话配置只在临时工作台、合成事件和明确的本机确认下运行。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
import unittest
from unittest.mock import patch

from configuration import ConfigStore, ConfigurationConflict, initial_config, validate_config
from events import adapters
from events.impl.chat import CHAT_SUBSCRIPTION, OWNER_MESSAGE, SETUP_TOOLS
from guide import prepare
from integrations.setup_plan import compile_request
from sessions.dispatch import automatic_tools, invoke
from web.workspace import workspace

if __package__:
    from .test_starter import WorkspaceCase, example
else:
    from test_starter import WorkspaceCase, example


INBOX = 'send_inbox_message'


def build(doc, plan, mode='create'):
    return compile_request(doc, dict(baseRevision=doc['revision'], mode=mode, plan=plan))


class Plans(unittest.TestCase):
    def test_examples_compile_without_changing_originals(self):
        for name in ('weekly', 'minutes'):
            with self.subTest(name=name):
                doc = initial_config()
                plan = example(name)
                candidate, review = build(doc, plan)
                self.assertEqual(doc, initial_config())
                self.assertEqual(plan, example(name))
                self.assertEqual(review['additions'], [INBOX])
                self.assertFalse(review['blockers'] or review['external'])
                self.assertEqual({s['matched'] for s in review['samples']}, {False, True})
                self.assertTrue(all(s['autoTools']==[INBOX] for s in review['subscriptions']))
                self.assertEqual(build(candidate, plan)[0], candidate)
                self.assertEqual(candidate['secretary'], doc['secretary'])
                self.assertEqual(candidate['subscriptions'][0], CHAT_SUBSCRIPTION)

    def test_update_does_not_expand_permissions_or_retarget_other_subs(self):
        plan = example('weekly')
        plan['subscriptions'][0]['autoTools'] = []
        doc, _ = build(initial_config(), plan)
        del plan['subscriptions'][0]['autoTools']
        plan['sources'][0]['config']['time'] = '15:00'
        for sample in plan['samples']:
            sample['event']['data']['slot']='2030-01-04T15:00:00+08:00'
        with self.assertRaises(ValueError):
            build(doc, plan)
        changed, review = build(doc, plan, 'update')
        self.assertEqual(changed['subscriptions'][-1]['autoTools'], [])
        self.assertEqual(review['previousSources'][0]['config']['time'], '16:30')
        self.assertEqual(changed['sources'][-1]['config']['time'], '15:00')
        doc['subscriptions'].append(dict(doc['subscriptions'][-1], id='another', enabled=False))
        with self.assertRaisesRegex(ValueError, '共用'):
            build(doc, plan, 'update')
        plan['subscriptions'][0]['match']['sourceId']='different'
        with self.assertRaisesRegex(ValueError, '更换'):
            build(doc, plan, 'update')

    def test_refuses_cross_subscription_tool_restoration(self):
        doc = prepare(initial_config(), example('minutes'))
        doc['extensions']['local'] = []
        with self.assertRaisesRegex(ValueError, '恢复其他订阅'):
            build(doc, example('weekly'))

    def test_plan_rejects_wrong_samples_and_global_authority(self):
        for case in ('bad-sample','missing-sample','false-field','enabled','grants','global','local',
                     'accounts','mcp','unknown','extra-source','chat','secretary','bad-auto','bad-type'):
            with self.subTest(case=case), self.assertRaises(ValueError):
                doc = initial_config()
                plan = example('weekly')
                sub = plan['subscriptions'][0]
                if case=='bad-sample':
                    plan['samples'][0]['hits']=[]
                elif case=='missing-sample':
                    plan['samples'].pop()
                elif case=='false-field':
                    sub['match']['data.noSuchField']='value'
                elif case in ('enabled','grants'):
                    sub[case]=True
                elif case=='global':
                    plan['availableTools']=['reply_dingtalk_message']
                elif case=='local':
                    plan['local'].append('self_notice')
                elif case in ('accounts','mcp','secretary'):
                    plan[case]=[]
                elif case=='unknown':
                    sub['tools'].append('ext_unknown_reader')
                elif case=='extra-source':
                    plan['sources'].extend(example('minutes')['sources'])
                elif case=='chat':
                    sub['id']=CHAT_SUBSCRIPTION['id']
                elif case=='bad-auto':
                    sub['autoTools']=['get_event_definition']
                elif case=='bad-type':
                    plan['subscriptions'][0]['tools']=[{}]
                build(doc, plan)

    def test_cannot_match_on_invented_field_types_even_if_sample_agrees(self):
        doc=initial_config()
        for value in (42, {'op':'between','min':1,'max':100}):
            plan=example('pipeline')
            base=deepcopy(doc)
            base['sources'].extend(plan.pop('sources'))
            plan['subscriptions'][0]['match']['data.number']=value
            plan['samples'][0]['event']['data']['number']=42
            with self.subTest(value=value),self.assertRaises(ValueError):
                build(base,plan)

    def test_only_authorized_existing_gitlab_source(self):
        doc = initial_config()
        plan = example('pipeline')
        with self.assertRaisesRegex(ValueError, 'connect'):
            build(doc, plan)
        doc['sources'].extend(plan.pop('sources'))
        with patch.dict(os.environ, {'DEMO_GITLAB_READ_TOKEN':''}):
            _, blocked = build(doc, plan)
            self.assertTrue(blocked['blockers'])
        with patch.dict(os.environ, {'DEMO_GITLAB_READ_TOKEN':'private-test-value'}):
            _, checked = build(doc, plan)
            self.assertFalse(checked['blockers'])
            self.assertTrue(checked['external'])
            self.assertNotIn('private-test-value', json.dumps(checked))
            self.assertNotIn('DEMO_GITLAB_READ_TOKEN', json.dumps(checked))
            self.assertIn('data.state', checked['samples'][1]['unmatchedFields'])

    def test_only_existing_authorized_mcp_and_no_credentials_in_review(self):
        doc = initial_config()
        plan = example('weekly')
        plan['subscriptions'][0]['tools'].append('ext_Docs_search')
        provider = dict(name='Docs',enabled=False,urlEnv='DEMO_DOCS_URL',tokenEnv='DEMO_DOCS_KEY',
                        tools=[dict(name='search',description='查询',inputSchema={'type':'object'})])
        doc['extensions']['mcp'].append(provider)
        with self.assertRaisesRegex(ValueError, '未授权'):
            build(doc, plan)
        provider['enabled']=True
        with patch.dict(os.environ,{'DEMO_DOCS_URL':'','DEMO_DOCS_KEY':''}):
            _, review = build(doc, plan)
            self.assertTrue(review['blockers'])
        with patch.dict(os.environ,{'DEMO_DOCS_URL':'https://example.invalid','DEMO_DOCS_KEY':'synthetic-value'}):
            _, review = build(doc, plan)
            self.assertFalse(review['blockers'])
            self.assertTrue(review['external'])
            self.assertNotIn('synthetic-value', json.dumps(review))
            self.assertNotIn('example.invalid', json.dumps(review))

    def test_dingtalk_binds_only_verified_account_and_explicit_group(self):
        doc = initial_config()
        plan = example('weekly')
        plan.pop('local')
        sub = plan['subscriptions'][0]
        sub.pop('autoTools', None)
        sub.update(tools=['ext_local_self_notice'],delivery='self',selfTarget={'accountId':'a'})
        with self.assertRaisesRegex(ValueError, '核实钉钉'):
            build(doc, plan)
        doc['dingtalk']['accounts'].append(dict(id='a',name='模拟账号',profile='fake:local'))
        with patch('integrations.setup_plan.installed', return_value=False):
            saved, review = build(doc, plan)
            self.assertTrue(review['blockers'])
            self.assertEqual(saved['subscriptions'][-1]['selfTarget']['profile'],'fake:local')
            self.assertNotIn('fake:local', json.dumps(review))
        sub['selfTarget']['profile']='other:local'
        with self.assertRaisesRegex(ValueError, 'profile'):
            build(doc, plan)
        doc['sources'].append(dict(id='d', kind='dingtalk', name='测试来源',
            config=dict(accountId='a',conversations=[dict(id='group',type='group',name='测试群')])))
        sub.pop('selfTarget')
        sub.update(tools=['ext_local_group_notice'],delivery='group',
                   groupTarget=dict(accountId='a',sourceId='d',conversationId='group',atAll=False,evidenceTool=''))
        with patch('integrations.setup_plan.installed', return_value=True):
            _, review = build(doc, plan)
            self.assertFalse(review['blockers'])
            self.assertIn('测试群',review['external'][0])
            self.assertIn('不 @所有人',review['external'][0])
            sub['groupTarget']['conversationId']='wrong'
            with self.assertRaises(ValueError):
                build(doc, plan)

    def test_reserved_and_automatic_tools_are_restricted(self):
        for name in SETUP_TOOLS:
            doc = initial_config()
            doc['extensions']['local']=[name]
            with self.assertRaises(ValueError):
                validate_config(doc)
            doc = prepare(initial_config(),example('weekly'))
            doc['subscriptions'][-1]['tools'].append(name)
            with self.assertRaises(ValueError):
                validate_config(doc)
        for update in [dict(autoTools=[INBOX],delivery='ask'),dict(autoTools=[INBOX],tools=[]),
                       dict(autoTools=[INBOX,INBOX]),dict(autoTools=['ext_local_self_notice'])]:
            doc = prepare(initial_config(),example('weekly'))
            doc['subscriptions'][-1].update(update)
            with self.assertRaises(ValueError):
                validate_config(doc)


class ConversationCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.count = 0
        self.session.thread_id='test-thread'
        self.reviews=self.store.setup

    def turn(self, lookup=True):
        self.count+=1
        doc=self.store.read()
        with patch('sessions.codex.codex_command'):
            ticket=self.owner(requestKey=f'chat-stub-{self.count}', threadId=self.session.thread_id,
                              enable=not doc['secretary']['enabled'], revision=doc['revision'])
        self.running(ticket['id'])
        if lookup:
            self.call('get_event_definition',type=OWNER_MESSAGE)
        return ticket['id']

    def finish(self, status='completed'):
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status=? WHERE status='running'", (status,))
        return self.reviews.visible(self.session)

    def call(self, name, **params):
        return invoke(self.store,self.agents,self.session,None,'secretary',name,params)

    def preview(self, name='weekly', mode='create', **params):
        state=self.call('inspect_setup', example=name)
        if not params:
            params=dict(plan=state['example'])
        return self.call('propose_setup',mode=mode,baseRevision=state['baseRevision'],**params)

    def decision(self, card, **kwargs):
        request=dict(op='setupDecision',id=card['id'],threadId=self.session.thread_id,action='apply')
        return workspace(request|kwargs, self.store, self.session,self.agents,None)


class ConversationSetup(ConversationCase):
    def test_new_job_uses_tools_saved_while_maintaining_the_connection(self):
        doc=self.store.read()
        doc['secretary']['enabled']=True
        self.store.save(doc)
        self.session.thread_id=None
        seen=[]

        def maintain(settings):
            self.assertNotIn(INBOX, str(settings['mcpServers']))
            self.store.save(prepare(self.store.read(),example()))
            self.assertEqual(self.manual()['state'],'queued')

        def receive(job,settings):
            seen.extend(t['name'] for t in settings['mcpServers']['events']['_extensions'])
            self.session.stopping.set()

        with patch.object(self.session,'maintain_thread',side_effect=maintain), \
                patch.object(self.session,'process_job',side_effect=receive), \
                patch.object(self.session.wakeup,'wait',side_effect=lambda _: self.session.stopping.set()):
            self.session.run()
        self.assertIn(INBOX,seen)

    def test_disable_during_maintenance_keeps_new_job_pending(self):
        doc=prepare(self.store.read(),example())
        doc['secretary']['enabled']=True
        self.store.save(doc)
        self.session.thread_id=None
        received=[]

        def disable(settings):
            received.append(self.manual()['id'])
            current=self.store.read()
            current['secretary']['enabled']=False
            self.store.save(current)

        with patch.object(self.session,'maintain_thread',side_effect=disable), \
                patch.object(self.session,'process_job',side_effect=lambda *_: self.session.stopping.set()) as send, \
                patch.object(self.session.wakeup,'wait',side_effect=lambda _: self.session.stopping.set()):
            self.session.run()
        send.assert_not_called()
        self.assertEqual(len(received),1)
        with self.session.db() as db:
            self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?',received).fetchone()[0],'pending')

    def test_capability_guide_is_owner_only_and_does_not_create_drafts(self):
        self.turn()
        before=self.store.read()
        result=self.call('inspect_setup',example='guide')
        for phrase in ('周报','会议纪要','钉钉','GitLab','mcp.context7.com/mcp','Codex CLI'):
            self.assertIn(phrase,result['guide'])
        self.assertEqual(result['enabledSubscriptionCount'],0)
        self.assertEqual(result['mcpToolCount'],0)
        self.assertFalse(set(result)&{'subscriptions','sources','accounts','recent','example','instructions'})
        with self.assertRaises(ValueError):
            self.call('inspect_setup',example='guide',subscriptionId='anything')
        self.assertIsNone(self.finish())
        self.assertEqual(before,self.store.read())

    def guide_during_setup(self):
        target=self.turn()
        self.preview()
        self.session.state='working'
        self.session.turn_id='original-turn'
        with self.session.db() as db:
            db.execute('UPDATE jobs SET turn_id=? WHERE id=?',(self.session.turn_id,target))
        return dict(op='steerTurn',threadId=self.session.thread_id,jobId=target,turnId=self.session.turn_id,
                    requestKey='amend-existing',text='先别按原来的时间提醒',revision=self.store.read()['revision'])

    def test_old_queued_setup_does_not_overwrite_priority_card(self):
        from sessions.turn_control import next_job
        self.turn()
        def enqueue(key, priority=False):
            return self.owner(requestKey=key, threadId=self.session.thread_id,
                              revision=self.store.read()['revision'], enable=False, priority=priority)['id']
        with patch('sessions.codex.codex_command'):
            old = enqueue('old-queued')
            new = enqueue('new-priority', True)
        self.finish()
        with self.session.db() as db:
            self.assertEqual(next_job(db)['id'], new)
        self.running(new)
        self.call('get_event_definition', type=OWNER_MESSAGE)
        self.preview()
        card = self.finish()
        self.running(old)
        self.call('get_event_definition', type=OWNER_MESSAGE)
        self.assertEqual(self.preview('minutes')['status'], 'superseded')
        self.assertEqual(self.finish(), card)
        self.assertEqual(self.decision(card)['state'], 'saved')
        self.assertEqual(self.store.read()['subscriptions'][-1]['id'], 'weekly-reminder')

    def test_steer_during_compile_and_preview_during_send(self):
        from threading import Event
        data = self.guide_during_setup()
        started, resume = Event(), Event()
        def compile_later(*args, **kwargs):
            started.set()
            if not resume.wait(8):
                raise RuntimeError('未收到测试同步信号')
            return compile_request(*args, **kwargs)
        def receive(*args, **kwargs):
            self.assertEqual(self.preview('minutes')['status'], 'superseded')
            return dict(turnId=data['turnId'])
        with patch('integrations.chat_setup.compile_request', side_effect=compile_later), \
                patch.object(self.session,'rpc',side_effect=receive), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.preview)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(workspace(data,self.store,self.session,self.agents,None)['state'], 'accepted')
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=8)['status'], 'superseded')
        self.assertIsNone(self.reviews.visible(self.session))
        self.assertIsNone(self.reviews.pending_card(self.session.thread_id, data['jobId']))
        self.assertEqual(self.preview('minutes')['status'], 'awaiting_confirmation')
        self.assertEqual(self.decision(self.finish())['state'], 'saved')

    def test_steer_retires_draft_from_before_the_clarification(self):
        data=self.guide_during_setup()
        before=self.store.read()
        with patch.object(self.session,'rpc',return_value=dict(turnId=data['turnId'])):
            workspace(data,self.store,self.session,self.agents,None)
        card=self.finish()
        self.assertEqual(card['state'],'stale')
        with self.assertRaises(ConfigurationConflict):
            self.decision(card)
        self.assertEqual(self.store.read(),before)

    def test_lost_steer_response_cannot_leave_active_confirmation(self):
        data=self.guide_during_setup()
        with patch.object(self.session,'rpc',side_effect=TimeoutError()):
            workspace(data,self.store,self.session,self.agents,None)
        self.assertIsNone(self.finish())

    def test_native_rejection_leaves_original_card_intact(self):
        from sessions.turn_control import NativeRejection
        data=self.guide_during_setup()
        with patch.object(self.session,'rpc',side_effect=NativeRejection('turn completed')):
            workspace(data,self.store,self.session,self.agents,None)
        self.assertEqual(self.finish()['state'],'ready')

    def test_authorization_lookup_and_owner_only(self):
        for tool in SETUP_TOOLS:
            with self.assertRaises(PermissionError):
                self.call(tool)
        self.turn(lookup=False)
        with self.assertRaisesRegex(PermissionError, 'get_event_definition'):
            self.call('inspect_setup')
        self.call('get_event_definition',type=OWNER_MESSAGE)
        state=self.call('inspect_setup')
        self.assertFalse(set(state['enabledTools']).intersection(SETUP_TOOLS))
        self.assertNotIn('cwd', state)
        self.preview('minutes')
        self.decision(self.finish())
        self.running(self.manual()['id'])
        self.call('get_event_definition',type='manual.request')
        for tool in SETUP_TOOLS:
            with self.assertRaises(PermissionError):
                self.call(tool)
        with patch.object(self.agents,'task',return_value=dict(tool_id='other',settings='{}')):
            with self.assertRaises(PermissionError):
                invoke(self.store,self.agents,self.session,None,'other','inspect_setup',{})

    def test_save_requires_completed_turn_and_specific_unchanged_review(self):
        self.turn()
        old=self.store.read()
        self.assertEqual(self.preview()['status'],'awaiting_confirmation')
        self.assertEqual(self.store.read(),old)
        self.assertIsNone(self.reviews.visible(self.session))
        card=self.finish()
        self.assertEqual(card['state'],'ready')
        self.assertEqual(ConfigStore(self.store.path).setup.visible(self.session),card)
        for patch_request in [dict(threadId='other'),dict(id='other'),dict(action='yes'),dict(plan={})]:
            with self.assertRaises(ValueError):
                self.decision(card,**patch_request)
        self.session.rebuild_state={'state':'pending'}
        with self.assertRaises(ConfigurationConflict):
            self.decision(card)
        self.session.rebuild_state={'state':'idle'}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(self.decision,[card,card]))
        self.assertEqual(results,[dict(state='saved',savedRevision=3)]*2)
        self.assertEqual(self.store.read()['revision'],3)
        self.assertEqual(self.store.mailbox.listing()['unread'],0)
        self.assertEqual(self.reviews.visible(self.session)['state'],'saved')
        self.turn()
        self.assertEqual(self.preview()['status'],'unchanged')
        self.assertIsNone(self.finish())

    def test_revision_change_and_new_owner_invalidate_old_button(self):
        self.turn()
        self.preview()
        card=self.finish()
        self.store.save(self.store.read())
        self.assertEqual(self.reviews.visible(self.session)['state'],'stale')
        with self.assertRaises(ConfigurationConflict):
            self.decision(card)
        self.turn()
        self.assertIsNone(self.reviews.visible(self.session))
        self.assertEqual(self.call('inspect_setup')['recent']['previousRequest']['mode'],'create')
        self.preview()
        other=self.finish()
        self.turn()
        with self.assertRaises(ConfigurationConflict):
            self.decision(other)
        self.preview()
        current=self.finish()
        self.assertNotEqual(current['id'],other['id'])
        with self.assertRaises(ConfigurationConflict):
            self.decision(other)
        self.assertEqual(self.decision(current,action='cancel')['state'],'cancelled')
        self.assertEqual(self.decision(current)['state'],'cancelled')
        self.assertEqual(self.store.read()['revision'],3)

    def test_no_card_on_failed_or_superseded_draft(self):
        self.turn()
        self.preview()
        self.assertIsNone(self.finish('failed'))
        self.turn()
        self.preview()
        with self.assertRaises(ValueError):
            self.preview(plan={'samples':[]})
        self.assertIsNone(self.finish())

    def test_confirmed_edit_and_pause_do_not_disable_owner(self):
        self.turn()
        self.preview()
        self.decision(self.finish())
        self.turn()
        state=self.call('inspect_setup',subscriptionId='weekly-reminder')
        self.assertEqual(state['selected']['match']['sourceId'],'weekly')
        plan=example('weekly')
        plan['sources'][0]['config']['days']='4'
        for sample in plan['samples']:
            sample['event']['data']['slot']='2030-01-03T16:30:00+08:00'
        self.preview(mode='update',plan=plan)
        self.decision(self.finish())
        self.assertEqual(self.store.read()['sources'][-1]['config']['days'],'4')
        self.turn()
        with self.assertRaises(ValueError):
            self.preview(mode='pause',ids=[CHAT_SUBSCRIPTION['id']])
        self.preview(mode='pause',ids=['weekly-reminder'])
        self.decision(self.finish())
        doc=self.store.read()
        self.assertTrue(doc['subscriptions'][0]['enabled'])
        self.assertFalse(doc['subscriptions'][1]['enabled'])
        self.assertEqual(doc['extensions']['local'],[INBOX])
        self.turn()
        self.preview(mode='update',plan=plan)
        self.decision(self.finish())
        self.assertTrue(self.store.read()['subscriptions'][1]['enabled'])

    def test_staged_external_setup_rechecks_prerequisites(self):
        self.turn()
        self.assertEqual(self.preview(mode='connect',connector='gitlab')['status'],'connection_required')
        card=self.finish()
        with self.assertRaises(ValueError):
            self.decision(card)
        plan=example('pipeline')
        doc=self.store.read()
        doc['sources'].extend(plan.pop('sources'))
        self.store.save(doc)
        self.assertEqual(self.reviews.visible(self.session)['state'],'recheck')
        self.turn()
        with patch.dict(os.environ,{'DEMO_GITLAB_READ_TOKEN':''}):
            self.assertEqual(self.preview(plan=plan)['status'],'blocked')
        blocked=self.finish()
        with patch.dict(os.environ,{'DEMO_GITLAB_READ_TOKEN':'dummy-value'}):
            with self.assertRaises(ValueError):
                self.decision(blocked)
            self.turn()
            result=self.call('inspect_setup')
            self.assertNotIn('dummy-value',json.dumps(result))
            self.assertEqual(self.preview(plan=plan)['status'],'awaiting_confirmation')
            card=self.finish()
        with patch.dict(os.environ,{'DEMO_GITLAB_READ_TOKEN':''}),self.assertRaises(ValueError):
            self.decision(card)
        self.assertEqual(len(self.store.read()['subscriptions']),1)

    def test_tool_token_and_cross_site_requests_cannot_confirm(self):
        self.turn()
        self.preview()
        card=self.finish()
        port=self.server.server_port
        headers={'Content-Type':'application/json','X-Event-Config':'1','Origin':f'http://127.0.0.1:{port}',
                 'Sec-Fetch-Site':'same-origin'}
        data=dict(op='setupDecision',id=card['id'],threadId=self.session.thread_id,action='apply')
        for extra in ({'Authorization':'Bearer test-bridge'}, {'Sec-Fetch-Site':'cross-site'},
                      {'Origin':'https://elsewhere.invalid'}, {'Origin':''}, {}):
            client=HTTPConnection('127.0.0.1',port,timeout=4)
            try:
                client.request('POST','/api/workspace',json.dumps(data),headers|extra)
                response=client.getresponse()
                response.read()
                self.assertEqual(response.status,403 if extra else 200)
                self.assertEqual(self.store.read()['revision'],2 if extra else 3)
            finally:
                client.close()

    def test_saving_recovered_after_interruption(self):
        self.turn()
        self.preview()
        card=self.finish()
        with patch.object(self.store,'save',side_effect=OSError('模拟写入前中断')):
            with self.assertRaises(OSError):
                self.decision(card)
        self.assertEqual(self.reviews.visible(self.session)['state'],'ready')
        save=self.store.save

        def interrupted(doc):
            save(doc)
            raise OSError('模拟原子替换后中断')

        with patch.object(self.store,'save',side_effect=interrupted), self.assertRaises(OSError):
            self.decision(card)
        restored=ConfigStore(self.store.path)
        self.assertEqual(restored.setup.visible(self.session)['state'],'saved')
        self.assertEqual(self.decision(card)['savedRevision'],3)
        self.assertEqual(self.store.read()['revision'],3)

    def test_timer_authorization_is_per_turn_and_revocable(self):
        self.turn()
        self.preview()
        self.decision(self.finish())
        doc=self.store.read()
        event,=adapters.timer(doc['sources'][-1],None,datetime(2030,1,4,8,30,15,tzinfo=timezone.utc))
        self.assertEqual(self.store.journal.route(doc,event,self.session.enqueue),(['weekly-reminder'],'queued'))
        self.running(event.id)
        self.call('get_event_definition',type=event.type)
        self.assertEqual(automatic_tools(self.store,asdict(event)),[INBOX])
        self.session.active_settings={'mcpServers':{'events':{'_autoApproved':[INBOX]}}}
        doc['subscriptions'][-1]['autoTools']=[]
        self.store.save(doc)
        self.assertFalse(automatic_tools(self.store,asdict(event)))
        with self.assertRaisesRegex(PermissionError,'撤销'):
            self.call(INBOX)
        self.assertEqual(self.store.mailbox.listing()['unread'],0)

    def test_upgrade_previous_chat_keeps_user_settings_and_off_state(self):
        path=self.directory/'earlier.json'
        before=prepare(initial_config(),example('weekly'))
        before['subscriptions'][0]['tools']=[]
        before['subscriptions'][-1].pop('autoTools',None)
        path.write_text(json.dumps(before),'utf-8')
        store=ConfigStore(path)
        after=store.read()
        self.assertEqual(after['revision'],2)
        self.assertFalse(after['secretary']['enabled'])
        self.assertEqual(after['subscriptions'][0],CHAT_SUBSCRIPTION)
        self.assertEqual(after['subscriptions'][1:],before['subscriptions'][1:])
        self.assertEqual(store.journal.revision(1),before)
        self.assertEqual(ConfigStore(path).read(),after)


if __name__=='__main__':
    unittest.main()
