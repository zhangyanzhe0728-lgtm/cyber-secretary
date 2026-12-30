"""仅使用临时工作台。核对不能重新投递、确认原信、转移归属或向其他秘书返回正文。"""
import json
import unittest
from unittest.mock import patch

from configuration import ConfigurationConflict
from guide import prepare
from sessions.dispatch import invoke
from web.receipts import OriginalSecretary
from web.workspace import workspace

if __package__:
    from . import test_team
    from .test_architecture import equipment_plan
    from .test_starter import WorkspaceCase
else:
    import test_team
    from test_architecture import equipment_plan
    from test_starter import WorkspaceCase


class Receipts(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.store.save(prepare(self.store.read(), equipment_plan()))
        self.ref = dict(sourceId='equipment', requestKey='sample-request')

    def call(self, op='manualReceipt', **changes):
        return workspace(dict(self.ref, op=op, **changes), self.store, self.session, self.agents, None)

    def test_only_original_delivery_counts_and_the_record_is_read_only(self):
        self.assertEqual(self.call(), dict(state='unknown'))
        first = self.call('manualRequest', text='借用投影仪')
        self.assertEqual(self.call(), dict(id=first['id'], state='queued', jobStatus='pending', letters=[]))
        self.running(first['id'])
        invoke(self.store, self.agents, self.session, None, 'secretary',
               'get_event_definition', {'type': 'manual.request'})
        sent = invoke(self.store, self.agents, self.session, None, 'secretary', 'send_inbox_message',
                      dict(kind='action', purpose='return', requestKey=first['id'], caseKey=first['id'],
                           title='只在原信展示', body='请核对投影仪状态', choices=['已归还', '仍在用']))
        with patch.object(self.store.journal, 'route', side_effect=AssertionError('核对不应重走投递')):
            for _ in range(2):
                self.assertEqual(self.call(), dict(id=first['id'], state='queued', jobStatus='running',
                                                   letters=[dict(id=sent['messageId'], seq=0)]))
            self.assertEqual(self.call(sourceId='another'), dict(state='unknown'))
            self.assertEqual(self.call(requestKey='sample-request-2'), dict(state='unknown'))
            with self.store.mailbox.db() as db:
                self.assertEqual(db.execute('SELECT unread FROM letters').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT count(*) FROM responses').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.call('manualRequest', text='更改原内容')

    def test_read_only_submission_accepts_no_payload_or_identity_override(self):
        for values in (dict(sourceId=None), dict(sourceId=''), dict(requestKey=' '), dict(text='另发'),
                       dict(revision=3), dict(roleId='default'), dict(target='secretary'), dict(id='fake')):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.call(**values)
        self.assertFalse(self.session.snapshot()['counts'])

    def test_source_accepted_by_configuration_can_be_checked(self):
        doc = self.store.read()
        source = 's' * 257
        doc['sources'].append(dict(id=source, kind='manual', name='长标识', config={}))
        doc['subscriptions'].append(dict(id='check-long', name='长标识', enabled=True, tools=[], delivery='internal',
                                         match=dict(sourceId=source, type='manual.request'),
                                         rules=[dict(title='核对', rules=['仅供测试。'])]))
        self.store.save(doc)
        result = self.call('manualRequest', sourceId=source, text='只核对一次')
        self.assertEqual(self.call(sourceId=source)['id'], result['id'])

    def test_rechecking_a_paused_source_does_not_apply_new_rules(self):
        doc = self.store.read()
        doc['subscriptions'][-2]['enabled'] = False
        self.store.save(doc)
        self.assertEqual(self.call('manualRequest', text='临时材料')['state'], 'unmatched')
        doc = self.store.read()
        doc['subscriptions'][-2]['enabled'] = True
        self.store.save(doc)
        self.assertEqual(self.call(), {'state': 'unmatched'})
        self.assertFalse(self.session.snapshot()['counts'])

    def test_guidance_uses_only_native_receipt_and_cannot_be_queued(self):
        ref = dict(op='ownerReceipt', requestKey='native-guidance')
        def check():
            return workspace(ref, self.store, self.session, self.agents, None)
        ident = check()['id']
        with self.session.db() as db:
            db.execute('INSERT INTO turn_guidance VALUES (?,?,?,?,?,?,?)',
                       (ident, 'job', 'thread', 'turn', '原指令正文', 'accepted', '2030-01-01'))
        result = check()
        self.assertEqual((result['state'], result['jobStatus'], result['guidanceState']), ('unknown', None, 'accepted'))
        self.assertNotIn('原指令正文', json.dumps(result, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, '本轮引导'):
            self.owner(requestKey=ref['requestKey'], revision=self.store.published_revision)
        self.assertFalse(self.session.snapshot()['counts'])


class RoleReceipts(unittest.TestCase):
    def setUp(self):
        self.team = test_team.Team()
        self.addCleanup(self.team.doCleanups)
        self.team.setUp()

    def test_routing_and_current_assignment_do_not_transfer_receipts(self):
        t = self.team
        t.assign()
        ref = dict(sourceId='incoming', requestKey='from-private-tab')
        first = t.api('manualRequest', text='仅原秘书可见', revision=t.cfg.published_revision, **ref)
        t.assign('match-a', 'default')
        with self.assertRaises(OriginalSecretary) as denied:
            t.api('manualReceipt', **ref)
        self.assertEqual(denied.exception.role_id, t.rid)
        self.assertNotIn(first['id'], str(denied.exception))
        status = t.api('manualReceipt', hub=t.child, **ref)
        self.assertEqual(status, dict(id=first['id'], state='queued', jobStatus='pending', letters=[]))
        self.assertEqual(t.jobs(t.child), [first['id']])
        self.assertEqual(t.jobs(t.hub), [])

    def test_held_request_remains_unassigned(self):
        t = self.team
        ref = dict(sourceId='incoming', requestKey='unassigned-request')
        first = t.api('manualRequest', text='请核对原始材料', revision=t.cfg.published_revision, **ref)
        self.assertEqual(t.api('manualReceipt', **ref), dict(id=first['id'], state='held', roleConflict=True))
        original, = t.api()['conflicts']
        t.api(action='resolve', id=first['id'], version=original['version'], roleId='')
        self.assertEqual(t.api('manualReceipt', **ref), dict(state='dismissed'))
        self.assertEqual(t.jobs(t.child), [])
        self.assertEqual(t.jobs(t.hub), [])

    def test_owner_receipts_are_scoped_to_the_role_even_after_turn_finishes(self):
        t = self.team
        with patch('sessions.codex.codex_command'), patch.object(t.child.primary.first_use, 'require_ready'):
            response = t.api('ownerMessage', hub=t.child, selection=t.child.selection, text='秘书乙的消息',
                             threadId=None, enable=False, connection='chatgpt', requestKey='owner-private-42',
                             revision=t.cfg.published_revision)
        with t.child.primary.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (response['id'],))
        with self.assertRaises((ConfigurationConflict, PermissionError)):
            t.api('ownerReceipt', requestKey='owner-private-42')
        result = t.api('ownerReceipt', hub=t.child, requestKey='owner-private-42')
        self.assertEqual(result['jobStatus'], 'completed')
        self.assertNotIn('秘书乙的消息', json.dumps(result, ensure_ascii=False))
