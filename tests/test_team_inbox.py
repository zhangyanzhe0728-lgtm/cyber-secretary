"""同库多秘书的归属、改派和回执。工作台、事件、项目和发送回执全部是临时样本。"""
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from configuration import ConfigurationConflict, ConfigStore
from events import Event, assignment
from events.impl.dingtalk import MESSAGE_RECEIVED, MESSAGE_REACTION
from guide import prepare
from inbox import api, threads
from inbox.tools import send
from integrations import case_tools, workflows
from integrations.dingtalk import message_event_id
from integrations.dingtalk_reactions import ReplyReferences
from sessions.codebuddy import CodeBuddy
from sessions.codex import CodexCLI
from sessions.conversations import Conversations
from sessions.dispatch import ToolContext
from sessions.roles import DEFAULT, role_config, target_for
from web import team
from web.attention import overview

if __package__:
    from .test_architecture import equipment_plan
    from .test_gitlab_reader import gitlab_stub, source, update
else:
    from test_architecture import equipment_plan
    from test_gitlab_reader import gitlab_stub, source, update


SECOND = 'r' + 'a' * 16
PROVIDERS = ('codex', 'codebuddy', 'api_' + 'b' * 24)
WHEN = '2030-01-05T10:00:00Z'


def request(key):
    return dict(requestKey=key, caseKey=key, kind='action', title='请核对设备', body='示例',
                purpose='return', choices=['已归还'])


class TeamInbox(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'config.json'
        self.reload()
        doc = prepare(self.store.read(), equipment_plan())
        doc['secretary']['enabled'] = True
        self.store.save(doc)

    def reload(self):
        self.store = ConfigStore(self.path)
        self.journal = self.store.journal
        self.box = self.store.mailbox
        self.events = []
        for role in (DEFAULT, SECOND):
            for provider in PROVIDERS:
                target = target_for(role, provider)
                self.journal.secretary_targets.add(target)
                self.journal.destinations[target] = self.events.append

    def assign(self, *subs, provider='codex', paused=False, hub=None):
        doc = self.store.read()
        doc['team'] = dict(roles=[
            dict(id=DEFAULT, name='清单', automationProvider=doc.get('automationProvider', 'codex'),
                 paused=False, instructions=''),
            dict(id=SECOND, name='反馈', automationProvider=provider, paused=paused, instructions='')],
            assignments={sid: SECOND for sid in subs})
        if hub:
            hub.create_role(SECOND, doc)
        else:
            self.store.save(doc, team_change=True)

    def route(self, ident, event=None):
        event = event or dict(type='manual.request', sourceId='equipment', data={'text': '借用投影仪'})
        value = Event(**dict(event, id=ident, occurredAt=WHEN, receivedAt=WHEN))
        doc = self.store.read()
        matched, status = self.journal.route(doc, value, self.events.append)
        self.assertEqual(status, 'queued')
        self.assertTrue(matched)
        with self.journal.db() as db:
            db.execute('INSERT INTO lookups(id,revision,value) VALUES (?,?,?)', (ident, doc['revision'], '{}'))
        return self.context(value)

    def publish(self, ident, event):
        value = Event(**dict(event, id=ident, occurredAt=WHEN, receivedAt=WHEN))
        return self.journal.route(self.store.read(), value, self.events.append)

    def context(self, value):
        return ToolContext(self.store, asdict(value), subscriptions=tuple(self.journal.matched(value.id)),
                           role_id=self.journal.role_for(value.id))

    def reply(self, ident, key):
        result = self.box.submit(dict(id=ident, requestKey=key, choice='已归还'), self.events.append)
        self.assertEqual(result['delivery'], 'queued')
        self.assertEqual(result['eventId'], self.events[-1].id)
        return self.context(self.events[-1])

    def test_same_provider_move_blocks_old_idempotency_keys_case_links_and_stale_authority(self):
        self.assign()
        first = self.route('first')
        old = send(first, request('one'))['messageId']
        self.assign('return-request')
        second = self.route('second')
        self.assertEqual(second.role_id, SECOND)
        for context, args in ((first, request('ignored')), (replace(second, role_id=DEFAULT), request('ignored')),
                              (second, request('one')), (second, dict(request('one'), requestKey='new-key')),
                              (second, dict(request('two'), relatedEventIds=['first']))):
            with self.subTest(args=args), self.assertRaises(PermissionError):
                send(context, args)
        new = send(second, request('two'))['messageId']
        self.assertEqual(self.box.listing()['total'], 2)
        for role, ident in ((DEFAULT, old), (SECOND, new)):
            self.assertEqual(self.box.detail(ident)['roleId'], role)
            rows = self.box.listing(role_id=role)
            self.assertEqual([r['id'] for r in rows.pop('items')], [ident])
            self.assertEqual(rows, self.box.listing(True, role))
            self.assertEqual((rows['unread'], rows['pending']), (1, 1))
        self.box.detail(old, mark=True)
        self.assertEqual(self.box.listing(True, SECOND)['unread'], 1)
        self.assertEqual(self.box.listing(True, DEFAULT)['unread'], 0)
        self.assertEqual(self.box.links('first'), [dict(id=old, title='请核对设备')])

    def test_real_reply_and_redelivery_stay_with_each_original_provider_after_restart(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.assign('return-request', 'return-feedback', provider=provider)
                ident = send(self.route(provider), request(provider))['messageId']
                self.assign(provider='codebuddy' if provider == 'codex' else 'codex', paused=True)
                self.reload()
                reply = self.reply(ident, 'returned-' + provider)
                self.assertFalse(reply.subscriptions)
                self.assertEqual(self.journal.policy(reply.event['id']), 'internal')
                expected = target_for(SECOND, provider)
                self.assertEqual(self.journal.target_for(reply.event['id']), expected)
                self.assertEqual(reply.role_id, SECOND)
                update_args = dict(requestKey='follow-' + provider, body='已核实', state='done')
                for role in (DEFAULT, SECOND):
                    with self.assertRaises(PermissionError):
                        send(replace(reply, role_id=role), update_args)
                self.assign('return-feedback', provider='codex')
                redelivery = self.box.redeliver(dict(id=ident, eventId=reply.event['id'], requestKey='retry-' + provider,
                    responseId=reply.event['data']['responseId']), self.events.append, unhandled=lambda _: True)
                self.assertEqual(self.journal.target_for(redelivery['eventId']), expected)
                with self.assertRaises(PermissionError):
                    send(reply, update_args)
                self.assertEqual(send(self.context(self.events[-1]), update_args)['status'], 'done')
                self.assertEqual(len(self.box.detail(ident)['posts']), 1)

    def test_receipt_follows_original_but_hides_other_secretarys_new_rule(self):
        ident = send(self.route('first'), request('old'))['messageId']
        doc = self.store.read()
        rule = next(s for s in doc['subscriptions'] if s['id'] == 'return-feedback')
        doc['subscriptions'].append(dict(rule, id='second-only', name='另一位的专属规则',
                                         rules=[dict(title='仅乙', rules=['只交给乙的内部说明'])]))
        self.store.save(doc)
        hub = Conversations(self.store, [CodexCLI(), CodeBuddy()])
        self.addCleanup(hub.primary.close)
        self.addCleanup(hub.close)
        self.assign('second-only', hub=hub)
        reply = api.handle(self.store, hub.primary, dict(action='respond',
            response=dict(id=ident, requestKey='ok', choice='已归还')))
        self.assertEqual(reply['delivery'], 'queued')
        self.assertEqual(self.journal.target_for(reply['eventId']), 'secretary')
        self.assertEqual([s['id'] for s in self.journal.matched(reply['eventId'])], ['return-feedback'])
        with hub.primary.db() as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (reply['eventId'],))
        definition = self.journal.lookup(hub.primary, dict(handlingRules=[]), role_config(self.store.read(), DEFAULT))
        self.assertEqual([s['id'] for s in definition['subscriptions']], ['return-feedback'])
        self.assertNotIn('只交给乙的内部说明', str(definition))
        with self.assertRaises(PermissionError):
            self.journal.matched(reply['eventId'], role_id=SECOND)

    def test_owner_can_reply_from_overview_but_only_original_queue_receives_it(self):
        hub = Conversations(self.store, [CodexCLI(), CodeBuddy()])
        self.addCleanup(hub.close)
        self.assign('return-request', 'return-feedback', provider='codebuddy', hub=hub)
        ident = send(self.route('work'), request('item'))['messageId']
        self.assign()
        result = api.handle(self.store, hub.primary, dict(action='respond',
            response=dict(id=ident, requestKey='accepted', choice='已归还')))
        self.assertEqual(result['delivery'], 'queued')
        current = api.handle(self.store, hub.primary, dict(action='view', id=ident))
        self.assertEqual(current['roleId'], SECOND)
        self.assertEqual(current['replies'][0]['processing'], 'pending')
        self.assertEqual(overview(self.store, hub.primary, None, role_id=DEFAULT)['total'], 0)
        for role_id in (None, SECOND):
            rows = overview(self.store, hub.primary, None, role_id=role_id)
            self.assertEqual([row['id'] for row in rows.pop('items')], [ident])
            self.assertEqual(rows, overview(self.store, hub.primary, None, True, role_id))
        original = hub.for_role(SECOND).sessions['codebuddy']
        for session in hub.all_sessions():
            with session.db() as db:
                exists = db.execute('SELECT 1 FROM jobs WHERE id=?', (result['eventId'],)).fetchone()
                self.assertEqual(bool(exists), session is original)

    def test_single_secretary_switch_keeps_reply_in_initial_queue(self):
        self.journal.automatic_target = lambda doc: target_for(DEFAULT, doc.get('automationProvider', 'codex'))
        ident = send(self.route('old'), request('old'))['messageId']
        self.store.save(dict(self.store.read(), automationProvider='codebuddy'))
        reply = self.reply(ident, 'accepted')
        self.assertEqual(self.journal.target_for(reply.event['id']), 'secretary')
        self.assertEqual(self.route('new').role_id, DEFAULT)
        self.assertEqual(self.journal.target_for('new'), 'chat/codebuddy')

    def test_missing_or_swapped_mailbox_is_not_recreated_or_modified(self):
        self.assign('return-request')
        ident = send(self.route('record'), request('record'))['messageId']
        path = self.box.path
        backup = path.with_name('backup.sqlite3')
        path.rename(backup)
        with self.assertRaises(FileNotFoundError):
            self.box.detail(ident, mark=True)
        self.assertFalse(path.exists())
        path.write_bytes(b'unrelated')
        with self.assertRaises(ValueError):
            self.box.detail(ident, mark=True)
        self.assertEqual(path.read_bytes(), b'unrelated')
        backup.replace(path)
        self.assertTrue(self.box.detail(ident)['unread'])

    def test_unmigrated_letter_uses_expired_original_target_and_never_trusts_submitted_metadata(self):
        self.journal.automatic_target = lambda doc: 'chat/codebuddy'
        self.journal.role_target = lambda doc, role: 'chat/codebuddy'
        ident = send(self.route('legacy'), request('old'))['messageId']
        with self.box.db(True) as db:
            db.execute('DROP TABLE letter_targets')
        with self.journal.db() as db:
            db.execute("UPDATE inbox SET state='expired',matches='[]' WHERE id='legacy'")
        self.reload()
        self.assign('return-request', 'return-feedback')
        self.assertEqual(self.box.listing(role_id=DEFAULT)['items'][0]['id'], ident)
        self.assertEqual(self.box.listing(role_id=SECOND)['total'], 0)
        reply = self.reply(ident, 'legacy-response')
        self.assertEqual(self.journal.target_for(reply.event['id']), 'chat/codebuddy')
        forged = dict(reply.event, data=dict(reply.event['data'], originEventId='other'))
        with self.assertRaises(PermissionError):
            self.box.continuation(forged, self.store.read(), reply.subscriptions)

    def pipeline(self):
        project = source('pipelines')
        doc = self.store.read()
        doc['sources'].append(project)
        doc['extensions']['local'].extend(case_tools.LOCAL)
        sub = dict(id='monitor', name='进展', enabled=True, delivery='internal',
                   match=dict(type='gitlab.pipeline', sourceId='git'), rules=[], tools=list(case_tools.NAMES),
                   caseBinding=dict(kind='gitlab', purpose='progress', sourceId='git'))
        sub['caseBinding']['scope'] = case_tools.scope(doc, sub)
        doc['subscriptions'].append(sub)
        self.store.save(doc)
        return project

    def test_subscription_move_between_first_match_and_first_letter_pins_only_that_resource(self):
        self.pipeline()
        self.assign('monitor', provider='codebuddy')
        first = self.route('failed', update())
        self.assign()
        recovered = self.route('recovered', update(state='success'))
        self.assertEqual(self.journal.target_for('recovered'), target_for(SECOND, 'codebuddy'))
        for event in (first, recovered):
            for role in (DEFAULT, SECOND):
                with self.assertRaises(PermissionError):
                    case_tools.read_case(replace(event, role_id=role), {})
        data = update()
        data['data'].update(number='43', url=data['data']['url'][:-2] + '43')
        self.assertEqual(self.route('another', data).role_id, DEFAULT)

    def test_paused_opening_keeps_updates_in_order_through_restart(self):
        self.pipeline()
        self.assign('monitor', provider='codebuddy', paused=True)
        self.assertEqual(self.publish('first', update())[1], 'paused')
        self.reload()
        self.assertEqual(self.publish('success', update(state='success'))[1], 'paused')
        self.journal.recover(self.events.append)
        self.assertFalse(self.events)
        self.assign('monitor')
        self.journal.recover(self.events.append, resume_role=SECOND)
        self.assertEqual([e.id for e in self.events], ['first', 'success'])
        self.assign('monitor', paused=True)
        self.assertEqual(self.publish('again', update())[1], 'queued')
        for ident in ('first', 'success', 'again'):
            self.assertEqual(self.journal.target_for(ident), target_for(SECOND, 'codebuddy'))

    def test_one_old_assistant_keeps_combined_rules_after_switch(self):
        self.pipeline()
        self.assign('monitor', provider='codebuddy')
        self.route('opening', update())
        doc = self.store.read()
        doc['subscriptions'].append(dict(id='ordinary', name='同一更新', enabled=True, delivery='internal',
                                         match=dict(type='gitlab.pipeline', sourceId='git'), tools=[]))
        self.store.save(doc)
        self.assign('monitor', 'ordinary')
        self.assertEqual(self.publish('both', update(state='success')), (['monitor', 'ordinary'], 'queued'))
        self.assertEqual(self.journal.target_for('both'), target_for(SECOND, 'codebuddy'))
        self.assertFalse(assignment.pending(self.journal, self.store.read()))

    def test_two_real_history_targets_need_explicit_assistant_choice(self):
        self.pipeline()
        hub = Conversations(self.store, [CodexCLI(), CodeBuddy()])
        self.addCleanup(hub.primary.close)
        self.addCleanup(hub.close)
        self.assign('monitor', provider='codebuddy', hub=hub)
        self.route('one', update())
        doc = self.store.read()
        before = doc['subscriptions'][-1]
        other = deepcopy(before)
        before['enabled'] = False
        other['id'] = 'another'
        other['caseBinding']['purpose'] = 'another'
        other['caseBinding']['scope'] = case_tools.scope(doc, other)
        doc['subscriptions'].append(other)
        self.store.save(doc)
        self.assign('monitor', 'another')
        self.route('two', update())
        doc = self.store.read()
        doc['subscriptions'][-2]['enabled'] = True
        self.store.save(doc)
        self.assertEqual(self.publish('both', update(state='success'))[1], 'held')
        state = team.summary(hub)
        row, = state['conflicts']
        self.assertEqual({(o['roleId'], o['provider'], o['expired']) for o in row['candidates']},
                         {(SECOND, 'codebuddy', False), (SECOND, 'codex', False)})
        args = dict(op='team', action='resolve', id='both', revision=state['revision'],
                    roleId=SECOND, version=row['version'])
        for invalid in (args, dict(args, provider=PROVIDERS[-1])):
            with self.assertRaises(ConfigurationConflict):
                team.handle(hub, invalid)
        self.assertEqual(team.handle(hub, dict(args, provider='codebuddy'))['result'], 'queued')
        self.assertEqual(self.journal.target_for('both'), target_for(SECOND, 'codebuddy'))
        self.assertEqual([s['id'] for s in self.journal.matched('both')], ['monitor'])

    def test_existing_resource_and_version_cannot_be_changed_by_new_owner(self):
        project = self.pipeline()
        self.assign('monitor', provider='codebuddy')
        first = self.route('failed', update())
        with gitlab_stub(project):
            evidence = case_tools.read_case(first, {})
            saved = case_tools.update_case(first, dict(receipt=evidence['receipt'], title='示例', body='待核实', state='attention'))
        self.assign()
        new = self.route('other')
        info = self.box.detail(saved['messageId'])
        self.assertEqual(info['roleId'], SECOND)
        with self.assertRaises(PermissionError):
            threads.read(self.box, 'monitor', 'progress', info['caseKey'], origin=new.event['id'])
        with self.assertRaises(PermissionError):
            threads.write(self.box, 'monitor', new.event['id'], '进展', purpose='progress', case_key=info['caseKey'],
                          request_key='other', expected=info['version'], state='done', title='已更新', body='错误')
        self.assertEqual(self.box.detail(saved['messageId']), info)
        self.assign('monitor')
        self.reload()
        with gitlab_stub(project, state='success'):
            event = self.route('recovered', update(state='success'))
            self.assertEqual(self.journal.target_for('recovered'), target_for(SECOND, 'codebuddy'))
            recovery = case_tools.read_case(event, {})
            self.assertEqual(recovery['case']['version'], info['version'])
            result = case_tools.update_case(event, dict(receipt=recovery['receipt'], title='已完成', body='已核实', state='done'))
            self.assertEqual(result['messageId'], saved['messageId'])

    def test_preference_change_waits_for_paused_and_transferred_work(self):
        def proposal(layout):
            doc = self.store.read()
            return workflows.preview(self.store, doc, dict(mode='workflow', workflow='minutes',
                                     answers=dict(layout=layout), baseRevision=doc['revision']))[1:]

        created, initial = proposal('owner')
        self.store.save(created)
        sample = initial['samples'][0]['event']
        subs = [s['id'] for s in initial['subscriptions']]
        hub = Conversations(self.store, [CodexCLI(), CodeBuddy()])
        self.addCleanup(hub.primary.close)
        self.addCleanup(hub.close)
        self.assign(*subs, provider='codebuddy', paused=True, hub=hub)
        old = hub.for_role(SECOND).session('codebuddy')
        self.assertEqual(self.publish('work', sample), ([subs[0]], 'paused'))

        def check(session):
            updated, review = proposal('deadline')
            self.store.setup._check_workflow_queue(session, review, self.store.read(), updated)

        with self.subTest(state='paused'), self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            check(old)
        self.assign(*subs, provider='codebuddy')
        self.journal.recover(hub.primary.enqueue, resume_role=SECOND)
        self.assign('return-request')
        with self.subTest(state='transferred'), self.assertRaisesRegex(ConfigurationConflict, '未处理完'):
            check(hub.primary)
        with old.db() as db:
            done = db.execute("UPDATE jobs SET status='completed' WHERE id='work' AND status='pending'")
            self.assertEqual(done.rowcount, 1)
        self.route('unrelated')
        check(hub.primary)

    def group(self):
        doc = self.store.read()
        doc['dingtalk']['accounts'].append(dict(id='test', name='样本', profile='test:local'))
        doc['sources'].append(dict(id='ding', name='组', kind='dingtalk',
            config=dict(accountId='test', conversations=[dict(id='g', type='group', name='示例群')])))
        return doc

    def review_projects(self):
        doc = self.group()
        first = source()
        other = dict(first, id='other', config=dict(first['config'], project='demo/other'))
        doc['sources'].extend([first, other])
        doc['extensions']['local'].extend(case_tools.LOCAL)
        for project in (first, other):
            sub = dict(id='review-' + project['id'], enabled=True, delivery='internal',
                       match=dict(type=MESSAGE_RECEIVED, sourceId='ding'), tools=list(case_tools.NAMES),
                       caseBinding=dict(kind='gitlab', purpose='review', sourceId=project['id']))
            sub['caseBinding']['scope'] = case_tools.scope(doc, sub)
            doc['subscriptions'].append(sub)
        self.store.save(doc)
        self.assign('review-other')
        return first

    @staticmethod
    def review_message(ident, text):
        return dict(type=MESSAGE_RECEIVED, sourceId='ding', data=dict(conversation=dict(id='g'),
                    sender=dict(id='member'), content=[dict(type='text', text=text)], messageId=ident))

    def test_assigning_one_secretary_cannot_resolve_an_ambiguous_project(self):
        first = self.review_projects()

        def choose(ident, text):
            event = self.review_message(ident, text)
            self.assertEqual(self.publish(ident, event), (['review-git', 'review-other'], 'held'))
            current = self.store.read()
            row, = assignment.pending(self.journal, current)
            with self.journal.lock, self.store.lock:
                assignment.decide(self.journal, current, ident, row['version'], DEFAULT)
            self.journal.recover(self.events.append, ident)
            with self.journal.db() as db:
                db.execute('INSERT INTO lookups(id,revision,value) VALUES (?,?,?)', (ident, current['revision'], '{}'))
            context = self.context(self.events[-1])
            self.assertEqual([s['id'] for s in context.subscriptions], ['review-git'])
            return context

        with gitlab_stub(first) as calls:
            ambiguous = choose('ambiguous', '请评审 !42')
            with self.assertRaisesRegex(ValueError, '多个项目'):
                case_tools.read_case(ambiguous, {})
            self.assertFalse(calls)
            cfg = first['config']
            explicit = choose('explicit', f"请评审 {cfg['url']}/{cfg['project']}/-/merge_requests/42")
            self.assertIn('receipt', case_tools.read_case(explicit, {}))
            self.assertTrue(calls)

    def test_ambiguous_selection_does_not_pin_the_first_identifiable_project_after_transfer(self):
        first = self.review_projects()
        message = self.review_message('unclear', '请评审 !42')
        self.assertEqual(self.publish('unclear', message)[1], 'held')
        doc = self.store.read()
        row, = assignment.pending(self.journal, doc)
        with self.journal.lock, self.store.lock:
            assignment.decide(self.journal, doc, 'unclear', row['version'], DEFAULT)
        self.journal.recover(self.events.append, 'unclear')
        self.assertEqual(self.journal.role_for('unclear'), DEFAULT)

        # 这次只选了处理人，无法证明 !42 就是甲的项目。改派后首次明确的请求属于乙。
        next(s for s in doc['subscriptions'] if s['id'] == 'review-other')['enabled'] = False
        self.store.save(doc)
        self.assign('review-git', provider='codebuddy')
        self.reload()
        cfg = first['config']
        link = f"{cfg['url']}/{cfg['project']}/-/merge_requests/42"
        explicit = self.route('explicit', self.review_message('explicit', link))
        self.assertEqual(self.journal.target_for('explicit'), target_for(SECOND, 'codebuddy'))
        self.assertEqual([s['id'] for s in explicit.subscriptions], ['review-git'])
        with gitlab_stub(first):
            self.assertIn('receipt', case_tools.read_case(explicit, {}))

        # 真正核实的事项仍须留在原秘书和原助手。
        self.assign()
        self.route('later', self.review_message('later', link))
        self.assertEqual(self.journal.target_for('later'), target_for(SECOND, 'codebuddy'))

    def test_ambiguous_number_across_overlapping_sources_cannot_reuse_an_old_letter(self):
        first = self.review_projects()
        doc = self.store.read()
        room = next(s for s in doc['sources'] if s['id'] == 'ding')
        doc['sources'].append(dict(room, id='another-room-source'))
        other = next(s for s in doc['subscriptions'] if s['id'] == 'review-other')
        other['match']['sourceId'] = 'another-room-source'
        other['caseBinding']['scope'] = case_tools.scope(doc, other)
        self.store.save(doc)
        cfg = first['config']
        link = f"{cfg['url']}/{cfg['project']}/-/merge_requests/42"
        original = self.route('original', self.review_message('original', link))
        with gitlab_stub(first):
            evidence = case_tools.read_case(original, {})
            case_tools.update_case(original, dict(receipt=evidence['receipt'], title='原信', body='待核实', state='attention'))

        self.assign('review-git', provider='codebuddy')
        # 本来源只命中一个项目，另一个来源却覆盖同一账号和群。裸编号不能关联任一旧信。
        unclear = self.route('unclear', self.review_message('unclear', '请评审 !42'))
        self.assertEqual(unclear.role_id, SECOND)
        with gitlab_stub(first) as calls:
            with self.assertRaisesRegex(ValueError, '多个项目'):
                case_tools.read_case(unclear, {})
            self.assertFalse(calls)
        later = self.route('later', self.review_message('later', link))
        self.assertEqual(later.role_id, DEFAULT)
        self.assertFalse(later.subscriptions)

    def replied_group(self, *subs):
        doc = self.group()
        for sid, kind in (('msg', MESSAGE_RECEIVED), ('emoji', MESSAGE_REACTION)):
            doc['subscriptions'].append(dict(id=sid, name=sid, enabled=True, delivery='internal',
                match=dict(type=kind, sourceId='ding'), rules=[], tools=[]))
        self.store.save(doc)
        hub = Conversations(self.store, [CodexCLI(), CodeBuddy()])
        self.addCleanup(hub.primary.close)
        self.addCleanup(hub.close)
        self.assign('msg', *subs, provider='codebuddy', hub=hub)
        mid = message_event_id('ding', 'g', '11')
        self.route(mid, dict(type=MESSAGE_RECEIVED, sourceId='ding', data=dict(
            content=[], messageId='11', conversation=dict(id='g'), sender=dict(id='test-sender'))))
        self.journal.receipt(mid, 'reply:1', dict(status='sent', messageId='12', conversationId='g',
                             replyToMessageId='11', requestKey='reply:1', sentAt=WHEN))
        return hub, mid

    def test_reaction_requires_same_account_group_local_receipt_and_origin(self):
        hub, mid = self.replied_group()
        self.assign()
        value = Event('emoji', 'ding', MESSAGE_REACTION, WHEN, WHEN, dict(conversation=dict(id='g'), messageId='12'))
        receiver = SimpleNamespace(account=SimpleNamespace(id='test', profile='test:local'))
        refs = ReplyReferences(self.store, hub.primary)
        self.assertTrue(refs.lookup(receiver, value))
        data = value.data
        self.assertEqual(data['originEventId'], mid)
        self.assertFalse(refs.lookup(SimpleNamespace(account=SimpleNamespace(id='test', profile='another')), value))
        reaction = dict(type=MESSAGE_REACTION, sourceId='ding', data=data)
        for index in range(2):
            context = self.route(f'smile-{index}', reaction)
            self.assertEqual(context.role_id, SECOND)
            self.assertFalse(context.subscriptions)
            with self.journal.db() as db:
                db.execute("UPDATE receipts SET part='reply:1' WHERE id=?", (mid,))
        for wrong in (dict(conversation=dict(id='other')), dict(originEventId='bad'), dict(messageId='13')):
            with self.assertRaises(ValueError):
                self.route('wrong', dict(reaction, data=dict(data, **wrong)))

    def test_unassigned_or_ignored_echo_does_not_drop_a_verified_reaction(self):
        hub, original = self.replied_group('emoji')
        doc = self.store.read()
        doc['subscriptions'].append(dict(next(s for s in doc['subscriptions'] if s['id'] == 'msg'), id='other'))
        self.store.save(doc)
        echo = message_event_id('ding', 'g', '12')
        message = dict(type=MESSAGE_RECEIVED, sourceId='ding', data=dict(content=[], messageId='12',
                       conversation=dict(id='g'), sender=dict(id='bot'), replyToMessageId='11'))
        self.assertEqual(self.publish(echo, message)[1], 'held')
        refs = ReplyReferences(self.store, hub.primary)
        receiver = SimpleNamespace(account=SimpleNamespace(id='test', profile='test:local'))
        for state in ('held', 'dismissed'):
            if state == 'dismissed':
                row, = assignment.pending(self.journal, self.store.read())
                team.handle(hub, dict(op='team', action='resolve', roleId='', id=echo,
                            revision=self.store.read()['revision'], version=row['version']))
            with self.subTest(state=state):
                value = Event(state, 'ding', MESSAGE_REACTION, WHEN, WHEN,
                              dict(conversation=dict(id='g'), messageId='12', sender=dict(id='bot')))
                self.assertTrue(refs.lookup(receiver, value))
                self.assertEqual(value.data['originEventId'], original)
                self.assertEqual(self.journal.route(self.store.read(), value, self.events.append)[1], 'queued')
                self.assertEqual(self.journal.target_for(state), target_for(SECOND, 'codebuddy'))
        # 没有可验证的回传正文时，缺少发送时间的旧凭据仍不足以关联原消息。
        self.journal.receipt(original, 'reply:1', dict(status='sent', messageId='12', conversationId='g',
                             replyToMessageId='11', requestKey='reply:1'))
        missing = Event('missing', 'ding', MESSAGE_REACTION, WHEN, WHEN,
                        dict(conversation=dict(id='g'), messageId='12', sender=dict(id='bot')))
        self.assertFalse(refs.lookup(receiver, missing))
        self.assertNotIn('originEventId', missing.data)
