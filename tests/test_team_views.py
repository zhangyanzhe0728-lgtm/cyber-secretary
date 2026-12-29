"""本机合成数据核对分配结果、历史记录和待办展示。"""
from dataclasses import asdict
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import ConfigurationConflict
from events import Event
from guide import prepare
from inbox.tools import send
from sessions.dispatch import ToolContext
from sessions.roles import DEFAULT
from web import attention, delivery
if __package__:
    from . import test_gitlab_reader, test_stream, test_team
    from .test_architecture import equipment_plan
    from .test_team_inbox import WHEN, request
else:
    import test_gitlab_reader, test_stream, test_team
    from test_architecture import equipment_plan
    from test_team_inbox import WHEN, request


class TeamViews(unittest.TestCase):
    def setUp(self):
        self.team = test_team.Team()
        self.addCleanup(self.team.doCleanups)
        self.team.setUp()

    def resolve(self, role):
        t = self.team
        self.assertEqual(t.route()[1], 'held')
        conflict, = t.api()['conflicts']
        choice = dict(roleId=role, provider='codex') if role else dict(roleId='')
        return t.api(action='resolve', id='receipt', version=conflict['version'], **choice)['result']

    def check(self, sub):
        t = self.team
        return t.api('deliveryCheck', id='receipt', subscriptionId=sub, revision=t.cfg.published_revision)

    def test_only_chosen_subscription_can_report_delivery(self):
        t = self.team
        self.assertEqual(self.resolve(t.rid), 'queued')
        receipt = dict(id='letter', seq=None, subscription='match-b')
        with patch.object(t.cfg.mailbox, 'deliveries', return_value=[receipt]) as read:
            skipped = self.check('match-a')
            self.assertTrue(skipped['event']['subscription']['hit'])
            self.assertEqual(skipped['result'], 'notSelected')
            self.assertTrue({'job', 'letters', 'receipts'}.isdisjoint(skipped))
            read.assert_not_called()
            selected = self.check('match-b')
            self.assertEqual(selected['result'], 'inbox')
            self.assertEqual(selected['job']['link']['roleId'], t.rid)
            self.assertEqual(selected['letters'], [receipt])

    def test_unselected_subscription_does_not_inherit_pause(self):
        t = self.team
        t.save(paused=True)
        self.assertEqual(self.resolve(t.rid), 'paused')
        self.assertEqual(self.check('match-a')['result'], 'notSelected')
        self.assertEqual(self.check('match-b')['event']['state'], 'paused')

    def test_missing_reception_snapshot_cannot_credit_a_subscription(self):
        t = self.team
        self.assertEqual(self.resolve(t.rid), 'queued')
        with t.journal.db() as db:
            db.execute("UPDATE inbox SET revision=999999 WHERE id='receipt'")
        with patch.object(t.cfg.mailbox, 'deliveries') as read:
            with self.assertRaisesRegex(ValueError, '收件时的配置版本已不存在'):
                self.check('match-b')
            read.assert_not_called()

    def test_pinned_receipt_uses_only_original_secretarys_rules_at_reception(self):
        t = self.team
        plan = equipment_plan()
        doc = prepare(t.cfg.read(), plan)
        rule = next(s for s in doc['subscriptions'] if s['id'] == 'return-feedback')
        doc['subscriptions'].append(dict(rule, id='second-only'))
        t.cfg.save(doc)
        t.assign('second-only')
        doc = t.cfg.read()
        first = Event(**plan['samples'][0]['event'], id='first', occurredAt=WHEN, receivedAt=WHEN)
        self.assertEqual(t.journal.route(doc, first, t.hub.primary.enqueue)[1], 'queued')
        with t.journal.db() as db:
            db.execute('INSERT INTO lookups(id,revision,value) VALUES (?,?,?)', (first.id, doc['revision'], '{}'))
        context = ToolContext(t.cfg, asdict(first), subscriptions=tuple(t.journal.matched(first.id)), role_id=DEFAULT)
        ident = send(context, request('old'))['messageId']
        reply = t.api('inbox', action='respond', response=dict(id=ident, requestKey='ok', choice='已归还'))
        self.assertEqual(reply['delivery'], 'queued')
        # 原信回执沿用原会话。收件后再改派，两条规则的历史结果均不得互换。
        t.assign('second-only', DEFAULT)
        t.assign('return-feedback', t.rid)
        args = dict(id=reply['eventId'], revision=t.cfg.published_revision)
        with patch.object(t.cfg.mailbox, 'deliveries', return_value=[]) as read:
            skipped = t.api('deliveryCheck', subscriptionId='second-only', **args)
            self.assertEqual(skipped['result'], 'notSelected')
            self.assertTrue(skipped['event']['subscription']['hit'])
            self.assertTrue({'job', 'letters', 'receipts'}.isdisjoint(skipped))
            read.assert_not_called()
            selected = t.api('deliveryCheck', subscriptionId='return-feedback', **args)
            self.assertEqual(selected['event']['matches'], ['return-feedback'])
            self.assertEqual(selected['job']['link']['roleId'], DEFAULT)
            read.assert_called_once_with(reply['eventId'], ['return-feedback'])

    def test_dismissed_event_no_longer_offers_assignment(self):
        t = self.team
        self.assertEqual(self.resolve(''), 'dismissed')
        for hub in (t.hub, t.child):
            row, = t.api('activity', hub=hub)['events']
            detail = t.api('trace', hub=hub, id='receipt')['event']
            for item in (row, detail):
                self.assertEqual(item['state'], 'dismissed')
                self.assertFalse(item.get('roleConflict'))
        self.assertFalse(t.api('inbox', action='list')['items'])
        self.assertEqual(self.check('match-a')['result'], 'dismissed')

    def test_historical_delivery_links_back_to_original_secretary(self):
        t = self.team
        t.assign('match-b', DEFAULT)
        self.assertEqual(t.route()[1], 'queued')
        with t.journal.db() as db:
            db.execute('DELETE FROM event_roles WHERE id=?', ('receipt',))
        info = t.api('deliveryCheck', hub=t.child, id='receipt')
        self.assertEqual(info['event']['roleId'], DEFAULT)
        self.assertEqual(info['job']['link']['roleId'], DEFAULT)
        self.assertEqual(t.api('trace', id='receipt')['event']['roleId'], DEFAULT)

    def test_related_event_links_to_its_original_secretary(self):
        t = self.team
        doc, sample = t.cfg.read(), test_stream.document()
        doc['dingtalk'] = sample['dingtalk']
        doc['sources'].extend([dict(sample['sources'][0], id='ding'), test_gitlab_reader.source()])
        change = test_gitlab_reader.update('merge_requests')
        chat = test_gitlab_reader.chat(change['data']['url'])
        for row in (chat, change):
            doc['subscriptions'].append(dict(id=row['id'], enabled=True, delivery='internal',
                                             match=dict(type=row['type'], sourceId=row['sourceId'])))
        t.cfg.save(doc)
        t.assign(change['id'], t.rid)
        for row in (chat, change):
            event = Event(**row, occurredAt=WHEN, receivedAt=WHEN)
            self.assertEqual(t.journal.route(t.cfg.read(), event, t.hub.primary.enqueue)[1], 'queued')
        link = t.api('trace', hub=t.child, id=change['id'])['event']
        self.assertEqual((link['origin'], link['originRoleId']), (chat['id'], DEFAULT))
        with self.assertRaises(ConfigurationConflict):
            t.api('trace', hub=t.child, id=link['origin'])
        self.assertEqual(t.api('trace', id=link['origin'])['event']['roleId'], DEFAULT)

    def test_delegation_blocked_queue_requires_attention_in_the_original_task(self):
        task = dict(provider='codex', taskId='child', cycle=1, requests=[], status='pending',
                    jobId='round-2', turnId=None, queueVersion=2, updated=None)
        agents = SimpleNamespace(attention=lambda: [task])
        self.assertFalse(list(attention._tasks(agents)))
        task['blockedReason'] = 'delegation'
        item, = attention._tasks(agents)
        self.assertEqual((item['section'], item['reason']), ('mine', 'delegation'))
        self.assertEqual(item['target'], dict(kind='task', provider='codex', task='child', cycle=1,
                         job='round-2', status='pending', attempt=attention._attempt(None, 2)))

    def test_manual_request_requires_review_of_changed_assignments_and_retries_keep_owner(self):
        t = self.team
        request = dict(sourceId='incoming', text='核对接收方', requestKey='request-key')
        old = t.cfg.published_revision
        t.assign()
        for rev in ({}, {'revision': old}, {'revision': True}):
            with self.assertRaises(ConfigurationConflict):
                t.api('manualRequest', **request, **rev)
        self.assertFalse(t.api('activity')['events'])
        request['revision'] = t.cfg.published_revision
        result = t.api('manualRequest', **request)
        self.assertEqual((result['state'], result['roleId']), ('queued', t.rid))
        t.assign('match-a', DEFAULT)
        self.assertEqual(t.api('manualRequest', **request), result)
        self.assertEqual(t.jobs(t.child), [result['id']])
        self.assertFalse(t.jobs(t.hub))
        self.assertFalse(t.api()['conflicts'])

    def test_restore_preview_disables_deleted_and_reassigned_rules_and_preserves_settings(self):
        t = self.team
        t.assign('match-a', t.rid)
        before = t.cfg.read()
        t.assign('match-b', DEFAULT)
        t.save(name='已改名', paused=True)
        current = t.cfg.read()
        current['subscriptions'] = [s for s in current['subscriptions'] if s['id'] != 'match-a']
        current['secretary'].update(enabled=False, developerInstructions='保留当前偏好')
        current = t.cfg.save(current)
        with self.assertRaises(ConfigurationConflict):
            t.api('version', revision=before['revision'], baseRevision=before['revision'])
        plan = t.api('version', revision=before['revision'], baseRevision=current['revision'])
        preview = plan['document']
        self.assertEqual(preview['team'], current['team'])
        self.assertEqual(preview['secretary'], current['secretary'])
        self.assertEqual({s['id'] for s in plan['paused']}, {'match-a', 'match-b'})
        self.assertTrue(all(not s['enabled'] for s in preview['subscriptions'] if s['id'].startswith('match-')))
        self.assertTrue(next(s for s in preview['subscriptions'] if s['match']['type']=='owner.message')['enabled'])
        actual = t.cfg.save(dict(preview, revision=current['revision'], team=current['team']))
        self.assertEqual(actual, preview)
        self.assertEqual(t.route()[1], 'unmatched')

    def test_restore_preview_protects_changed_input_and_removes_only_obsolete_assignments(self):
        t = self.team
        before = t.cfg.read()
        current = t.cfg.read()
        rule = next(s for s in current['subscriptions'] if s['id'] == 'match-a')
        rule['match']['data.text'] = '只接收这句话'
        current['subscriptions'].append(dict(rule, id='later'))
        t.cfg.save(current)
        t.assign('later', t.rid)
        current = t.cfg.read()
        plan = t.api('version', revision=before['revision'], baseRevision=current['revision'])
        self.assertEqual([s['id'] for s in plan['paused']], ['match-a'])
        preview = plan['document']
        self.assertEqual(preview['team']['assignments'], {'match-b': t.rid})
        actual = t.cfg.save(dict(preview, revision=current['revision'], team=current['team']))
        self.assertEqual(actual, preview)
        self.assertEqual(t.route(), (['match-b'], 'queued'))

    def test_revoked_child_approval_and_question_are_distinct(self):
        method = 'item/commandExecution/requestApproval'
        requests = [dict(id='approval', method=method, revoked=True),
                    dict(id='question', method='item/tool/requestUserInput')]
        task = dict(provider='codex', taskId='child', cycle=1, requests=requests, status='running', updated=None)
        child = SimpleNamespace(task_cycle=1, identity_task_id='child', lock=RLock(), requests={
            'approval': dict(method=method, params={'turnId': 'active'})})
        agents = SimpleNamespace(config=self.team.cfg, secretary=self.team.hub.primary, lock=RLock(),
                                 sessions={'child': child}, attention=lambda: [task])
        approval, question = attention._tasks(agents)
        self.assertEqual((approval['section'], approval['reason']), ('following', 'revoked'))
        self.assertEqual((question['section'], question['reason']), ('mine', 'answer'))
        event = dict(id='report', type='agent.report', source='reports')
        data = (task, dict(status='running', created_at=None, turn_id='active'),
                dict(type=event['type'], sourceId=event['source']))
        with patch.object(delivery, '_task_job', return_value=data):
            job = delivery._task_report(agents, 'child', event)
        self.assertEqual(job['request'], 'revoked')
        self.assertEqual(job['link'], approval['target'])
