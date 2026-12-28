"""用隔离工作台走本人配置、真实匹配和工具链路，外部目录与 GitLab 都为合成数据。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import json
from unittest.mock import Mock, patch

from configuration import ConfigStore, ConfigurationConflict, validate_config
from events import Event
from events.registry import ToolRefused
from events.routing import DurableBus, evaluate
from integrations import workflows
from integrations.setup_plan import compile_request
from web.workspace import workspace

if __package__:
    from .directory_fixture import Directory
    from .test_gitlab_reader import gitlab_stub, source, update
    from .test_setup import ConversationCase
else:
    from directory_fixture import Directory
    from test_gitlab_reader import gitlab_stub, source, update
    from test_setup import ConversationCase


class WorkflowCase(ConversationCase):
    def setUp(self):
        super().setUp()
        self.store.mailbox.notify = Mock()
        self.directory_mock = Directory()
        self.addCleanup(self.directory_mock.mocks().close)
        self.addCleanup(self.reviews.connections.close)
        self.bus = DurableBus(self.store, self.session.enqueue)

    def project(self, feed='merge_requests'):
        self.git = source(feed)
        doc = self.store.read()
        doc['sources'].append(self.git)
        self.store.save(doc)
        return self.git

    def visible(self):
        return self.reviews.visible(self.session)

    def open(self, key='', **answers):
        self.turn()
        state = self.call('inspect_setup', example='guide')
        self.assertIn(key or 'writing', {w['id'] for w in state['workflows']})
        self.call('propose_setup', mode='workflow', baseRevision=state['baseRevision'],
                  workflow=key, answers=answers)
        return self.finish()

    def connect(self, action, **kwargs):
        data = dict(op='setupConnection', threadId=self.session.thread_id, action=action, id=self.visible()['id'])
        return workspace(data | kwargs, self.store, self.session, self.agents, None)

    def group(self, **prefs):
        self.open('review', **prefs)
        self.connect('selectSource', workflow='review', field='chat')
        card = self.visible()
        self.assertTrue(card['sourceOnly'])
        self.assertEqual(len(card['form']['sections']), 1)
        self.connect('authorize', consent=True)
        self.reviews.connections.adapters['dingtalk'].worker.join(3)
        account = self.connect('status')['items'][0]['id']
        selection = dict(account=account, group='c-101', senders=['u-01'])
        with self.assertRaises(ValueError):
            self.connect('preview', selection=dict(selection, action='todos'))
        self.connect('preview', selection=selection)
        return self.visible()['answers']['chat']

    def prepare(self, key, **answers):
        self.decision(self.visible(), action='prepareWorkflow', workflow=key, answers=answers)
        return self.visible()

    def enable(self, key, **answers):
        self.open(key)
        card = self.prepare(key, **answers)
        self.assertFalse(card['blockers'])
        self.decision(card)
        return self.visible()

    def route(self, ident, sample, *, hit=True, lookup=True):
        now = datetime.now(timezone.utc).isoformat()
        event = Event(**(sample | dict(id=ident, receivedAt=now, occurredAt=now)))
        matches = self.bus.publish(event)
        self.assertEqual(bool(matches), hit)
        if hit:
            self.assertEqual(list(matches.values()), [None])
            self.running(ident)
            if lookup:
                return self.call('get_event_definition', type=sample['type'])

    def write(self, evidence, body='已核对', state='attention', **kwargs):
        return self.call('ext_local_update_case', receipt=evidence['receipt'], body=body, title='示例结果', state=state, **kwargs)

    def reply(self, current, key, **payload):
        result = self.store.mailbox.submit(dict(id=current['messageId'], version=current['version'],
                                                requestKey=key, **payload), self.session.enqueue)
        self.running(result['eventId'])
        definition = self.call('get_event_definition', type='inbox.responded')
        self.assertNotIn('send_inbox_message', str(definition))
        self.assertIn('ext_local_update_case', str(definition))
        return self.call('ext_local_read_case')


class Workflows(WorkflowCase):
    def test_workflow_is_inert_until_owner_verifies_and_enables(self):
        card = self.open()
        before = self.store.read()
        self.assertEqual({w['id'] for w in card['workflows']}, {'writing','review','pipeline','minutes'})
        with self.assertRaises(ValueError):
            self.decision(card)
        with self.assertRaises(ValueError):
            self.prepare('writing', tools=['anything'])
        proposal = self.prepare('writing')
        self.assertEqual(self.store.read(), before)
        self.assertEqual([s['matched'] for s in proposal['samples']], [True, False, True, False])
        self.assertEqual(self.store.mailbox.listing()['total'], 0)
        with self.assertRaises(ConfigurationConflict):
            self.decision(card)
        with self.assertRaises(ValueError):
            self.decision(proposal, answers=dict(name='其他'))
        self.assertEqual(self.reviews.recent(self.session.thread_id)['previousRequest'],
                         dict(mode='workflow', workflow='writing'))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.decision, [proposal, proposal]))
        self.assertEqual(results[0], results[1])
        doc = self.store.read()
        self.assertEqual(doc['revision'], before['revision'] + 1)
        self.assertEqual(doc['subscriptions'][:1], before['subscriptions'])
        self.assertEqual(len(doc['subscriptions']), 3)
        self.assertEqual(ConfigStore(self.store.path).read(), doc)

    def test_directory_authorization_and_recheck_no_unrelated_subscription(self):
        with gitlab_stub(self.project()):
            chat = self.group(focus='interaction')
            self.assertEqual(self.visible()['answers']['focus'], 'interaction')
            before = self.store.read()
            self.assertFalse(before['dingtalk']['accounts'])
            self.assertNotIn('demo:a', json.dumps(self.visible()))
            proposal = self.prepare('review', chat=chat, project='git')
            self.assertEqual(proposal['blockers'], [])
            self.assertEqual([s['matched'] for s in proposal['samples']], [True,False,True])
            self.assertNotIn('u-01', json.dumps(self.reviews.recent(self.session.thread_id)))
            self.directory_mock.left = True
            with self.assertRaises(ValueError):
                self.decision(proposal)
            self.assertEqual(self.store.read(), before)
            self.directory_mock.left = False
            self.decision(proposal)
            doc = self.store.read()
            self.assertEqual(len(doc['subscriptions']), 2)
            room = next(s for s in doc['sources'] if s['id']==chat)['config']['conversations'][0]
            self.assertTrue(room['onlyAtMe'])
            self.assertEqual([m['id'] for m in room['senders']], ['u-01'])

    def test_pipeline_failure_and_same_resource_recovery(self):
        with gitlab_stub(self.project('pipelines')) as calls:
            self.enable('pipeline', project='git')
            self.route('running',update(state='running'),hit=False)
            self.route('elsewhere',update(title='topic'),hit=False)
            self.route('unrelated',update(state='success'))
            self.assertEqual(self.call('ext_local_read_case')['status'], 'no_existing_case')
            self.assertFalse(calls)
            self.route('first',update())
            evidence = self.call('ext_local_read_case')
            self.assertFalse(evidence['canComplete'])
            with self.assertRaises(PermissionError):
                self.write(evidence, state='done')
            first = self.write(evidence)
            self.assertFalse(any('trace' in str(r.url) for r in calls))
            self.route('same',update())
            self.assertTrue(self.call('ext_local_read_case')['duplicate'])
            self.route('recovery',update(state='success'))
            with gitlab_stub(self.git,state='success'):
                result = self.call('ext_local_read_case')
                self.assertTrue(result['canComplete'])
                self.assertEqual(result['case']['version'], first['version'])
                done = self.write(result, state='done')
                self.assertEqual(done['messageId'],first['messageId'])
                self.assertEqual(self.store.mailbox.listing()['pending'], 0)

    def test_review_same_target_only_fresh_complete_evidence_can_close(self):
        with gitlab_stub(self.project()):
            chat = self.group()
            proposal = self.prepare('review',chat=chat,project='git')
            self.decision(proposal)
            initial, progress, later = [s['event'] for s in proposal['samples']]
            self.route('progress',progress,hit=False)
            self.route('first',initial)
            old = self.call('ext_local_read_case')
            self.assertTrue(old['canComplete'])
            first = self.write(old)
            self.route('same',later)
            self.assertTrue(self.call('ext_local_read_case')['duplicate'])
            self.route('next',later)
            with gitlab_stub(self.git,sha='d'*40):
                result = self.call('ext_local_read_case')
                self.assertEqual(result['case']['version'],first['version'])
            with self.assertRaises(ValueError):
                self.write(result,state='done')
            with gitlab_stub(self.git,sha='e'*40,diff=''):
                partial = self.call('ext_local_read_case')
                self.assertFalse(partial['canComplete'])
                with self.assertRaises(PermissionError):
                    self.write(partial,state='done')
            with gitlab_stub(self.git,sha='f'*40):
                done = self.write(self.call('ext_local_read_case'), state='done')
            self.assertEqual(done['messageId'],first['messageId'])
            self.assertEqual(self.store.mailbox.listing()['total'],1)

    def test_return_for_changes_requires_exact_confirmation_and_preserves_body(self):
        card = self.enable('writing')
        self.route('draft-1',card['samples'][0]['event'])
        initial = self.call('ext_local_read_case')
        with self.assertRaises(PermissionError):
            self.write(initial,state='done')
        first = self.write(initial,'第一稿')
        feedback = self.reply(first,'change01',text='确认，补充地点')
        self.assertFalse(feedback['canComplete'])
        question = self.write(feedback,'地点在哪里？',state='working')
        self.assertTrue(self.call('ext_local_read_case')['duplicate'])
        with self.assertRaises(ValueError):
            self.reply(question,'invalid',choice='确认定稿')
        update = self.reply(question,'place02',text='一号会议室')
        self.assertTrue(update['case']['needsInfo'])
        next_draft = self.write(update,'一号会议室开会')
        confirmed = self.reply(next_draft,'finish03',choice='确认定稿')
        self.assertTrue(confirmed['canComplete'])
        done = self.write(confirmed, '替换正文', state='done')
        self.assertEqual(done['messageId'], first['messageId'])
        self.assertEqual(self.store.mailbox.detail(first['messageId'])['body'],'一号会议室开会')
        box = self.store.mailbox
        ident = box.detail(first['messageId'])['latestEventId']
        matched = [s['id'] for s in self.store.journal.matched(ident)]
        latest, = box.deliveries(ident, matched)
        self.assertTrue(latest['confirmed'])
        self.assertEqual(latest['seq'], 4)
        # 旧版保存请求键与本人回执，但没有单独的执行订阅列。
        with box.db(True) as db:
            db.execute('DELETE FROM update_receipts WHERE event=?',(ident,))
        self.assertEqual(box.deliveries(ident, ['other', *matched]), [latest])
        self.assertIsNone(box.deliveries(ident, ['other'])[0]['subscription'])
        self.assertEqual(self.store.mailbox.listing()['pending'],0)

    def test_optional_feedback_respects_previous_choices_and_never_confirms(self):
        self.enable('writing')
        original = self.store.read()
        def options(doc):
            return next(s['caseBinding'] for s in doc['subscriptions']
                        if s.get('caseBinding', {}).get('kind')=='event')
        label = options(original)['confirmLabel']
        self.assertTrue(options(original).pop('feedback'))
        # 已安装的旧模板可以继续使用，没有提示也不会偷偷改写订阅。
        self.store.save(original)
        self.assertNotIn('feedback', options(self.store.read()))
        for invalid in ([label], ['重复', '重复'], ['a','b','c','d'], ['a\nb'], None, '填入意见'):
            trial = self.store.read()
            options(trial)['feedback'] = invalid
            with self.assertRaises(ValueError):
                validate_config(trial)
        doc = self.store.read()
        options(doc)['feedback'] = ['补充数量']
        for sub in doc['subscriptions']:
            if sub.get('caseBinding'):
                sub['enabled'] = False
        self.store.save(doc)
        self.open('writing')
        new = self.prepare('writing')
        self.assertEqual(options(new)['feedback'], ['补充数量'])

    def test_custom_template_reuses_capabilities_without_code_or_automatic_updates(self):
        local = self.directory / 'guides' / 'workflows'
        local.mkdir(parents=True)
        doc = deepcopy(workflows.library(self.store)['writing'])
        doc['name'] = '采购清单核对'
        doc['fields'][0]['default'] = '采购申请'
        doc['plan']['subscriptions'][0]['rules'][0]['rules'] = ['计算件数并请本人核对。']
        doc['plan']['subscriptions'][0]['caseBinding']['confirmLabel'] = '数量无误'
        path = local / 'inventory.json'
        path.write_text(json.dumps(doc), 'utf-8')
        self.open('inventory')
        proposal = self.prepare('inventory')
        self.assertEqual(proposal['subscriptions'][0]['rules'][0]['rules'], ['计算件数并请本人核对。'])
        before = self.store.read()
        doc['name'] = '变更标题'
        path.write_text(json.dumps(doc), 'utf-8')
        with self.assertRaisesRegex(ValueError, '模板已变化'):
            self.decision(proposal)
        self.assertEqual(before,self.store.read())
        card = self.enable('inventory')
        self.assertEqual(card['answers']['name'], '采购申请')
        before = self.store.read()
        path.write_text('{"enabled":false}', 'utf-8')
        (local/'writing.json').write_text('{"enabled":false}', 'utf-8')
        (local/'pipeline.json').write_text('{"name":"a","name":"b"}', 'utf-8')
        self.assertEqual(set(workflows.library(self.store)), {'review','minutes'})
        self.assertEqual(self.store.read(), before)
        self.route('list-1',card['samples'][0]['event'])
        first = self.write(self.call('ext_local_read_case'),'共四件')
        with self.assertRaises(ValueError):
            self.reply(first,'bad-key1',choice='确认定稿')
        approved = self.reply(first,'yes-key1',choice='数量无误')
        self.assertTrue(approved['canComplete'])
        self.write(approved,state='done')

    def test_permissions_must_be_chosen_and_original_range_pinned(self):
        with gitlab_stub(self.project('pipelines')):
            view = self.open('pipeline', project='git', logs='excerpt', branch='topic')
            self.assertEqual(view['answers'],{'branch':'topic'})
            card = self.prepare('pipeline', project='git', branch='topic')
            self.assertFalse(card['subscriptions'][0]['caseBinding']['includeLogs'])
            self.decision(card)
            current = self.store.read()
            for key, value in (('url','https://new.example.org'),('project','other/sample'),('tokenEnv','OTHER_TOKEN')):
                changed = deepcopy(current)
                changed['sources'][-1]['config'][key] = value
                with self.assertRaisesRegex(ValueError,'范围发生变化'):
                    validate_config(changed)
            before = self.store.read()
            self.open('pipeline')
            request = self.prepare('pipeline',project='git',branch='topic',logs='excerpt')
            self.assertIn('将允许读取',str(request['external']))
            self.assertEqual(before,self.store.read())
            self.decision(request)
            doc = self.store.read()
            sub = doc['subscriptions'][-1]
            self.assertTrue(sub['caseBinding']['includeLogs'])
            sub['autoTools'] = []
            sub['name'] = '自定义名称'
            sub['rules'][0]['rules'].append('保留我自己的判断标准。')
            self.store.save(doc)
            self.open('pipeline')
            reduced = self.prepare('pipeline',project='git',branch='topic',logs='status')
            self.assertIn('取消读取任务日志',str(reduced['external']))
            self.assertIn('每次核对事项需确认',str(reduced['external']))
            self.assertTrue(self.store.read()['subscriptions'][-1]['caseBinding']['includeLogs'])
            self.decision(reduced)
            saved = self.store.read()['subscriptions'][-1]
            self.assertFalse(saved['caseBinding']['includeLogs'])
            self.assertEqual(saved['rules'], sub['rules'])
            self.assertEqual(saved['name'], sub['name'])
            self.assertEqual(saved['autoTools'], [])

    def test_changed_preferences_update_generated_rules_but_not_custom_edits(self):
        original = self.enable('writing', tone='natural')
        self.decision(original, action='stopWorkflow')
        updated = self.enable('writing', tone='formal')
        self.assertNotIn('retainedFields', updated)
        saved = self.store.read()
        for sub in saved['subscriptions'][1:]:
            self.assertIn('正式精炼', str(sub['rules']))
            self.assertNotIn('简洁自然', str(sub['rules']))
        custom = saved['subscriptions'][1]
        custom['rules'][0]['rules'] = ['按本人指定语气整理。']
        custom['autoTools'] = []
        self.store.save(saved)
        self.open('writing')
        card = self.prepare('writing', tone='natural')
        self.assertEqual(card['retainedFields'], ['tone'])
        self.assertEqual(card['subscriptions'][0]['rules'], custom['rules'])
        self.decision(card)
        self.assertEqual(self.visible()['retainedFields'], ['tone'])
        first, second = self.store.read()['subscriptions'][1:]
        self.assertEqual(first['autoTools'], [])
        self.assertEqual(first['rules'], custom['rules'])
        self.assertIn('简洁自然', str(second['rules']))
        with self.assertRaises(ValueError):
            validate_config(saved | dict(subscriptions=[saved['subscriptions'][0] | dict(workflowDefaults={})]))

    def test_renamed_entry_is_disclosed_before_confirm_and_cancel_does_not_rename(self):
        self.enable('writing')
        saved = self.store.read()
        next(s for s in saved['sources'] if s['kind']=='manual')['name'] = '我的入口'
        self.store.save(saved)
        self.open('writing')
        before = self.store.read()
        card = self.prepare('writing')
        self.assertIn('将入口「我的入口」改名为「通知草稿」', str(card['external']))
        self.decision(card, action='cancel')
        self.assertEqual(self.store.read(), before)

    def test_changing_project_after_pause_rechecks_generated_names_and_rules(self):
        with gitlab_stub(self.project('pipelines')):
            card = self.enable('pipeline', project='git')
            self.decision(card, action='stopWorkflow')
            saved = self.store.read()
            git = next(s for s in saved['sources'] if s['id'] == 'git')
            original = git['config']['project']
            git['config']['project'] = 'other/team'
            self.store.save(saved)
            self.open('pipeline')
            update = self.prepare('pipeline', project='git')
            self.assertIn('重新核对', str(update['external']))
            self.decision(update)
            sub = self.store.read()['subscriptions'][-1]
            for field in ('name', 'rules'):
                self.assertIn('other/team', str(sub[field]))
                self.assertNotIn(original, str(sub[field]))
            self.decision(self.visible(), action='stopWorkflow')
            config = self.store.read()
            config['subscriptions'][-1]['rules'][0]['rules'].append('仅限 other/team。')
            next(s for s in config['sources'] if s['id'] == 'git')['config']['project'] = original
            self.store.save(config)
            self.open('pipeline')
            with self.assertRaisesRegex(ValueError, '来源和自定义规则'):
                self.prepare('pipeline', project='git')

    def test_changed_filters_keep_narrower_match_and_prevent_duplicate_log_grants(self):
        with gitlab_stub(self.project('pipelines')):
            self.enable('pipeline', project='git', logs='excerpt')
            saved = self.store.read()
            match = saved['subscriptions'][-1]['match']
            branch = dict(path='data.title',value=match.pop('data.title'))
            project = dict(path='data.project',value=self.git['config']['project'])
            match['$groups'].insert(0, dict(mode='all', rows=[branch, project]))
            self.store.save(saved)
            self.enable('pipeline', project='git', logs='status')
            sub = self.store.read()['subscriptions'][-1]
            self.assertEqual(sub['match'], match)
            self.assertFalse(sub['caseBinding']['includeLogs'])
            before = self.store.read()
            before['subscriptions'][-1]['match']['$groups'][0]['rows'][0]['value'] = 'release'
            before['subscriptions'][-1]['caseBinding']['includeLogs'] = True
            self.store.save(before)
            self.open('pipeline')
            current = self.store.read()
            with self.assertRaisesRegex(ValueError, '原订阅'):
                self.prepare('pipeline', project='git', branch='main', logs='status')
            with self.assertRaisesRegex(ValueError, '避免重复处理'):
                self.prepare('pipeline', project='git', branch='release', logs='status')
            self.assertEqual(self.store.read(),current)

    def test_specific_number_does_not_hide_overlap_or_block_renewal(self):
        with gitlab_stub(self.project('pipelines')):
            self.enable('pipeline', project='git', logs='excerpt')
            saved = self.store.read()
            match = saved['subscriptions'][-1]['match']
            match['$groups'].append(dict(mode='all', rows=[
                dict(path='data.number', value='209'), dict(path='data.sha',value='b'*40)]))
            self.store.save(saved)
            before = self.store.read()
            self.open('pipeline')
            card = self.prepare('pipeline', project='git', logs='status')
            self.assertEqual([s['matched'] for s in card['samples']], [True,False,True])
            for sample in card['samples']:
                data = sample['event']['data']
                self.assertEqual(data['number'],'209')
                self.assertEqual(data['sha'],'b'*40)
                self.assertTrue(data['url'].endswith('/209'))
            self.assertEqual(before,self.store.read())
            self.decision(card)
            self.assertFalse(self.store.read()['subscriptions'][-1]['caseBinding']['includeLogs'])
            self.enable('pipeline', project='git', logs='excerpt')
            doc = self.store.read()
            doc['subscriptions'][-1]['match']['data.title'] = 'release'
            self.store.save(doc)
            self.open('pipeline')
            with self.assertRaisesRegex(ValueError,'重叠.*可读取脱敏日志摘要'):
                self.prepare('pipeline', project='git', branch='release', logs='status')
            self.assertEqual(len(self.store.read()['subscriptions']),2)
            # 另一个独立分支不受影响。
            self.enable('pipeline', project='git', branch='next', logs='status')
            self.assertEqual(len(self.store.read()['subscriptions']),3)

    def test_new_overlap_after_manual_edit_refuses_both_before_project_read(self):
        with gitlab_stub(self.project('pipelines')) as calls:
            self.enable('pipeline', project='git', logs='excerpt')
            self.enable('pipeline', project='git', branch='secondary', logs='status')
            doc = self.store.read()
            doc['subscriptions'][-1]['match']['data.title'] = 'main'
            self.store.save(doc)
            now = datetime.now(timezone.utc).isoformat()
            event = Event(**(update() | dict(id='manual-overlap', receivedAt=now, occurredAt=now)))
            ids = [s['id'] for s in doc['subscriptions'][1:]]
            self.assertEqual(set(self.bus.publish(event)),set(ids))
            self.running(event.id)
            self.call('get_event_definition', type=event.type)
            with self.assertRaisesRegex(ToolRefused,'subscriptionId'):
                self.call('ext_local_read_case')
            with self.assertRaises(PermissionError):
                self.call('ext_local_read_case',subscriptionId='not-granted')
            for sid in ids:
                with self.assertRaisesRegex(ToolRefused,'多条相同用途'):
                    self.call('ext_local_read_case',subscriptionId=sid)
            self.assertEqual(calls, [])
            self.assertEqual(self.store.mailbox.listing()['total'],0)

    def test_missing_credential_and_stale_card_refresh(self):
        with patch.dict('os.environ', {}, clear=True):
            self.open('pipeline')
            self.project('pipelines')
            self.assertEqual(self.visible()['state'],'stale')
            self.assertTrue(self.visible()['canRefreshSources'])
            self.connect('refreshSources')
            self.assertEqual(self.visible()['state'],'ready')
            with self.assertRaises(ValueError):
                self.connect('refreshSources')
            plan = self.prepare('pipeline',project='git')
            self.assertTrue(plan['blockers'])
            with self.assertRaises(ValueError):
                self.decision(plan)
            self.assertEqual(len(self.store.read()['subscriptions']),1)

    def test_receipt_authority_expires_and_is_scoped_to_original_event(self):
        card = self.enable('writing')
        sample = card['samples'][0]['event']
        self.route('first',sample,lookup=False)
        with self.assertRaises(PermissionError):
            self.call('ext_local_read_case')
        self.call('get_event_definition',type=sample['type'])
        with self.assertRaises(ValueError):
            self.call('ext_local_read_case',url='https://example.org')
        evidence = self.call('ext_local_read_case')
        self.route('second',sample)
        with self.assertRaises(PermissionError):
            self.write(evidence)
        other = self.call('ext_local_read_case')
        with self.store.journal.db() as db:
            db.execute('UPDATE case_evidence SET created=0')
        with self.assertRaises(PermissionError):
            self.write(other)
        fresh = self.call('ext_local_read_case')
        with self.store.journal.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM case_evidence').fetchone()[0],1)
        self.decision(card,action='stopWorkflow')
        with self.assertRaises(PermissionError):
            self.write(fresh)
        self.assertEqual(self.store.mailbox.listing()['total'],0)
        reactivated = self.store.read()
        for sub in reactivated['subscriptions']:
            sub['enabled'] = True
        self.store.save(reactivated)
        with self.assertRaisesRegex(ToolRefused, '配置已变化'):
            self.write(fresh)
        self.write(self.call('ext_local_read_case'))
        self.assertEqual(self.store.mailbox.listing()['total'],1)

    def test_pause_failure_and_restart_cannot_misreport_status(self):
        card = self.enable('writing')
        with patch.object(self.store, 'save', side_effect=OSError('write failed')):
            with self.assertRaises(OSError):
                self.decision(card,action='stopWorkflow')
        self.assertFalse(self.visible().get('stopped'))
        self.assertTrue(all(s['enabled'] for s in self.store.read()['subscriptions']))
        save = self.store.save
        def interrupted(doc):
            save(doc)
            raise OSError('interrupted')
        with patch.object(self.store, 'save', side_effect=interrupted):
            with self.assertRaises(OSError):
                self.decision(card,action='stopWorkflow')
        after = ConfigStore(self.store.path).setup.visible(self.session)
        self.assertEqual(after['state'],'saved')
        self.assertTrue(after['stopped'])
        self.assertFalse(any(s['enabled'] for s in self.store.read()['subscriptions'][1:]))
        self.assertTrue(self.store.read()['subscriptions'][0]['enabled'])
        revision = self.store.read()['revision']
        self.decision(card, action='stopWorkflow')
        self.assertEqual(self.store.read()['revision'], revision)
        self.enable('writing')
        self.assertEqual(len(self.store.read()['subscriptions']),3)
        self.assertTrue(all(s['enabled'] for s in self.store.read()['subscriptions']))

    def test_approval_can_be_revoked_during_network_access(self):
        with gitlab_stub(self.project('pipelines')):
            card = self.enable('pipeline', project='git', logs='excerpt')
            self.route('pipeline-start',update())
            def pause(request, data):
                if request.url.path.endswith('/trace'):
                    self.decision(card,action='stopWorkflow')
            with gitlab_stub(self.git,hook=pause),self.assertRaisesRegex(ToolRefused, '配置已变化'):
                self.call('ext_local_read_case')
            self.assertEqual(self.store.mailbox.listing()['total'],0)

    def test_setup_plan_cannot_bypass_workflow_checks(self):
        self.open('writing')
        card = self.prepare('writing')
        plan = dict(subscriptions=deepcopy(card['subscriptions']), sources=card['sources'],
                    samples=[dict(event=e['event'],hits=e['hits']) for e in card['samples']])
        for sub in plan['subscriptions']:
            sub.pop('enabled',None)
        before = self.store.read()
        for strip in (False, True):
            if strip:
                for sub in plan['subscriptions']:
                    del sub['caseBinding']
            with self.assertRaises(ValueError):
                compile_request(before, dict(mode='create',baseRevision=before['revision'],plan=plan))
        self.assertEqual(before,self.store.read())

    def test_upgrade_does_not_take_custom_agent_names(self):
        from sessions.config import session_defaults
        doc = self.store.read()
        for name in ('read_case', 'update_case'):
            doc['agentTools'].append(dict(session_defaults(), id='legacy_'+name, name=name, enabled=False,
                                          displayName='已有工具', description='本机工具', projects=[]))
        saved = self.store.save(doc)
        self.assertEqual(ConfigStore(self.store.path).read(), saved)
        self.enable('writing')
        self.assertEqual(self.store.read()['agentTools'], saved['agentTools'])

    def test_demo_sentences_match_real_rules_and_missing_evidence_can_recover(self):
        with gitlab_stub(self.project(),diff=''):
            chat = self.group()
            proposal = self.prepare('review',chat=chat,project='git')
            self.decision(proposal)
            sample = deepcopy(proposal['samples'][0]['event'])
            for item, hit in zip(proposal['workflows'][0]['demo'], [True,False,True,True,True], strict=True):
                sample['data']['content'][0]['text'] = item['event']
                self.assertEqual(bool(evaluate(self.store.read(),sample)[1]), hit, item['event'])
            self.route('gap',sample)
            first = self.write(self.call('ext_local_read_case'),state='working')
            self.route('gap-again',sample)
            self.assertTrue(self.call('ext_local_read_case')['duplicate'])
            self.assertEqual(self.store.mailbox.notify.call_count,1)
        with gitlab_stub(self.git):
            self.route('gap-filled',sample)
            more = self.call('ext_local_read_case')
            self.assertFalse(more['duplicate'])
            self.assertTrue(more['canComplete'])
            self.assertEqual(first['messageId'], self.write(more,state='done')['messageId'])

    def test_multi_project_number_needs_a_unique_target_before_network(self):
        with gitlab_stub(self.project()) as calls:
            chat = self.group()
            proposal = self.prepare('review',chat=chat,project='git')
            self.decision(proposal)
            doc = self.store.read()
            other = deepcopy(self.git)
            other['id'] = 'other'
            other['config']['project'] = 'demo/other'
            doc['sources'].append(other)
            self.store.save(doc)
            self.enable('review',chat=chat,project='other')
            now = datetime.now(timezone.utc).isoformat()
            sample = deepcopy(proposal['samples'][-1]['event'])
            subs = [s['id'] for s in self.store.read()['subscriptions'][1:]]
            def publish(ident):
                event = Event(**sample,id=ident,occurredAt=now,receivedAt=now)
                self.assertEqual(set(self.bus.publish(event)),set(subs))
                self.running(ident)
                self.call('get_event_definition',type=sample['type'])
            publish('ambiguous')
            with self.assertRaisesRegex(ToolRefused,'subscriptionId'):
                self.call('ext_local_read_case')
            for sid in subs:
                with self.assertRaisesRegex(ValueError,'多个项目'):
                    self.call('ext_local_read_case',subscriptionId=sid)
            self.assertEqual(calls,[])
            cfg = self.git['config']
            sample['data']['content'][0]['text'] = f"请评审 {cfg['url']}/{cfg['project']}/-/merge_requests/42"
            publish('unique')
            with self.assertRaises(ValueError):
                self.call('ext_local_read_case',subscriptionId=subs[1])
            self.assertEqual(calls,[])
            info = self.call('ext_local_read_case',subscriptionId=subs[0])
            self.write(info,subscriptionId=subs[0])
            self.assertEqual(len(calls),4)
            self.assertEqual(self.store.mailbox.listing()['total'],1)

    def test_identically_named_tag_never_grants_branch_log_access(self):
        self.project('pipelines')
        with gitlab_stub(self.git):
            self.enable('pipeline',project='git',logs='excerpt')
        for tag in (True,None):
            def switch(request, item):
                if isinstance(item,dict):
                    item['tag'] = tag
            with gitlab_stub(self.git,hook=switch) as calls:
                self.route('tag-'+str(tag),update())
                with self.assertRaisesRegex(ValueError, '分支或标签'):
                    self.call('ext_local_read_case')
                self.assertEqual(len(calls),1)
        self.assertEqual(self.store.mailbox.listing()['total'],0)

    def test_steering_expiry_cannot_refresh_a_replaced_question(self):
        card = self.open()
        self.reviews.expire_card(card['id'])
        stale = self.visible()
        self.assertEqual(stale['state'],'stale')
        self.assertFalse(stale.get('canRefreshSources'))
        with self.assertRaises(ValueError):
            self.connect('refreshSources')
