"""隔离的收件、原助手和交付核对。仅使用公开配置与合成数据。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import guide
from configuration import ConfigStore, ConfigurationConflict
from events.registry import make_event
from inbox import threads
from sessions.codex import CodexCLI
from sessions.conversations import Conversations
from sessions.codebuddy import CodeBuddy
from sessions.model_api import ToolModel
from web import delivery
from web.workspace import workspace


class Delivery(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = ConfigStore(Path(tmp.name)/'config.json')
        with patch('sessions.codex.codex_command', return_value=['fixture']):
            self.hub = Conversations(self.cfg, [
                CodexCLI(), CodeBuddy(), ToolModel(None, 'api_' + 'a'*24, SimpleNamespace(name='示例', model='fixture'))])
        self.addCleanup(self.hub.close)
        self.plan = json.loads((guide.ROOT/'examples/delivery.json').read_text('utf-8'))
        self.sub = self.plan['subscriptions'][0]['id']
        self.box = self.cfg.mailbox
        self.journal = self.cfg.journal
        doc = guide.prepare(self.cfg.read(), self.plan)
        self.assertEqual(guide.inspect_plan(doc, self.plan)['samples'][1]['hits'], [])
        self.cfg.save(doc)

    def check(self, **options):
        return workspace(dict(op='deliveryCheck', **options), self.cfg, self.hub.primary, None, None)

    def scoped(self, **options):
        return self.check(subscriptionId=self.sub, revision=self.cfg.published_revision, **options)

    def route(self, key='one', sample=0, when=None, deliver=None):
        now = when or datetime.now(timezone.utc)
        spec = self.plan['samples'][sample]['event']
        event = make_event(self.plan['sources'][0], spec['type'], key, now.isoformat(), now, spec['data'])
        self.journal.route(self.cfg.read(), event, deliver or self.hub.primary.enqueue)
        return event.id

    def status(self, ident, state):
        with self.hub.for_job(ident).db() as db:
            db.execute("UPDATE jobs SET status=?,turn_id='turn' WHERE id=?", (state, ident))

    def send(self, ident, key, subscription=None, **args):
        values = dict(kind='notice', purpose='test', caseKey=key, requestKey=key, title='测试', body='合成内容')
        return self.box.send(subscription or self.sub, ident, '测试', dict(values, **args))['messageId']

    def test_empty_miss_and_historical_condition_do_not_reinterpret_or_retain_text(self):
        self.assertEqual(self.scoped()['result'], 'empty')
        before = self.cfg.published_revision
        ident = self.route(sample=1)
        field = 'data.text'
        now = self.cfg.read()
        selected = next(s for s in now['subscriptions'] if s['id']==self.sub)
        old = selected['match'][field]
        selected['match'][field] = self.plan['samples'][1]['event']['data']['text']
        self.cfg.save(now)
        with self.assertRaises(ConfigurationConflict):
            self.check(subscriptionId=self.sub, revision=before)
        with patch.object(self.cfg, 'read', side_effect=AssertionError('不能触发配置恢复')):
            result = self.scoped()
            self.assertEqual(result['result'], 'miss')
            self.assertEqual(result['event']['revision'], before)
            self.assertNotIn(selected['match'][field], json.dumps(result, ensure_ascii=False))
            checks = result['event']['subscription']['groups'][0]['checks']
            self.assertEqual([i['expected'] for i in checks if not i['hit']], [old])
            self.assertNotIn('job', result)
        self.assertEqual(self.scoped(id=self.route('two', 1))['result'], 'queued')
        self.assertEqual(self.scoped(id=ident)['result'], 'miss')

    def test_current_disabled_and_historical_absence_are_different(self):
        doc = self.cfg.read()
        clone = deepcopy(doc['subscriptions'][-1])
        doc['subscriptions'][-1]['enabled'] = False
        self.cfg.save(doc)
        ident = self.route()
        self.assertEqual(self.scoped()['result'], 'disabled')
        doc = self.cfg.read()
        self.sub = clone['id'] = 'another'
        doc['subscriptions'].append(clone)
        self.cfg.save(doc)
        self.assertEqual(self.scoped(id=ident)['result'], 'absent')

    def test_repeated_field_any_and_all_conditions_are_historical(self):
        doc = self.cfg.read()
        sub = next(s for s in doc['subscriptions'] if s['id'] == self.sub)
        field = 'data.text'
        expected = sub['match'].pop(field)
        sub['match']['$groups'] = [
            dict(mode='any', rows=[dict(path=field, value=v) for v in ('A', expected)]),
            dict(mode='all', rows=[dict(path=field, value='B')])]
        self.cfg.save(doc)
        self.route()
        record = self.scoped()
        self.assertEqual(record['result'], 'miss')
        _, group, other = record['event']['subscription']['groups']
        self.assertEqual([(c['hit'], c['expected']) for c in group['checks']], [(False, 'A'), (True, expected)])
        self.assertEqual(other['checks'][0]['expected'], 'B')
        self.assertTrue(group['hit'])
        self.assertFalse(other['hit'])

    def test_original_target_even_after_switch_and_revocation(self):
        for provider, session in self.hub.sessions.items():
            with self.subTest(provider=provider):
                self.cfg.save(dict(self.cfg.read(), automationProvider=provider))
                ident = self.route(provider)
                self.status(ident, 'running')
                req = dict(method='workspace/toolApproval', params=dict(turnId='old', text='private payload'))
                session.requests['private key'] = req
                self.assertEqual(self.check(id=ident)['result'], 'running')
                req['params']['turnId'] = 'turn'
                asked = self.scoped(id=ident)
                self.assertEqual(asked['result'], 'authorize')
                self.assertEqual(asked['job']['link']['provider'], provider)
                self.assertNotIn('private', json.dumps(asked))
                req['method'] = 'item/tool/requestUserInput'
                self.assertEqual(self.check(id=ident)['result'], 'answer')
                req.update(method='workspace/toolApproval', params={'_meta':{'tool_name':'send_inbox_message'}})
                self.assertEqual(self.check(id=ident)['result'], 'revoked')
                session.requests.clear()
                self.status(ident, 'completed')
                self.assertEqual(self.scoped(id=ident)['result'], 'finished')
                self.cfg.save(dict(self.cfg.read(), automationProvider=self.hub.primary.provider))
                letter = self.send(ident, provider)
                result = self.scoped(id=ident)
                self.assertEqual(result['job']['provider'], provider)
                self.assertEqual(result['result'], 'inbox')
                self.assertEqual(result['letters'][0]['id'], letter)
                self.assertEqual(self.route(provider), ident)
                self.assertEqual(self.scoped(id=ident), result)
                self.assertTrue(self.box.detail(letter)['unread'])

    def test_receipt_priority_and_read_only_when_unknown(self):
        ident = self.route()
        self.status(ident, 'completed')
        self.journal.receipt(ident, 1, dict(status='sent', messageId='private'))
        self.assertEqual(self.scoped()['result'], 'sent')
        self.journal.receipt(ident, 2, dict(status='failed'))
        self.assertEqual(self.scoped()['result'], 'deliveryFailed')
        self.journal.receipt(ident, 3, dict(status='unknown', error='private'))
        original = self.send(ident, 'letter')
        result = self.scoped()
        self.assertEqual(result['result'], 'unknown')
        self.assertNotIn('private', json.dumps(result))
        self.assertEqual(result['letters'][0]['id'], original)
        with self.journal.db() as db:
            _, version = self.journal.delivery_view(db, ident)
        self.journal.acknowledge_delivery(ident, version)
        self.assertEqual(self.check(id=ident)['result'], 'unknown')
        with self.assertRaises(ValueError):
            self.journal.check_delivery(ident)

    def test_one_route_does_not_credit_a_different_subscription_or_related_event(self):
        doc = self.cfg.read()
        doc['subscriptions'].append(dict(doc['subscriptions'][-1], id='second'))
        self.cfg.save(doc)
        a, b = self.route('a'), self.route('b')
        self.status(a, 'completed')
        self.status(b, 'completed')
        letter = self.send(a, 'case', 'second', relatedEventIds=[b])
        self.assertEqual(self.check(id=a)['letters'][0]['id'], letter)
        self.assertEqual(self.scoped(id=a)['letters'], [])
        self.assertEqual(self.scoped(id=a)['result'], 'finished')
        self.assertEqual(self.check(id=b)['letters'], [])
        self.assertEqual(self.box.links(b)[0]['id'], letter)
        self.assertEqual(self.send(b, 'case', 'second', relatedEventIds=[b]), letter)
        self.assertEqual(self.check(id=b)['result'], 'finished')
        self.journal.receipt(b, 1, dict(status='sent'))
        self.assertEqual(self.scoped(id=b)['result'], 'shared')
        self.assertEqual(self.check(id=b)['result'], 'sent')

    def test_receipt_for_new_thread_version_and_append_but_not_duplicate(self):
        a, b, c = (self.route(k) for k in ('a', 'b', 'c'))
        args = dict(purpose='notes', case_key='case', title='标题', body='已处理', state='attention')
        first = threads.write(self.box, self.sub, a, '测试', request_key='first', expected='', **args)
        threads.write(self.box, self.sub, b, '测试', request_key='next', expected=first['version'], **args)
        self.assertEqual(self.scoped(id=b)['letters'][0]['seq'], 2)
        self.assertEqual(self.scoped(id=a)['letters'][0]['seq'], 1)
        letter = self.send(a, 'notice')
        update = dict(kind='notice', requestKey='update', purpose='test', caseKey='notice', title='新', body='更新')
        for _ in range(2):
            self.box.send(self.sub, c, '测试', update, update_notice=True)
        self.assertEqual([m['id'] for m in self.scoped(id=c)['letters']], [letter])
        self.assertEqual(self.box.detail(letter)['latestEventId'], c)
        d = self.route('d')
        current = self.box.detail(first['messageId'])
        threads.write(self.box, self.sub, d, '测试', request_key='another', expected=current['version'],
                      writer='reply', **args)
        self.assertEqual([m['subscription'] for m in self.check(id=d)['letters']], ['reply'])

    def test_inbox_response_is_not_success_until_follow_up_is_committed(self):
        doc = guide.prepare(self.cfg.read(), json.loads((guide.ROOT/'examples/minutes.json').read_text('utf-8')))
        self.cfg.save(doc)
        letter = self.send('original', 'example', 'notes-check', kind='action', purpose='minutes')
        reply = workspace(dict(op='inbox', action='respond', response=dict(id=letter, text='补充',
                          requestKey='reply-key')), self.cfg, self.hub.primary, None, None)
        ident = reply['eventId']
        self.assertEqual(self.check(id=ident)['letters'], [])
        with self.hub.primary.db() as db:
            event = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (ident,)).fetchone()[0])
        self.box.follow_up('notes-feedback', event, dict(requestKey='post', body='已更新'))
        self.assertEqual(self.check(id=ident)['letters'][0]['id'], letter)
        self.assertEqual(self.check(id=ident)['letters'][0]['subscription'], 'notes-feedback')
        self.assertEqual(self.box.detail(letter)['latestEventId'], ident)

    def test_last_failed_tool_and_expired_unknown_are_not_delivery_proof(self):
        ident = self.route()
        self.status(ident, 'completed')
        with self.journal.db() as db:
            db.execute("INSERT INTO attempts(id,name,state,detail) VALUES(?, 'tool', 'failed', 'private')",(ident,))
        self.assertEqual(self.scoped()['result'], 'toolFailed')
        self.assertNotIn('private', json.dumps(self.scoped()))
        self.journal.receipt(ident, 1, dict(status='unknown'))
        with self.journal.db() as db:
            db.execute("UPDATE inbox SET created=unixepoch()-91*86400 WHERE id=?", (ident,))
        type(self.journal)(self.journal.path)
        self.assertEqual(self.check(id=ident)['result'], 'unknown')
        self.assertEqual(self.scoped()['result'], 'empty')

    def test_durable_route_and_job_states(self):
        with self.assertRaises(OSError):
            self.route(deliver=lambda _: (_ for _ in ()).throw(OSError('private')))
        item = self.scoped()
        self.assertEqual(item['result'], 'routeFailed')
        ident = item['event']['id']
        self.journal.recover(self.hub.primary.enqueue, ident)
        self.assertEqual(self.scoped()['result'], 'queued')
        for state in ('running', 'failed', 'stopped', 'uncertain', 'skipped'):
            self.status(ident, state)
            self.assertEqual(self.scoped()['result'], state)
        with self.hub.primary.db() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('historyStart','99')")
        result = self.scoped()
        self.assertNotIn('link', result['job'])
        self.assertNotIn('preview', result['job'])
        with self.journal.db() as db:
            db.execute("UPDATE inbox SET target='chat/missing' WHERE id=?", (ident,))
        self.assertEqual(self.scoped()['result'], 'unverified')
        self.assertEqual(self.check(id='deleted')['result'], 'missing')

    def test_each_actual_writer_keeps_its_receipt_when_the_same_letter_is_updated_twice(self):
        plan = json.loads((guide.ROOT/'examples/minutes.json').read_text('utf-8'))
        plan['subscriptions'].append(dict(plan['subscriptions'][-1], id='another-feedback'))
        self.cfg.save(guide.prepare(self.cfg.read(), plan))
        letter = self.send('original', 'example', 'notes-check', kind='action', purpose='minutes')
        reply = workspace(dict(op='inbox',action='respond',response=dict(id=letter,text='补充',
                          requestKey='reply-key')), self.cfg, self.hub.primary, None, None)
        ident = reply['eventId']
        with self.hub.primary.db() as db:
            event = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (ident,)).fetchone()[0])
        for writer, state in [('notes-feedback','attention'), ('another-feedback','done')]:
            for _ in range(2):
                self.box.follow_up(writer, event, dict(requestKey=writer, body='更新', state=state))
        self.assertEqual(len(self.box.detail(letter)['posts']), 2)
        for self.sub in ['notes-feedback', 'another-feedback']:
            item = self.scoped(id=ident)
            self.assertEqual(item['result'], 'inbox')
            self.assertEqual([l['subscription'] for l in item['letters']], [self.sub])
        merged = self.check(id=ident)['letters']
        self.assertEqual(merged, item['letters'])
        self.assertEqual(merged[0]['subscription'], 'another-feedback')
        with self.box.db() as db:
            db.execute("UPDATE update_receipts SET created=? WHERE event=?", (merged[0]['created'],ident))
        self.assertEqual(self.check(id=ident)['letters'], merged)

    def test_interrupted_parts_use_the_actual_sender_plan_and_never_resend(self):
        from integrations.dingtalk_messages import DingTalkMessages
        from unittest.mock import Mock
        ident = self.route()
        self.status(ident, 'completed')
        sender = DingTalkMessages(self.cfg, self.cfg.path.parent)
        origin = dict(eventId=ident,subscription=self.sub,sourceId='source',conversationId='chat',accountId='account')
        verified = (origin,'message',['A','B'])
        agents = Mock()
        agents.verified_origin.side_effect = [verified,verified,PermissionError('撤权')]
        with patch.object(sender,'_send', return_value=dict(status='sent')) as send:
            with self.assertRaises(PermissionError):
                sender.reply_origin(dict(reportId=ident),agents)
            for _ in range(2):
                partial = self.scoped()
                self.assertEqual(partial['result'], 'partial')
                self.assertEqual([(r['part'],r['total']) for r in partial['receipts']], [(1,2)])
            send.assert_called_once()
        self.journal.receipt(ident,2,dict(status='sent'),total_parts=2)
        self.assertEqual(self.scoped()['result'],'sent')

    def test_page_by_time_zone_stable_ids_and_scope(self):
        stamp = datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=2)
        ids = {self.route(str(i), sample=1, when=stamp) for i in range(delivery.PAGE+1)}
        self.assertEqual(self.scoped(hours=1)['result'], 'empty')
        page = self.scoped()
        self.assertTrue(page['more'])
        last = self.scoped(before=page['items'][-1]['id'])
        self.assertFalse(last['more'])
        self.assertEqual(ids, {v['id'] for v in page['items']+last['items']})
        self.assertEqual(len(last['items']), 1)
        with self.journal.db() as db:
            db.execute("UPDATE inbox SET source='other' WHERE id=?", (last['event']['id'],))
        for args in ({'hours':True}, {'hours':0}, {'before':'missing'}, {'id':last['event']['id']}, {'id':[]},
                     {'action':'retry'}, {'before':{}}, {'hours':'1'}):
            with self.assertRaises(ValueError):
                self.scoped(**args)
