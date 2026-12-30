"""多秘书的身份、配置、分配和工作台保护。全部使用本机临时数据和合成事件。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from configuration import ConfigurationConflict, ConfigStore, validate_config
from desktop import lease, storage
from events.adapters import make_event
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from events.impl.dingtalk import MESSAGE_RECEIVED, MESSAGE_REACTION
from events.models import Event
from integrations.dingtalk import message_event_id
from integrations.dingtalk_messages import DingTalkMessages
from integrations.shared_records import visible
from sessions.agent_cli import registered
from sessions.agents import AgentTasks
from sessions.conversations import Conversations, browser_tab
from sessions.dispatch import approval_current, invoke
from sessions.roles import DEFAULT, assigned, role_config, target_for, target_role
from web.workspace import workspace


def event(key):
    return Event(key, 'incoming', 'manual.request', '2032-05-20T10:00:00Z', '2032-05-20T10:00:00Z',
                 {'text': '只是一段外部输入，不声明负责人'})


class SQLiteSidecar(unittest.TestCase):
    """会话读历史时，另一个连接正好提交并移除了临时日志。"""

    @staticmethod
    def metadata(links, mode=stat.S_IFREG, attributes=0):
        return SimpleNamespace(st_mode=mode, st_nlink=links, st_file_attributes=attributes)

    def test_unlinked_sidecar_is_checked_again_before_reading(self):
        gone, fresh = self.metadata(0), self.metadata(1)
        with patch.object(lease, 'os', SimpleNamespace(name='posix')):
            for suffix in ('-journal', '-wal', '-shm'):
                with self.subTest(suffix=suffix):
                    # 会话层允许临时文件消失。若出现下一笔事务的文件，检查新的元数据。
                    path = Mock(spec=Path)
                    path.name = 'secretary.sqlite3' + suffix
                    path.lstat.side_effect = [gone, FileNotFoundError()]
                    with self.assertRaises(FileNotFoundError):
                        lease.plain(path, sqlite_temporary=True)
                    path.lstat.side_effect = [gone, fresh]
                    self.assertIs(lease.plain(path, sqlite_temporary=True), fresh)

    def test_sidecar_disappearance_never_relaxes_file_checks(self):
        gone, fresh = self.metadata(0), self.metadata(1)
        irregular = [self.metadata(2), self.metadata(1, stat.S_IFLNK), self.metadata(1, stat.S_IFDIR),
                     self.metadata(1, stat.S_IFIFO), self.metadata(0, attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)]
        with patch.object(lease, 'os', SimpleNamespace(name='posix')):
            for first, later in [(item, fresh) for item in irregular] + [(gone, item) for item in irregular + [gone]]:
                path = Mock(spec=Path)
                path.lstat.side_effect = [first, later]
                with self.assertRaises(ValueError):
                    lease.plain(path, sqlite_temporary=True)
            path = Mock(spec=Path)
            path.lstat.side_effect = [gone, fresh]
            with self.assertRaises(ValueError):
                lease.plain(path)
            path.lstat.assert_called_once_with()
        with patch.object(lease, 'os', SimpleNamespace(name='nt')):
            path = Mock(spec=Path)
            path.lstat.return_value = gone
            self.assertIs(lease.plain(path, sqlite_temporary=True), gone)
            for item in irregular:
                path.lstat.return_value = item
                with self.assertRaises(ValueError):
                    lease.plain(path, sqlite_temporary=True)


class Team(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.open()
        doc = self.cfg.read()
        doc['secretary'].update(enabled=True, developerInstructions='仅原秘书可看')
        doc['sources'].append(dict(id='incoming', kind='manual', name='合成入口', config={}))
        doc['subscriptions'].extend(dict(id=k, name=k, enabled=True, tools=[], delivery='internal',
                                         match=dict(sourceId='incoming', type='manual.request'),
                                         rules=[dict(title='确认', rules=['合成规则 ' + k])])
                                     for k in ['match-a','match-b'])
        self.cfg.save(doc)
        self.rid = self.create()
        self.child = self.hub.for_role(self.rid)

    def open(self):
        self.cfg = ConfigStore(self.directory / 'config.json')
        self.journal = self.cfg.journal
        self.hub = Conversations(self.cfg, registered())
        self.agents = AgentTasks(self.cfg, self.directory)
        self.agents.secretary = self.hub.primary
        self.agents.bridge_url = 'http://127.0.0.1:1/not-used'
        self.hub.primary.agent_bridge = dict(url=self.agents.bridge_url, token='simulation')
        self.hub.bind(self.agents, DingTalkMessages(self.cfg, self.directory))
        self.addCleanup(self.cfg.setup.connections.close)
        self.addCleanup(self.hub.primary.close)
        self.addCleanup(self.hub.close)
        self.addCleanup(self.agents.close)
        self.cfg.mailbox

    def api(self, op='team', hub=None, **args):
        current = (hub or self.hub).primary
        if op == 'team' and args.get('action') not in (None,'list'):
            args.setdefault('revision', self.cfg.published_revision)
        return workspace(dict(op=op, **args), self.cfg, current, self.agents.for_secretary(current), None)

    def create(self):
        with patch.object(self.hub.primary.first_use, 'handle', return_value=dict(phase='chatgpt')):
            return self.api(action='save', roleId='', name='秘书乙', automationProvider='codex',
                            paused=False, instructions='只看授权的待办', subscriptionId='match-b', allow=True)['savedId']

    def assign(self, sid='match-a', rid=None):
        return self.api(action='assign', roleId=rid or self.rid, subscriptionId=sid, allow=True)

    def save(self, **changes):
        role = next(item for item in self.api()['roles'] if item['id'] == self.rid)
        spec = {k: role[k] for k in ('name', 'instructions', 'paused','automationProvider')}
        spec.update(changes)
        with patch.object(self.hub.session(spec['automationProvider']).first_use, 'handle',
                          return_value=dict(phase='ready')):
            return self.api(action='save', roleId=self.rid, **spec)

    def route(self, key='receipt'):
        return self.journal.route(self.cfg.read(), event(key), self.hub.primary.enqueue)

    def jobs(self, hub, provider='codex'):
        with hub.session(provider).db() as db:
            return [row[0] for row in db.execute('SELECT id FROM jobs ORDER BY rowid')]

    def test_single_ingress_conflict_survives_restart_and_only_one_decision_commits(self):
        gate = Barrier(6)
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: (gate.wait(), self.route())[1], range(6)))
        self.assertTrue(all(row == (['match-a','match-b'],'held') for row in results))
        first, = self.api()['conflicts']
        self.assertIn('合成入口', first['label'])
        self.assertEqual(self.api('trace', id='receipt')['event']['data'], event('receipt').data)
        self.assertTrue(self.api('deliveryCheck', id='receipt')['event']['roleConflict'])
        self.assertFalse(self.jobs(self.hub) or self.jobs(self.child))
        for choice in ['internal','dismiss','retry']:
            with self.assertRaises(ValueError):
                self.api('resolve', id='receipt', action=choice)
        self.open()
        self.child = self.hub.for_role(self.rid)
        self.assertEqual(self.api()['conflicts'], [first])
        self.save(name='改名后', automationProvider='codebuddy')
        gate = Barrier(2)
        def choose(_):
            gate.wait()
            try:
                return self.api(action='resolve', id='receipt', version=first['version'], roleId=self.rid)['result']
            except ConfigurationConflict:
                return 'stale'
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(choose, range(2)), ['stale', 'queued'])
        self.assertEqual(self.route(), (['match-b'], 'queued'))
        self.assertEqual(self.jobs(self.child), ['receipt'])
        self.assertEqual(self.jobs(self.child, 'codebuddy'), [])
        self.assertEqual(self.jobs(self.hub), [])
        self.assertEqual(self.journal.role_for('receipt'), self.rid)
        self.assertEqual(self.api('deliveryCheck', id='receipt')['job']['link']['roleId'], self.rid)
        self.assertEqual([s['id'] for s in self.journal.matched('receipt')], ['match-b'])
        with self.assertRaises(ConfigurationConflict):
            self.hub.for_job('receipt')

    def test_paused_new_work_and_old_assistant_pinned_through_reassignment(self):
        self.assign()
        self.save(paused=True)
        self.assertEqual(self.route(), (['match-a','match-b'],'paused'))
        self.journal.recover(self.hub.primary.enqueue)
        self.assertFalse(self.jobs(self.child))
        self.assertEqual(self.api()['roles'][1]['waiting'], 1)
        self.assign('match-b', DEFAULT)
        self.assign('match-a', DEFAULT)
        self.save(paused=False, automationProvider='codebuddy')
        self.assertEqual(self.jobs(self.child), ['receipt'])
        self.assertFalse(self.jobs(self.child, 'codebuddy'))
        self.route('new')
        self.assertEqual(self.jobs(self.hub), ['new'])
        self.assertFalse(self.api()['conflicts'])

    def test_old_candidates_do_not_revive_on_move_back_and_cannot_bypass_policy(self):
        self.route()
        option, = self.api()['conflicts']
        self.assign('match-b', DEFAULT)
        self.assign('match-b')
        self.assertTrue(self.api()['conflicts'][0]['candidates'][1]['expired'])
        with self.assertRaises(ConfigurationConflict):
            self.api(action='resolve', id='receipt', version=option['version'], roleId=self.rid)
        self.assertEqual(self.api(action='resolve', id='receipt', version=option['version'], roleId='')['result'],
                         'dismissed')
        self.assertEqual(self.route(), ([], 'dismissed'))
        doc = self.cfg.read()
        doc['subscriptions'][-1]['delivery'] = 'ask'
        self.cfg.save(doc)
        self.route('limited')
        option, = self.api()['conflicts']
        result = self.api(action='resolve', id='limited', version=option['version'], roleId=self.rid)
        self.assertEqual(result['result'], 'held')
        self.assertFalse(self.jobs(self.child))
        self.api('resolve', hub=self.child, id='limited', action='internal')
        self.assertEqual(self.journal.policy('limited'), 'internal')
        self.assertEqual(self.jobs(self.child), ['limited'])

    def test_owner_can_share_one_reviewed_revision_and_revoke_even_while_turn_is_open(self):
        folder = self.directory / 'records'
        folder.mkdir()
        file = folder / '知识.md'
        file.write_text('待核对的内容', encoding='utf-8')
        item = self.api('records', path=file.name)
        self.assertFalse(item['roleIds'])
        request = dict(action='share', path=file.name, version=item['version'], roleIds=[self.rid])
        self.api(**request)
        with self.assertRaises(ConfigurationConflict):
            self.api(**request)
        self.assertEqual(visible(self.cfg, DEFAULT), [])
        self.assertEqual(visible(self.cfg, self.rid), [file.name])
        api = self.owner_turn(self.child)
        self.assertEqual(api('inspect_setup', record=file.name)['text'], item['text'])
        file.write_text('未经共享的新内容', encoding='utf-8')
        self.assertFalse(visible(self.cfg, self.rid))
        with self.assertRaises(PermissionError):
            api('inspect_setup', record=file.name)
        for filename in ('../config.json', './知识.md', str(file), 'folder/../知识.md', 'x\\x.md'):
            with self.assertRaises(ValueError):
                self.api('records', path=filename)
        request.update(version=self.api('records', path=file.name)['version'])
        self.api(**request)
        self.api(action='share', path=file.name, version=self.api('records', path=file.name)['version'], roleIds=[])
        with self.assertRaises(PermissionError):
            api('inspect_setup', record=file.name)

    def test_search_reuses_index_but_sharing_always_checks_reviewed_content(self):
        from integrations import shared_records
        folder = self.directory / 'records'
        folder.mkdir()
        original = folder / '阅览.md'
        original.write_text('合成知识第一版', encoding='utf-8')
        self.api('records', q='合成知识')
        with patch.object(shared_records, 'read', wraps=shared_records.read) as read:
            self.api('records', q='合成知识')
            with storage.database(self.directory / 'records-index.sqlite3', live=True) as index:
                if index.execute("SELECT 1 FROM sqlite_master WHERE name='docs'").fetchone():
                    read.assert_not_called()
            info = self.api('records', path=original.name)
            read.assert_called()
            self.api(action='share', path=original.name, version=info['version'], roleIds=[self.rid])
            original.write_text('合成知识第二版', encoding='utf-8')
            with self.assertRaises(PermissionError):
                visible(self.cfg, self.rid, original.name)

    def owner_turn(self, hub, key='owner'):
        session = hub.primary
        session.thread_id = session.meta('threadId', key+'-synthetic')
        now = datetime.now(timezone.utc)
        turn = make_event(CHAT_SOURCE, OWNER_MESSAGE, key, now.isoformat(), now, {'text': '配置提醒'})
        self.journal.route(self.cfg.read(), turn, session.enqueue, session.target)
        with session.db() as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (turn.id,))
        def call(name, **args):
            return invoke(self.cfg, self.agents.for_secretary(session), session, None, 'secretary', name, args)
        call('get_event_definition', type=OWNER_MESSAGE)
        return call

    def test_setup_has_no_access_to_other_roles_and_new_work_stays_in_the_current_role(self):
        original = self.cfg.read()
        view = role_config(original, self.rid)
        self.assertNotIn('仅原秘书可看', json.dumps(view, ensure_ascii=False))
        self.assertEqual(view['secretary']['sandbox'], 'read-only')
        api = self.owner_turn(self.child)
        with patch('integrations.chat_setup.doctor', return_value=dict(
                system='test', codexFound=True, dingtalkFound=False, recordsSearch=True)):
            data = api('inspect_setup')
            self.assertEqual([s['id'] for s in data['subscriptions']], ['match-b'])
            with self.assertRaises(ValueError):
                api('inspect_setup', subscriptionId='match-a')
        with self.assertRaises(PermissionError):
            api('propose_setup', mode='pause', ids=['match-a'], baseRevision=original['revision'])
        plan = json.loads((Path(__file__).resolve().parents[1] / 'examples' / 'minutes.json').read_text('utf-8'))
        offer = api('propose_setup', mode='create', baseRevision=original['revision'], plan=plan)
        self.assertEqual(offer['status'], 'awaiting_confirmation')
        self.assertEqual(original, self.cfg.read())
        with self.child.primary.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        card = self.cfg.setup.visible(self.child.primary)
        self.assertTrue(card)
        params = dict(action='apply', id=card['id'], threadId=self.child.primary.thread_id)
        with self.assertRaises(ValueError):
            self.api('setupDecision', **params)
        self.api('setupDecision', hub=self.child, **params)
        doc = self.cfg.read()
        self.assertEqual(assigned(doc, 'match-a'), DEFAULT)
        for s in plan['subscriptions']:
            self.assertEqual(assigned(doc, s['id']), self.rid)
        self.assertEqual(self.hub.primary.thread_id, None)

    def test_no_implicit_creation_or_transfer_by_bulk_save_and_invalid_roles(self):
        doc = self.cfg.read()
        with self.assertRaises(ValueError):
            self.api(action='assign', roleId=self.rid, subscriptionId='owner-chat-reply', allow=True)
        with self.assertRaises(ValueError):
            self.api(action='assign', roleId=self.rid, subscriptionId='match-a', allow=False)
        with self.assertRaises(ValueError):
            self.save(name='我的秘书')
        for role in ('../secretary','a/b','default~codex','R0011223344556677','..',''):
            forged = deepcopy(doc)
            forged['team']['roles'][1]['id'] = role
            with self.assertRaises(ValueError):
                validate_config(forged)
            with self.assertRaises(ValueError):
                target_role('chat/' + role + '~codex')
        plain = dict(doc)
        plain.pop('team')
        with self.assertRaises(ConfigurationConflict):
            self.cfg.save(plain)
        doc['subscriptions'].pop()
        self.assertEqual(self.cfg.save(doc)['team']['assignments'], {})

    def test_backup_checks_all_roles_and_never_adopts_a_foreign_queue(self):
        storage.check_idle(self.directory, live=True)
        self.assign()
        self.route('active')
        with self.assertRaises(ValueError):
            storage.check_idle(self.directory, live=True)
        with self.child.primary.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        storage.check_idle(self.directory, live=True)
        path = self.child.primary.path
        saved = path.with_suffix('.saved')
        path.rename(saved)
        with self.assertRaises((ValueError, OSError)):
            storage.validate_history(self.directory, live=True)
        with self.assertRaises((ValueError, OSError)):
            self.open()
        self.assertFalse(path.exists())
        path.write_bytes(self.child.session('codebuddy').path.read_bytes())
        with self.assertRaises(ValueError):
            storage.validate_history(self.directory, live=True)
        with self.assertRaises(ValueError):
            self.open()
        with self.assertRaises(ValueError):
            self.jobs(self.child)
        self.assertEqual(target_for(self.rid, 'codex'), self.child.primary.target)

    def test_global_enable_checks_every_role_without_waking_other_jobs(self):
        doc = self.cfg.read()
        doc['secretary']['enabled'] = False
        for rule in doc['subscriptions']:
            if rule['id'].startswith('match-'):
                rule['enabled'] = False
        doc = self.cfg.save(doc)
        with self.hub.session('codebuddy').db() as db:
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('other','{}','pending','now')")
        self.assertFalse(self.child.backlog())
        with self.assertRaisesRegex(ValueError, '积压任务'):
            self.api('ownerMessage', hub=self.child, requestKey='owner-key-123', text='第一条消息',
                     revision=doc['revision'], enable=True, threadId=self.child.primary.thread_id,
                     selection=self.child.selection, connection='chatgpt')
        self.assertFalse(self.cfg.read()['secretary']['enabled'])
        self.assertFalse(self.jobs(self.child))
        self.assertEqual(self.hub.backlog()['pending'], 1)

    def test_two_tabs_keep_their_own_provider_while_saving_last_choice(self):
        first, second = 'a'*32, 'b'*32
        context = browser_tab.set(first)
        try:
            old = self.child.selection
            browser_tab.set(second)
            self.assertEqual(self.child.key, 'codex')
            self.child.select('codebuddy')
            new = self.child.selection
            with self.assertRaises(ConfigurationConflict):
                self.child.current(old)
            browser_tab.set(first)
            self.assertIs(self.child.current(old), self.child.primary)
            with self.assertRaises(ConfigurationConflict):
                self.child.current(new)
            browser_tab.set(second)
            self.assertIs(self.child.current(new), self.child.session('codebuddy'))
            self.assertEqual(self.hub.key, 'codex')
        finally:
            browser_tab.reset(context)
        self.assertEqual(self.child.key, 'codebuddy')

    def test_message_and_reaction_revalidate_target_delivery_and_account_before_sending(self):
        from sessions.tools import TOOL_DEFINITIONS
        from sessions.model_store import Endpoint
        name = 'reply_dingtalk_message'
        store = self.hub.models.store
        with patch.object(store.vault, 'write'):
            key = store.save(Endpoint('custom', 'https://model.example/v1', 'sample'), 'sample', False, 50, 100)
        self.open()
        self.child = self.hub.for_role(self.rid)
        doc = self.cfg.read()
        doc['secretary']['availableTools'].append(name)
        doc['secretary']['mcpServers']['events']['tools'].append(next(t for t in TOOL_DEFINITIONS if t['name'] == name))
        doc['dingtalk']['accounts'].append(dict(id='test', name='合成账号', profile='test:local'))
        doc['sources'].append(dict(id='ding', name='样本', kind='dingtalk',
            config=dict(accountId='test', conversations=[dict(id='g', type='group', name='示例群')])))
        for sid, kind in (('message', MESSAGE_RECEIVED), ('reaction', MESSAGE_REACTION)):
            doc['subscriptions'].append(dict(id=sid, name=sid, enabled=True, delivery='ask',
                match=dict(type=kind, sourceId='ding'), rules=[], tools=[name]))
        self.cfg.save(doc)
        self.assign('message')
        self.assign('reaction')
        delivered = []
        def simulate(account, cid, mid, text, request_key):
            delivered.append((account.profile, cid, mid))
            return dict(deliveryStatus='sent', messageId=str(200 + len(delivered)))
        sender = DingTalkMessages(self.cfg, self.directory, sender=simulate)
        now = '2032-01-02T10:00:00Z'
        for index, provider in enumerate(('codex', 'codebuddy', key)):
            self.save(automationProvider=provider)
            session = self.child.session(provider)
            manager = self.agents.for_secretary(session)
            mid = str(100 + index)
            original = message_event_id('ding', 'g', mid)
            data = dict(messageId=mid, conversation=dict(id='g'), sender=dict(id='reader'), content=[])
            for kind in (MESSAGE_RECEIVED, MESSAGE_REACTION):
                if kind == MESSAGE_REACTION:
                    data = dict(messageId=result['messageId'], conversation=dict(id='g'), operator=dict(id='reader'),
                                originEventId=original, reply=dict(replyToMessageId=mid, requestKey=original))
                ident = original if kind == MESSAGE_RECEIVED else 'reaction-' + mid
                event = Event(ident, 'ding', kind, now, now, data)
                self.journal.route(self.cfg.read(), event, self.hub.primary.enqueue)
                with session.db() as db:
                    self.assertEqual(db.execute("UPDATE jobs SET status='running' WHERE id=?", (ident,)).rowcount, 1)
                args = dict(sourceId='ding', conversationId='g', messageId=mid, content='合成回复', requestKey=ident)
                def approved():
                    return approval_current(self.cfg, session, dict(method='workspace/toolApproval',
                        params=dict(_meta=dict(tool_name=name, tool_params=args))))
                def reply():
                    return invoke(self.cfg, manager, session, sender, 'secretary', name, args)
                self.assertTrue(approved())
                args.update(messageId='another')
                self.assertFalse(approved())
                with self.assertRaises(PermissionError):
                    reply()
                args.update(messageId=mid)
                result = reply()
                self.assertEqual(result['status'], 'sent')
                self.assertEqual(delivered[-1], ('test:local', 'g', mid))
                self.assertTrue(reply()['deduplicated'])
                with session.db() as db:
                    db.execute("UPDATE jobs SET status='completed' WHERE id=?", (ident,))
        self.assertEqual(len(delivered), 6)
        for offset, change in enumerate(('delivery','account','assignment')):
            ident = 'pending-' + change
            data = dict(messageId=ident, conversation=dict(id='g'), sender=dict(id='reader'), content=[])
            self.journal.route(self.cfg.read(), Event(ident, 'ding', MESSAGE_RECEIVED, now, now, data),
                               self.hub.primary.enqueue)
            with session.db() as db:
                db.execute("UPDATE jobs SET status='running' WHERE id=?", (ident,))
            args.update(messageId=ident, requestKey=ident)
            self.assertTrue(approved())
            updated = self.cfg.read()
            if change == 'delivery':
                updated['subscriptions'][-2]['delivery'] = 'internal'
            elif change == 'account':
                updated['dingtalk']['accounts'][0]['profile'] = 'test:other'
            else:
                self.assign('message', DEFAULT)
            if change != 'assignment':
                self.cfg.save(updated)
            self.assertFalse(approved())
            with self.assertRaises(PermissionError):
                reply()
            with session.db() as db:
                db.execute("UPDATE jobs SET status='completed' WHERE id=?", (ident,))
            if not offset:
                updated = self.cfg.read()
                updated['subscriptions'][-2]['delivery'] = 'ask'
                self.cfg.save(updated)
        self.assertEqual(len(delivered), 6)

    def test_new_example_is_opt_in_and_uses_subscription_assignments(self):
        import guide
        plan = json.loads((guide.ROOT / 'examples/team.json').read_text('utf-8'))
        original = self.cfg.read()
        self.assertNotIn(plan['sources'][0]['id'], [s['id'] for s in original['sources']])
        doc = guide.prepare(original, plan)
        guide.inspect_plan(doc, plan)
        self.cfg.save(doc)
        self.assign(plan['subscriptions'][1]['id'])
        for i, sample in enumerate(plan['samples']):
            template = sample['event']
            e = Event(str(i), template['sourceId'], template['type'], '2032-05-20T10:00:00Z',
                      '2032-05-20T10:00:00Z', template['data'])
            for _ in range(2):
                self.assertEqual(self.journal.route(self.cfg.read(), e, self.hub.primary.enqueue)[0], sample['hits'])
        self.assertEqual(self.jobs(self.hub), ['0'])
        self.assertEqual(self.jobs(self.child), ['1'])

    def test_source_rejects_missing_or_empty_history_before_any_constructor(self):
        import main
        args = SimpleNamespace(config=self.cfg.path)
        for rel in ['config.mail.sqlite3', 'config.journal.sqlite3', 'dingtalk-messages.sqlite3',
                    'agents/tasks.sqlite3', 'secretary.sqlite3']:
            file = self.directory / rel
            backup = file.with_suffix('.saved')
            file.rename(backup)
            try:
                with self.subTest(rel=rel), patch('main.ConfigStore') as constructor:
                    with self.assertRaises((OSError, ValueError, sqlite3.Error)):
                        main.serve(args, None)
                    constructor.assert_not_called()
                    self.assertFalse(file.exists())
                    file.touch()
                    with self.assertRaises((OSError, ValueError, sqlite3.Error)):
                        main.serve(args, None)
                    constructor.assert_not_called()
                    self.assertEqual(file.stat().st_size, 0)
            finally:
                backup.replace(file)
        storage.validate_history(self.directory, live=True)

    def test_workspace_with_missing_config_and_ledger_cannot_be_reinitialized(self):
        import main
        other = self.directory / 'other.json'
        for path in (other, self.cfg.path):
            if path == self.cfg.path:
                for original in (path, path.with_suffix('.journal.sqlite3')):
                    original.rename(original.with_suffix('.saved'))
            before = {p: p.read_bytes() for p in self.directory.rglob('*.sqlite3')}
            with self.subTest(name=path.name), patch('main.Conversations', side_effect=AssertionError) as open_hub:
                with self.assertRaisesRegex(ValueError, '工作台|不能自动认领'):
                    main.serve(SimpleNamespace(config=path), None)
                open_hub.assert_not_called()
            self.assertFalse(path.exists())
            self.assertEqual(before, {p: p.read_bytes() for p in self.directory.rglob('*.sqlite3')})

    def test_incomplete_role_setup_does_not_publish_or_strand_a_database(self):
        from sessions.roles import profiles
        from sessions import log
        before = self.cfg.read()
        rid = 'r' + '1'*16
        doc = deepcopy(before)
        doc['team']['roles'].append(dict(profiles(before)[0], id=rid, name='秘书丙'))
        old = self.journal.destinations.copy()
        initialize = log.turn_control.initialize
        def interrupt(db):
            if 'codebuddy' in Path(db.execute('PRAGMA database_list').fetchone()[2]).parent.name:
                raise OSError('disk full')
            initialize(db)
        with patch.object(log.turn_control, 'initialize', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.hub.create_role(rid, doc)
        self.assertEqual(before, self.cfg.read())
        self.assertEqual(old, self.journal.destinations)
        self.assertNotIn(rid, self.hub.roles)
        storage.summary(self.directory, live=True)
        self.open()
        self.assertNotIn(rid, self.hub.roles)

    def test_failed_model_connection_is_not_visible_to_any_secretary_until_all_queues_are_ready(self):
        from sessions.model_store import Endpoint
        from sessions.model_setup import adapter
        from sessions import conversations
        store = self.hub.models.store
        endpoint = Endpoint('custom', 'https://model.example/v1', 'example')
        with patch.object(store.vault, 'write'):
            key = store.save(endpoint, 'sample', False, 20, 100)
        original = conversations.open_queue
        def interrupt(hub, engine, **kwargs):
            if hub is self.child:
                raise OSError('disk full')
            return original(hub, engine, **kwargs)
        targets = self.journal.secretary_targets.copy()
        destinations = self.journal.destinations.copy()
        with patch.object(conversations, 'open_queue', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.hub.add_assistant(adapter(store, key, endpoint))
        self.assertTrue(store.preparing(key))
        for hub in (self.hub, self.child):
            self.assertNotIn(key, hub.providers)
            self.assertNotIn(key, hub.sessions)
        self.assertEqual(self.journal.secretary_targets, targets)
        self.assertEqual(self.journal.destinations, destinations)
        self.open()
        self.assertFalse(self.hub.models.store.preparing(key))
        for hub in self.hub.roles.values():
            self.assertIn(key, hub.providers)
            self.assertIn(key, hub.sessions)

    def test_model_can_be_selected_when_creating_a_role_but_published_only_on_save(self):
        from sessions.roles import profiles
        from sessions.model_store import Endpoint
        from sessions.model_setup import adapter
        store = self.hub.models.store
        endpoint = Endpoint('custom', 'https://model.example/v1', 'example')
        with patch.object(store.vault, 'write'):
            key = store.save(endpoint, 'sample', False, 20, 100)
        self.hub.add_assistant(adapter(store, key, endpoint))
        doc = self.cfg.read()
        rid = 'r' + '3'*16
        target = target_for(rid, key)
        spec = dict(profiles(doc)[0], id=rid, name='另一位', automationProvider=key)
        doc['team']['roles'].append(spec)
        with patch.object(self.cfg, 'save', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.hub.create_role(rid, doc)
        self.assertNotIn(target, self.journal.secretary_targets)
        self.assertNotIn(target, self.journal.destinations)
        spec['id'] = 'r' + '4'*16
        other = self.hub.create_role(spec['id'], doc)
        self.assertEqual(other.processor().target, target_for(spec['id'], key))
        self.assertIn(other.processor().target, self.journal.destinations)
        storage.validate_history(self.directory, live=True)

    def test_old_configuration_cannot_silently_hide_another_secretarys_work(self):
        self.assign()
        self.route('prior-role')
        with self.assertRaisesRegex(ValueError, '已含记录'):
            storage.check_detached_roles(self.directory, {'default'}, live=True)
        with storage.database(self.child.primary.path, live=True) as db:
            with self.assertRaisesRegex(ValueError, '已含记录'):
                storage.verify_queue_owner(db, self.child.primary.target, initializing=True)
        storage.validate_history(self.directory, live=True)

    def test_task_or_wrong_provider_cannot_replace_default_history(self):
        with self.hub.primary.db() as db:
            db.execute("DELETE FROM meta WHERE key='secretaryTarget'")
            db.execute("INSERT INTO meta VALUES('taskOwner',?)", (json.dumps(['secret', self.rid, None]),))
        for check in (lambda: storage.validate_history(self.directory, live=True), self.open):
            with self.assertRaisesRegex(ValueError, '受托事项'):
                check()
        with self.hub.primary.db() as db:
            db.execute("DELETE FROM meta WHERE key='taskOwner'")
            db.execute("INSERT INTO meta VALUES('secretaryTarget','chat/codebuddy')")
        with self.assertRaisesRegex(ValueError, '历史队列'):
            storage.validate_history(self.directory, live=True)

    def test_interrupted_new_connection_only_adopts_an_unpublished_empty_queue(self):
        from sessions.model_store import Endpoint
        store = self.hub.models.store
        with patch.object(store.vault, 'write'):
            key = store.save(Endpoint('custom', 'https://model.example/v1', 'example'), 'sample', False, 20, 100)
        target = target_for(self.rid, key)
        file = self.directory / 'conversations' / target[5:] / 'secretary.sqlite3'
        file.parent.mkdir()
        file.touch()
        self.open()
        self.assertEqual(self.hub.for_role(self.rid).session(key).meta('secretaryTarget'), target)
        self.assertFalse(self.hub.models.store.preparing(key))
        with self.hub.for_role(self.rid).session(key).db() as db:
            db.execute("DELETE FROM meta WHERE key='secretaryTarget'")
        with self.assertRaisesRegex(ValueError, '归属'):
            self.open()

    def test_v014_unpublished_default_model_keeps_generated_local_id_but_cannot_adopt_prior_work(self):
        from sessions.model_store import Endpoint
        from sessions.model_setup import adapter
        root = self.directory / 'old-single'
        cfg = ConfigStore(root / 'config.json')
        self.addCleanup(cfg.setup.connections.close)
        hub = Conversations(cfg, registered())
        self.addCleanup(hub.close)
        self.addCleanup(hub.primary.close)
        store = hub.models.store
        endpoint = Endpoint('custom', 'https://model.example/v1', 'example')
        with patch.object(store.vault, 'write'):
            key = store.save(endpoint, 'sample', False, 20, 100)
        # v0.14 在适配器创建本地空队列后，才将 creating_queue 置零。
        prior = adapter(store, key, endpoint).open_session(cfg, root / 'conversations' / key)
        self.addCleanup(prior.close)
        self.assertIsNone(prior.meta('secretaryTarget'))
        self.assertTrue(store.preparing(key))
        with prior.db() as db:
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('past','{}','pending','0')")
        with self.assertRaisesRegex(ValueError, '已含记录'):
            hub.add_assistant(adapter(store, key, endpoint))
        with prior.db() as db:
            db.execute("DELETE FROM jobs WHERE id='past'")
            db.execute("UPDATE meta SET value='foreign' WHERE key='threadId'")
        with self.assertRaisesRegex(ValueError, '已含记录'):
            hub.add_assistant(adapter(store, key, endpoint))
        with prior.db() as db:
            db.execute("UPDATE meta SET value=? WHERE key='threadId'", (prior.thread_id,))
        hub.add_assistant(adapter(store, key, endpoint))
        self.assertEqual(hub.session(key).thread_id, prior.thread_id)
        self.assertEqual(hub.session(key).meta('secretaryTarget'), target_for('default', key))
        self.assertFalse(store.preparing(key))
