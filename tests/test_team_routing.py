"""分配冲突、历史权限与暂停。只用临时配置和合成事件，不连接任何助手或接入方。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from configuration import ConfigurationConflict, ConfigStore
from events import Event, assignment
from events.impl.dingtalk import MESSAGE_RECEIVED
from sessions.roles import DEFAULT, profiles, target_for

SECOND = 'r' + 'b' * 16
WHEN = '2031-01-01T00:00:00Z'


class TeamRouting(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.store = ConfigStore(Path(tmp) / 'config.json')
        self.addCleanup(self.store.setup.connections.close)
        self.journal = self.store.journal
        self.events = []
        for rid in (DEFAULT, SECOND):
            target = target_for(rid, 'codex')
            self.journal.secretary_targets.add(target)
            self.journal.destinations[target] = self.events.append
        doc = self.store.read()
        doc['secretary']['enabled'] = True
        doc['dingtalk']['accounts'].append(dict(id='test', name='测试', profile='test:sample'))
        doc['sources'].append(dict(id='chat', kind='dingtalk', name='本机样本',
            config=dict(accountId='test', conversations=[dict(id='room', name='样本群', type='group')])))
        doc['extensions']['local'].append('send_inbox_message')
        for sid in ('one', 'two'):
            doc['subscriptions'].append(dict(id=sid, name=sid, enabled=True, delivery='internal',
                match=dict(sourceId='chat', type=MESSAGE_RECEIVED), tools=['send_inbox_message'] if sid == 'one' else []))
        doc['team'] = dict(roles=profiles(doc) + [dict(id=SECOND, name='乙', automationProvider='codex',
                                                       paused=False, instructions='')], assignments={'two': SECOND})
        self.store.save(doc, team_change=True)

    def receive(self, ident):
        event = Event(ident, 'chat', MESSAGE_RECEIVED, WHEN, WHEN,
                      dict(conversation=dict(id='room', type='group'), messageId=ident,
                           sender=dict(id='member'), content=[]))
        ids, state = self.journal.route(self.store.read(), event, self.events.append)
        self.assertEqual(ids, ['one', 'two'])
        self.assertEqual(state, 'held')

    def waiting(self):
        return assignment.pending(self.journal, self.store.read())

    def select(self, row, rid):
        with self.journal.lock, self.store.lock:
            return assignment.decide(self.journal, self.store.read(), row['id'], row['version'], rid)

    def test_internal_choice_does_not_resume_paused_intake(self):
        doc = self.store.read()
        doc['team']['roles'][1]['paused'] = True
        doc['subscriptions'][-1]['delivery'] = 'ask'
        self.store.save(doc, team_change=True)
        self.receive('cross')
        row, = self.waiting()
        self.assertEqual(self.select(row, SECOND), 'held')
        doc = self.store.read()
        doc['team']['assignments']['one'] = SECOND
        self.store.save(doc, team_change=True)
        self.receive('same')
        for ident in ('cross', 'same'):
            self.assertEqual(self.journal.recover(self.events.append, ident, 'internal'), 'paused')
            self.assertEqual(self.journal.policy(ident), 'internal')
            with self.assertRaises(ValueError):
                self.journal.recover(self.events.append, ident)
        self.assertFalse(self.events)
        doc = self.store.read()
        doc['team']['roles'][1]['paused'] = False
        self.store.save(doc, team_change=True)
        self.journal.recover(self.events.append, resume_role=DEFAULT)
        self.assertFalse(self.events)
        self.journal.recover(self.events.append, resume_role=SECOND)
        self.assertEqual([e.id for e in self.events], ['cross', 'same'])
        self.assertEqual(self.journal.policy('cross'), 'internal')
        self.assertEqual(self.journal.policy('same'), 'internal')

    def test_scope_or_account_reverted_does_not_reactivate_old_candidates(self):
        self.receive('before-account-change')
        account, = self.waiting()
        for value in ('test:other', 'test:sample'):
            doc = self.store.read()
            doc['dingtalk']['accounts'][0]['profile'] = value
            self.store.save(doc)
        self.receive('before-channel-change')
        for value in (True, False):
            doc = self.store.read()
            room = doc['sources'][-1]['config']['conversations'][0]
            if value:
                room['onlyAtMe'] = True
            else:
                room.pop('onlyAtMe')
            self.store.save(doc)
        self.receive('new')
        first, channel, fresh = self.waiting()
        self.assertEqual(account['version'], first['version'])
        for stale in (first, channel):
            self.assertTrue(all(item['expired'] for item in stale['candidates']))
            with self.assertRaises(ConfigurationConflict):
                self.select(stale, SECOND)
        self.assertTrue(all(not item['expired'] for item in fresh['candidates']))
        self.assertEqual(self.select(fresh, SECOND), 'pending')

    def test_only_related_permission_changes_expire_and_each_version_is_read_once(self):
        for number in range(8):
            self.receive('e' + str(number))
        for number in range(5):
            doc = self.store.read()
            doc['team']['roles'][1]['name'] = '改名' + str(number)
            self.store.save(doc, team_change=True)
        with patch.object(assignment, '_scopes', wraps=assignment._scopes) as scopes:
            rows = self.waiting()
            self.assertEqual(scopes.call_count, 6)
            self.assertEqual(self.waiting(), rows)
            self.assertEqual(scopes.call_count, 6)
            for value in ([], ['send_inbox_message']):
                doc = self.store.read()
                doc['extensions']['local'] = value
                self.store.save(doc)
            rows = self.waiting()
            for row in rows:
                self.assertEqual([(i['roleId'], i['expired']) for i in row['candidates']],
                                 [(DEFAULT, True), (SECOND, False)])
            self.assertEqual(scopes.call_count, 8)
            self.assertEqual(self.select(rows[0], SECOND), 'pending')
            self.assertEqual(self.waiting(), rows[1:])
            self.assertEqual(scopes.call_count, 8)
