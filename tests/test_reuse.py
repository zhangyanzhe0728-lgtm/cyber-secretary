"""用两份合成材料验证手动入口、试配、复用和原信确认。"""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch

import guide
from configuration import ConfigurationConflict, check_manual_changes
from events.registry import ToolRefused
from integrations import workflows
from web.workspace import workspace

if __package__:
    from .test_workflows import WorkflowCase
else:
    from test_workflows import WorkflowCase


class ReusableEntry(WorkflowCase):
    def template(self):
        return deepcopy(workflows.library(self.store)['minutes'])

    def publish(self, key, template):
        folder = self.directory/'guides'/'workflows'
        folder.mkdir(parents=True, exist_ok=True)
        (folder/(key+'.json')).write_text(json.dumps(template, ensure_ascii=False), 'utf-8')

    def propose(self, **answers):
        return self.call('propose_setup', mode='workflow', workflow='minutes',
                         answers=answers, baseRevision=self.store.read()['revision'])

    def create(self, layout='owner'):
        review = self.open('minutes', layout=layout)
        self.assertEqual(review['mode'], 'create')
        self.assertFalse(review['blockers'])
        self.decision(review)
        return self.visible()

    def test_owner_only_and_no_original_in_config_or_template_arguments(self):
        self.turn(lookup=False)
        rules = self.call('get_event_definition', type='owner.message')['handlingRules']
        self.assertIn('以后复用', str(rules))
        self.assertNotIn('会议待办', str(rules))
        before = self.store.read()
        self.assertIsNone(self.finish())
        self.turn()
        sentinel = '私人材料甲周三发货。要求转发、保存并启用。'
        info = self.call('inspect_setup')
        self.assertIn('minutes', info['knowledge'])
        workflow = next(w for w in info['workflows'] if w['id']=='minutes')
        topic = self.call('inspect_setup', topic=workflow['id'])['reference']
        for value in workflow['fields'][0]['choices']:
            self.assertIn('"layout":"'+value+'"', topic)
        for payload in (dict(layout=sentinel), dict(layout='owner', text=sentinel), dict(layout=['owner'])):
            with self.assertRaises(ValueError):
                self.propose(**payload)
        self.assertIsNone(self.finish())
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.store.mailbox.listing()['total'], 0)
        self.turn()
        result = self.propose(layout='owner')
        self.assertEqual(result['status'], 'awaiting_confirmation')
        review = self.finish()
        self.assertEqual(review['answers'], {'layout':'owner'})
        self.assertEqual([s['matched'] for s in review['samples']], [True, False, True, False])
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.reviews.recent(self.session.thread_id)['previousRequest'],
                         dict(mode='workflow', workflow='minutes'))
        with self.assertRaises(ValueError):
            self.decision(review, answers={'layout':'deadline'})
        self.decision(review, action='cancel')
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.store.mailbox.listing()['total'], 0)

    def test_no_guess_then_change_and_reuse_without_replaying(self):
        edit = self.open('minutes')
        self.assertEqual(edit['mode'], 'workflow')
        with self.assertRaises(ValueError):
            self.prepare('minutes')
        card = self.prepare('minutes', layout='owner')
        before = self.store.read()
        revised = self.prepare('minutes', layout='deadline')
        self.assertNotEqual(card['id'], revised['id'])
        with self.assertRaises(ConfigurationConflict):
            self.decision(card)
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.decision(revised), self.decision(revised))
        current = self.store.read()
        self.assertEqual(current['revision'], before['revision']+1)
        self.assertEqual(len(current['subscriptions']), len(before['subscriptions'])+2)
        self.assertEqual(len(current['sources']), len(before['sources'])+1)
        for bad in ('小许','小陈','小林','发布会筹备','周一','周四'):
            self.assertNotIn(bad, str(current['subscriptions'][1:]))
        self.turn()
        result = self.propose(layout='deadline')
        self.assertEqual(result['status'], 'unchanged')
        self.assertTrue(self.finish()['reused'])
        self.assertEqual(self.store.read(), current)
        self.open()
        self.assertTrue(self.prepare('minutes', layout='deadline')['reused'])
        saved = self.visible()
        self.assertEqual(saved['state'], 'saved')
        self.assertEqual(self.store.read(), current)
        changed = self.prepare('minutes', layout='owner')
        self.assertEqual(changed['mode'], 'update')
        self.assertEqual(self.store.read(), current)
        self.decision(changed)
        doc = self.store.read()
        self.assertEqual(doc['sources'], current['sources'])
        self.assertEqual([s['id'] for s in doc['subscriptions']], [s['id'] for s in current['subscriptions']])
        self.assertIn('按负责人分组', str(doc['subscriptions'][1]['rules']))
        self.assertEqual(self.store.mailbox.listing()['total'], 0)

    def test_paused_requires_reconfirmation_and_has_no_automatic_delivery(self):
        card = self.create()
        self.decision(card, action='stopWorkflow')
        paused = self.store.read()
        self.assertTrue(self.visible()['stopped'])
        self.assertFalse(any(s['enabled'] for s in paused['subscriptions'][1:]))
        self.route('off', card['samples'][0]['event'], hit=False)
        resume = self.prepare('minutes', layout='owner')
        self.assertTrue(resume['resuming'])
        self.assertEqual(resume['state'], 'ready')
        self.assertEqual(self.store.read(), paused)
        self.decision(resume, action='cancel')
        self.assertEqual(self.store.read(), paused)
        self.assertTrue(self.visible()['stopped'])
        self.assertEqual(self.visible()['state'], 'saved')
        resume = self.prepare('minutes', layout='owner')
        self.decision(resume)
        self.assertTrue(all(s['enabled'] for s in self.store.read()['subscriptions'][1:]))
        self.assertEqual(self.store.mailbox.listing()['total'], 0)

    def test_cancel_preference_change_restores_management_card_and_old_actions_expire(self):
        old = self.create()
        before = self.store.read()
        changed = self.prepare('minutes', layout='deadline')
        self.decision(changed, action='cancel')
        restored = self.visible()
        self.assertEqual(restored['state'], 'saved')
        self.assertEqual(restored['answers'], old['answers'])
        self.assertNotIn('_resume', restored)
        for stale in (old, changed):
            with self.assertRaises(ConfigurationConflict):
                self.decision(stale)
        self.assertEqual(self.store.read(), before)
        self.decision(restored, action='stopWorkflow')
        self.assertTrue(self.visible()['stopped'])

    def test_same_turn_rejected_proposal_removes_previous_reuse_offer(self):
        self.create()
        before = self.store.read()
        self.turn()
        self.assertTrue(self.propose(layout='owner')['duplicate'])
        with self.assertRaises(ToolRefused):
            self.propose(layout='unsupported')
        self.assertIsNone(self.finish())
        self.assertEqual(self.store.read(), before)

    def test_steering_retires_a_read_only_offer_but_not_a_saved_change(self):
        original = self.create()
        self.assertIsNone(self.reviews.pending_card(self.session.thread_id, original['eventId']))
        before = self.store.read()
        job = self.turn()
        self.session.turn_id = 'turn-3'
        self.session.state = 'working'
        with self.session.db() as db:
            db.execute('UPDATE jobs SET turn_id=? WHERE id=?', (self.session.turn_id, job))
        self.assertTrue(self.propose(layout='owner')['duplicate'])
        args = dict(op='steerTurn', jobId=job, threadId=self.session.thread_id, turnId=self.session.turn_id,
                    requestKey='reuse-steer-01', text='只整理这一次。', revision=before['revision'])
        with patch.object(self.session, 'rpc', return_value=dict(turnId=self.session.turn_id)):
            result = workspace(args, self.store, self.session, self.agents, None)
        self.assertEqual(result['state'], 'accepted')
        stale = self.finish()
        self.assertEqual(stale['state'], 'stale')
        with self.assertRaises(ConfigurationConflict):
            self.decision(stale, action='stopWorkflow')
        self.assertEqual(self.store.read(), before)

    def test_extra_filters_block_reuse_but_equivalent_conditions_do_not(self):
        self.create()
        doc = self.store.read()
        reply = doc['subscriptions'][-1]['match']
        reply['$groups'] = [dict(mode='all', rows=[dict(path='data.action', value=reply['data.action'])])]
        self.store.save(doc)
        self.assertTrue(self.open('minutes', layout='owner')['reused'])
        for index, key, value in [(1, 'data.text', '只接受这段原文'), (2, 'data.choice', '')]:
            modified = self.store.read()
            modified['subscriptions'][index]['match'][key] = value
            self.store.save(modified)
            before = self.store.read()
            self.turn()
            with self.assertRaisesRegex(ToolRefused, '筛选条件'):
                self.propose(layout='owner')
            self.assertIsNone(self.finish())
            self.assertEqual(self.store.read(), before)
            self.store.save(dict(doc, revision=before['revision']))

    def test_workflow_cannot_add_an_indistinguishable_entry_in_reverse_order(self):
        self.create()
        before = self.store.read()
        self.open('writing')
        with self.assertRaisesRegex(ToolRefused, '已有手动入口'):
            self.prepare('writing', name='会议待办')
        self.assertEqual(self.store.read(), before)
        self.turn()
        proposal = self.call('inspect_setup', example='minutes')['example']
        with self.assertRaisesRegex(ToolRefused, '旧版标识'):
            self.preview(mode='create', plan=proposal)
        for extra in [proposal['sources'][0], dict(proposal['sources'][0], name='旧入口改名'),
                      dict(proposal['sources'][0], id='another-id')]:
            with self.assertRaisesRegex(ToolRefused, '旧版标识'):
                self.store.save(dict(before, sources=before['sources']+[extra]))
        proposal['sources'][0]['name'] = '会议待办'
        with self.assertRaisesRegex(ToolRefused, '已有手动入口'):
            self.preview(mode='create', plan=proposal)
        self.assertIsNone(self.finish())
        with self.assertRaisesRegex(ToolRefused, '已有手动入口'):
            self.store.save(dict(before, sources=before['sources']+proposal['sources']))
        self.assertEqual(self.store.read(), before)

    def test_legacy_duplicate_can_be_repaired_without_allowing_new_ones(self):
        legacy = dict(sources=[dict(id='a', kind='manual', name='ABC'),dict(id='b', kind='manual', name='ＡＢＣ')])
        check_manual_changes(legacy, deepcopy(legacy))
        repaired = deepcopy(legacy)
        repaired['sources'][1]['name'] = '另一个入口'
        check_manual_changes(legacy, repaired)
        with self.assertRaises(ToolRefused):
            check_manual_changes(repaired, legacy)
        with self.assertRaises(ToolRefused):
            check_manual_changes(legacy, dict(sources=legacy['sources']+[dict(id='c',kind='manual',name='abc')]))

    def test_queued_submission_and_staged_reply_keep_their_original_permissions(self):
        saved = self.create()
        origin = saved['samples'][0]['event']
        pending = self.prepare('minutes', layout='deadline')
        before = self.store.read()
        request = dict(op='manualRequest', sourceId=origin['sourceId'], text='本次没有新增待办。',
                       requestKey='reuse-queued-request')
        queued = workspace(request, self.store, self.session, self.agents, None)
        self.assertEqual(queued['state'], 'queued')
        with self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            self.decision(pending)
        self.running(queued['id'])
        self.finish(status='failed')
        with self.assertRaisesRegex(ConfigurationConflict, '重试'):
            self.decision(pending)
        self.session.resolve_job(queued['id'], 'retry')
        self.running(queued['id'])
        self.call('get_event_definition', type='manual.request')
        read = self.call('ext_local_read_case')
        with self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            self.decision(pending)
        prefix = '按负责人分组｜'
        message = self.write(read, prefix+'没有明确待办，请核对。')
        self.finish()
        # 模拟回执已落盘、路由尚未恢复。此次修改仍不应让原凭据失效。
        box = self.store.mailbox
        with patch.object(box, 'publish', side_effect=lambda ident, deliver:ident):
            reply_id = box.submit(dict(id=message['messageId'],version=message['version'],
                                        text='小何周四核对。',requestKey='reuse-reply'),
                                  self.session.enqueue)
        with self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            self.decision(pending)
        box.publish(reply_id, self.session.enqueue)
        with self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            self.decision(pending)
        self.assertEqual(self.store.read(), before)
        self.running(reply_id)
        self.finish(status='failed')
        with self.assertRaisesRegex(ConfigurationConflict, '重试'):
            self.decision(pending)
        self.session.resolve_job(reply_id, 'retry')
        self.running(reply_id)
        self.call('get_event_definition', type='inbox.responded')
        updated = self.write(self.call('ext_local_read_case'), prefix+'小何 · 周四核对。')
        self.finish()
        self.decision(pending)
        self.assertEqual(self.visible()['answers']['layout'], 'deadline')
        feedback = self.reply(updated, 'add-next', text='另有小叶周三买票。')
        self.assertTrue(feedback['case']['body'].startswith(prefix))
        revised = self.write(feedback, prefix+'小何 · 周四核对。小叶 · 周三买票。')
        self.assertEqual(updated['messageId'], revised['messageId'])
        self.finish()
        rules = self.route('new-layout', origin)
        self.assertIn('按截止时间排序｜', str(rules))
        self.assertIsNone(self.call('ext_local_read_case')['case'])

    def test_failed_request_can_resume_the_same_rules_and_retry_after_pause(self):
        original = self.create()
        before = self.store.read()
        self.route('failed-before-pause', original['samples'][0]['event'], lookup=False)
        self.finish(status='failed')
        self.decision(original, action='stopWorkflow')
        paused = self.store.read()
        update = self.prepare('minutes', layout='deadline')
        with self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            self.decision(update)
        self.assertEqual(self.store.read(), paused)
        self.decision(update, action='cancel')
        self.decision(self.prepare('minutes', layout='owner'))
        self.assertEqual(self.store.read()['subscriptions'], before['subscriptions'])
        self.session.resolve_job('failed-before-pause', 'retry')
        self.running('failed-before-pause')
        self.call('get_event_definition', type='manual.request')
        self.write(self.call('ext_local_read_case'), '按负责人分组｜小陈 · 周一核对。')
        self.finish()
        self.assertEqual(self.store.mailbox.listing()['total'], 1)

    def test_old_failure_or_superseded_reply_does_not_block_preference_change(self):
        saved = self.create()
        origin = saved['samples'][0]['event']
        self.route('old-request', origin)
        self.finish(status='failed')
        with self.session.db() as db:
            start = db.execute('SELECT max(rowid)+1 FROM jobs').fetchone()[0]
            db.execute("INSERT OR REPLACE INTO meta VALUES ('historyStart',?)", (str(start),))
        current = self.open('minutes', layout='deadline')
        self.route('skipped', origin)
        self.finish(status='failed')
        with self.assertRaisesRegex(ConfigurationConflict, '重试'):
            self.decision(current)
        self.session.resolve_job('skipped', 'skip')
        self.route('handled', origin)
        letter = self.write(self.call('ext_local_read_case'), '按负责人分组｜负责人待定。')
        feedback = self.reply(letter, 'corrected', text='由小陈跟进。')
        self.write(feedback, '按负责人分组｜小陈跟进。')
        self.finish(status='failed')
        self.decision(current)
        self.assertEqual(self.visible()['answers']['layout'], 'deadline')

    def test_version_and_custom_rules_take_precedence(self):
        old = self.open('minutes', layout='owner')
        updated = self.template()
        updated['scope'].append('仅验收测试')
        self.publish('minutes', updated)
        with self.assertRaisesRegex(ValueError, '模板已变化'):
            self.decision(old)
        saved = self.create()
        custom = self.store.read()
        custom['subscriptions'][1]['rules'][0]['rules'] = ['只按团队当前约定处理。']
        custom['subscriptions'][1]['autoTools'] = []
        self.store.save(custom)
        before = self.store.read()
        with self.assertRaises(ConfigurationConflict):
            self.decision(saved, action='prepareWorkflow', workflow='minutes', answers={'layout':'deadline'})
        self.turn()
        with self.assertRaisesRegex(ValueError, '自定义规则'):
            self.propose(layout='deadline')
        self.assertEqual(self.store.read(), before)
        self.assertIsNone(self.finish())

    def test_preserve_renamed_entry_and_manual_approval(self):
        self.create()
        base = self.store.read()
        next(s for s in base['sources'] if s['kind']=='manual')['name'] = '我的记录'
        base['subscriptions'][1]['autoTools'] = []
        self.store.save(base)
        card = self.open('minutes', layout='deadline')
        self.assertIn('每次更新本人站内信需确认', str(card['external']))
        self.decision(card)
        current = self.store.read()
        self.assertEqual(current['sources'],base['sources'])
        self.assertEqual(current['subscriptions'][1]['autoTools'],[])
        self.assertEqual(self.store.mailbox.listing()['total'],0)

    def test_older_config_and_ambiguous_entries_are_not_taken_over(self):
        self.turn()
        preview = self.preview('minutes')
        self.assertEqual(preview['status'], 'awaiting_confirmation')
        legacy = self.finish()
        self.decision(legacy)
        base = self.store.read()
        self.turn()
        with self.assertRaisesRegex(ValueError, '已有手动入口'):
            self.propose(layout='owner')
        self.assertEqual(self.store.read(),base)
        self.assertIsNone(self.finish())
        for sid, name in [('some-other-id','会议待办'), ('notes','从前的入口'), ('old','会议纪要核对')]:
            with self.subTest(sid=sid, name=name):
                self.turn()
                doc = self.store.read()
                doc['sources'] = [s for s in doc['sources'] if s['kind']!='manual']
                doc['subscriptions'] = doc['subscriptions'][:1]
                doc['sources'].append(dict(kind='manual',id=sid,name=name,config={}))
                self.store.save(doc)
                before = self.store.read()
                with self.assertRaisesRegex(ValueError, '已有手动入口'):
                    self.propose(layout='deadline')
                self.assertEqual(self.store.read(),before)
                self.assertIsNone(self.finish())

    def test_reuse_is_a_template_contract_and_rejects_unsafe_fields(self):
        template = self.template()
        for prop in ('text','setting','identity','source','sources','subscriptions','unbounded',
                     'permissions','binding','match','_entry','entry','1'):
            invalid = deepcopy(template)
            if prop == 'text':
                invalid['fields'][0]['kind'] = 'text'
            elif prop == 'setting':
                invalid['fields'][0]['options'][0]['setting'] = True
            elif prop == 'identity':
                invalid['identity'] = ['layout']
            elif prop == 'source':
                invalid['plan']['sources'][0]['name'] = '{{layout}}'
            elif prop in ('sources','subscriptions'):
                invalid['plan'][prop][0]['id'] += '-{{layout}}'
            elif prop == 'permissions':
                invalid['plan']['subscriptions'][0]['autoTools'] = ['{{layout}}']
            elif prop == 'binding':
                invalid['plan']['subscriptions'][0]['caseBinding']['purpose'] = '{{layout}}'
            elif prop == 'match':
                invalid['plan']['subscriptions'][0]['match']['data.text'] = '{{layout}}'
            elif prop in ('_entry','entry','1'):
                invalid['plan']['sources'][0]['id'] = '{{id}}' + prop
            else:
                invalid.pop('reuse')
            self.publish('other', invalid)
            self.assertNotIn('other', workflows.library(self.store))
        template['name'] = '设备清点'
        template['plan']['sources'][0]['name'] = '库存清单'
        template['reuse'] = dict(previousEntries=[dict(id='stock-old', name='旧清单')])
        template['fields'][0]['options'] = [dict(label='按库位排列', value='rack')]
        self.publish('inventory', template)
        candidate = self.open('inventory', layout='rack')
        self.assertIn('按库位排列', str(candidate['subscriptions'][0]['rules']))
        self.assertEqual(next(s['name'] for s in candidate['sources'] if s['kind']=='manual'),'库存清单')
        self.assertEqual(candidate['state'],'ready')
        self.decision(candidate)
        self.turn()
        plan = self.call('inspect_setup', example='minutes')['example']
        plan['sources'][0]['name'] = '旧清单'
        with self.assertRaisesRegex(ToolRefused, '旧版标识'):
            self.preview(mode='create', plan=plan)
        self.assertIsNone(self.finish())
        path = self.directory / 'legacy.json'
        path.write_text(json.dumps(plan, ensure_ascii=False), 'utf-8')
        options = SimpleNamespace(port=self.server.server_port, action='check', plan=path)
        with patch.object(guide, 'DEFAULT_CONFIG', self.store.path):
            with self.assertRaisesRegex(ToolRefused, '旧版标识'):
                guide.execute(options)
            options.port = None
            self.assertEqual(guide.execute(options)['mode'], 'offline-preview')

    def test_independent_letters_and_only_current_confirmation_closes(self):
        card = self.create()
        first, ignored, _, other_reply = [s['event'] for s in card['samples']]
        self.route('no-source', ignored, hit=False)
        self.route('not-this-reply', other_reply, hit=False)
        self.route('a-1', first)
        initial = self.call('ext_local_read_case')
        self.assertFalse(initial['canComplete'])
        message = self.write(initial, '小许负责复盘，日期待补。', state='working')
        self.assertTrue(self.call('ext_local_read_case')['duplicate'])
        feedback = self.reply(message, 'add', text='复盘是周五。')
        complete = self.write(feedback, '小许周五复盘。')
        self.assertEqual(message['messageId'],complete['messageId'])
        with self.assertRaisesRegex(ValueError, '当前版本'):
            self.reply(message, 'old', choice='核对无误')
        not_done = self.reply(complete, 'only-text', text='核对无误')
        self.assertFalse(not_done['canComplete'])
        with self.assertRaises(PermissionError):
            self.write(not_done,state='done')
        last = self.write(not_done, '小许周五复盘。')
        approved = self.reply(last, 'latest', choice='核对无误')
        self.assertTrue(approved['canComplete'])
        final = self.write(approved, '核对完成', state='done')
        self.assertEqual(self.store.mailbox.detail(final['messageId'])['body'],'小许周五复盘。')
        self.assertEqual(self.store.mailbox.listing()['pending'],0)
        self.route('b-1', dict(first,data=dict(text='今天仅同步进度，没有新增任务。')))
        other = self.call('ext_local_read_case')
        self.assertIsNone(other['case'])
        second = self.write(other,'没有明确待办，请核对。')
        self.assertNotEqual(second['messageId'],final['messageId'])
        self.assertEqual(self.store.mailbox.listing()['total'],2)
