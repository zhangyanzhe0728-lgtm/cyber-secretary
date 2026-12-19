"""不用任何真实助手或账号，验证接入、跨页选择、用量暂停与持久投递。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guide
from configuration import ConfigurationConflict
from events import adapters
from sessions.agent_cli import ConnectionIssue
from sessions.codebuddy import CodeBuddy
from sessions.model_store import Endpoint

if __package__:
    from .probe_codebuddy import Workspace, wait
    from .probe_model import MemoryVault, serve_model
else:
    from probe_codebuddy import Workspace, wait
    from probe_model import MemoryVault, serve_model


class Connections(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.path = Path(stack.enter_context(TemporaryDirectory())) / '仅模型 API' / 'config.json'
        self.vault = MemoryVault()
        stack.enter_context(patch('sessions.model_store.SystemVault', return_value=self.vault))
        stack.enter_context(patch('sessions.codex.codex_command', side_effect=RuntimeError('未安装')))
        stack.enter_context(patch.object(CodeBuddy, 'installed', return_value=False))
        self.codex = stack.enter_context(patch('sessions.codex._launch', side_effect=AssertionError('不可启动')))
        self.buddy = stack.enter_context(patch.object(CodeBuddy, 'run_turn', side_effect=AssertionError('不可启动')))
        self.server = serve_model(stack)
        self.working = stack.enter_context(ExitStack())
        self.open()

    def tearDown(self):
        self.codex.assert_not_called()
        self.buddy.assert_not_called()
        self.assertFalse(self.server.errors)
        self.assert_hidden()

    def open(self):
        self.app = Workspace(self.working, self.path)
        self.hub = self.app.hub
        self.store = self.hub.models.store
        self.api = self.hub.models.handle
        self.cfg = self.app.config
        self.app.chat = self.hub.current(self.hub.selection)

    def assert_hidden(self):
        snapshot = [self.cfg.read(), self.hub.describe(), self.hub.snapshot(), self.hub.models.store.profiles()]
        self.assertNotIn(self.server.secret, repr(snapshot))
        for file in self.path.parent.rglob('*'):
            if file.is_file() and file.suffix not in ('.lock', '-shm'):
                self.assertNotIn(self.server.secret.encode(), file.read_bytes(), file.name)

    def request(self, model=None, key='', **patches):
        model = model or self.server
        cap = self.store.usage()['limit']
        return dict(action='test', id=secrets.token_hex(16), selection=self.hub.selection, previous=cap,
                    limit=cap, service='custom', base=model.base, model=model.model, secret=model.secret,
                    replace=key, version=str(self.store.status(key)['version']) if key else '') | patches

    def detect(self, data):
        reply = self.app.post('model-api', data)
        self.assertNotIn(data['secret'], repr(reply))
        return dict(action='save', id=data['id'], ticket=reply['ticket'], selection=data['selection'])

    def connect(self, model=None, **patches):
        save = self.detect(self.request(model, **patches))
        result = self.app.post('model-api', save)
        self.app.chat = self.hub.current(result['selection'])
        self.assertEqual(self.app.chat.provider, result['current'])
        return self.hub.key

    def test_same_origin_required_and_cannot_enqueue_or_save_with_a_tool_token(self):
        with closing(HTTPConnection('127.0.0.1', self.app.server.server_port)) as client:
            headers = {'Content-Type': 'application/json', 'X-Event-Config': '1',
                       'Origin': 'http://127.0.0.1:' + str(client.port), 'Sec-Fetch-Site': 'same-origin'}
            for extra in ({'Origin': ''}, {'Sec-Fetch-Site': 'none'}, {'Authorization': 'Bearer test'},
                          {'X-Event-Config': ''}):
                client.request('POST', '/api/model-api', json.dumps(self.request()), headers | extra)
                response = client.getresponse()
                self.assertEqual(response.status, 403)
                self.assertNotIn(self.server.secret, response.read().decode())
        for data in (self.request(model=self.server, base='https://example.org/' + self.server.secret),
                     self.request(service='bailian'), self.request(usage=0), self.request(limit=True)):
            with self.assertRaises(ValueError):
                self.api(data)
        self.assertFalse(self.server.calls)
        self.assertFalse(self.vault.values)
        self.assertFalse(self.cfg.read()['secretary']['enabled'])

    def test_test_is_not_save_and_ticket_is_bound_to_parameters_and_selection(self):
        stale = self.detect(self.request())
        self.assertFalse(self.vault.values)
        self.assertEqual(self.store.profiles(), {})
        self.assertEqual(len(self.server.calls), 3)
        self.assertEqual(len(self.hub.providers), 2)
        self.api(dict(action='cancel', id=stale['id']))
        with self.assertRaises(ConfigurationConflict):
            self.api(stale)
        save = self.detect(self.request())
        for tampered in (save | dict(secret='other-key'), save | dict(ticket='forged'),
                         save | dict(selection='other'), save | dict(textOnly=False)):
            with self.assertRaises(ValueError):
                self.api(tampered)
        with patch('sessions.model_setup.time.monotonic', return_value=10**14):
            with self.assertRaises(ConfigurationConflict):
                self.api(save)
        first = self.detect(self.request())
        second = self.detect(self.request())
        self.api(first)
        for old in (first, second):
            with self.assertRaises(ConfigurationConflict):
                self.api(old)
        with self.assertRaisesRegex(ValueError, '已保存'):
            self.api(self.detect(self.request()))
        self.assertEqual(len(self.vault.values), 1)
        self.assertEqual(self.store.usage()['used'], 15)
        self.assertEqual(len(self.server.turns), 0)
        self.assertFalse(self.cfg.read()['secretary']['enabled'])
        doc = self.cfg.read()
        doc['automationProvider'] = 'api_' + secrets.token_hex(12)
        with self.assertRaises(ConfigurationConflict):
            self.cfg.save(doc)

    def test_text_only_never_activates_automation_or_uses_tools(self):
        self.server.text_only = True
        key = self.connect()
        self.assertEqual(len(self.server.calls), 2)
        self.assertIn(key, self.hub.text)
        self.assertNotIn('chat/' + key, self.cfg.journal.secretary_targets)
        params = dict(op='ownerMessage', text='合成消息', selection=self.hub.selection, revision=1,
                      requestKey='text-test-1', threadId=self.app.chat.thread_id, enable=False)
        with self.assertRaises(AssertionError):
            self.app.click(**(params | dict(enable=True)))
        receipt = self.app.click(**params)
        self.app.finish(receipt['id'])
        self.assertNotIn('tools', self.server.calls[-1])
        doc = self.cfg.read()
        self.assertFalse(doc['secretary']['enabled'])
        doc['automationProvider'] = key
        with self.assertRaises(ValueError):
            self.cfg.save(doc)
        self.assertIs(self.hub.processor(), self.app.main)

    def test_cannot_change_destinations_by_editing_a_key_or_a_stale_tab(self):
        original = self.connect()
        self.app.finish(self.app.submit('old-setup', '只交给第一位助手'))
        self.assertEqual(self.cfg.read()['automationProvider'], original)
        newer = serve_model(self.working)
        newer.model = 'other-model'
        with self.assertRaisesRegex(ValueError, '不能更换'):
            self.api(self.request(newer, key=original))
        before = self.hub.selection
        other = self.connect(newer)
        self.assertNotEqual(original, other)
        self.assertIs(self.hub.processor(), self.hub.session(original))
        self.app.finish(self.app.submit('other-setup', '交给第二位助手'))
        self.assertNotIn('只交给第一位助手', repr(newer.calls))
        self.assertFalse(newer.turns[0]['history'])
        self.assertFalse(newer.errors)
        with self.assertRaises(ConfigurationConflict):
            self.api(self.request(selection=before))
        self.assertEqual(len(newer.calls), 7)
        current = self.store.usage()['used']
        self.working.close()
        self.open()
        self.assertEqual(self.hub.key, other)
        self.assertEqual(self.hub.processor().provider, original)
        self.assertEqual(len(self.hub.session(original).history()['items']), 1)
        self.assertEqual(self.hub.snapshot()['conversation']['modelUsage']['used'], current)
        self.hub.configure(dict(op='connections', action='select', selection=self.hub.selection, provider=original))
        self.assertEqual(self.store.usage()['used'], current)

    def test_cancel_before_or_during_validation_sends_no_probe(self):
        entered, resume = threading.Event(), threading.Event()
        data, read = self.request(), self.store.usage

        def blocked(*args):
            entered.set()
            self.assertTrue(resume.wait(15))
            return read(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(self.store, 'usage', blocked):
            attempt = pool.submit(self.api, data)
            try:
                self.assertTrue(entered.wait(10))
                self.api(dict(action='cancel', id=data['id']))
            finally:
                resume.set()
            with self.assertRaisesRegex(ValueError, '取消'):
                attempt.result(timeout=5)
        early = self.request()
        self.api(dict(action='cancel', id=early['id']))
        with self.assertRaisesRegex(ValueError, '取消'):
            self.api(early)
        self.assertFalse(self.hub.models.pending)
        self.assertFalse(self.server.calls)
        self.assertEqual(read()['used'], 0)

    def test_full_capacity_refuses_before_billing_and_forget_frees_a_slot(self):
        for index in range(12):
            endpoint = Endpoint('custom', self.server.base, f'sample-{index}')
            key = self.store.save(endpoint, secrets.token_hex(16), False, 100, 100)
        with self.assertRaisesRegex(ValueError, '12'):
            self.api(self.request())
        self.assertFalse(self.server.calls)
        self.store.unavailable(key, 1, forget=endpoint)
        self.connect()
        self.assertEqual(len(self.store.profiles()), 13)
        self.assertEqual(len(self.server.calls), 3)

    def test_preparing_request_cannot_leave_after_forget(self):
        key = self.connect()
        session = self.app.chat
        entered, resume = threading.Event(), threading.Event()
        check = session.check_send

        def pause(job):
            entered.set()
            self.assertTrue(resume.wait(20))
            check(job)

        with patch.object(session, 'check_send', pause):
            ident = self.app.submit('forget-before-send', '合成撤销样本')
            try:
                self.assertTrue(entered.wait(15))
                self.assertEqual(session.meta('preparingJob'), ident)
                self.app.post('model-api', dict(action='forget', provider=key, version='1'))
                self.assertFalse(session.engine.status()['ready'])
            finally:
                resume.set()
            self.app.finish(ident, 'failed')
        self.assertEqual(len(self.server.calls), 3)
        self.assertEqual(self.store.usage()['used'], 3)
        self.assertFalse(self.server.turns)

    def test_forget_while_queue_commit_is_waiting_for_a_reader(self):
        key = self.connect()
        session = self.app.chat
        entered, resume = threading.Event(), threading.Event()
        check = session.check_send

        def pause(job):
            entered.set()
            self.assertTrue(resume.wait(15))
            check(job)

        with patch.object(session, 'check_send', pause), closing(sqlite3.connect(session.path)) as reader:
            ident = self.app.submit('forget-at-commit', '合成撤销样本')
            try:
                self.assertTrue(entered.wait(10))
                reader.execute('BEGIN')
                row = reader.execute("SELECT value FROM meta WHERE key='preparingJob'").fetchone()
                self.assertEqual(row[0], ident)
                resume.set()
                # 读锁使首次提交停在队列 COMMIT，计数库已独立提交，正文仍没有出站。
                wait(lambda: self.store.usage()['used'] == 4, seconds=5)
                self.app.post('model-api', dict(action='forget', provider=key, version='1'))
                self.assertFalse(session.engine.status()['ready'])
                self.assertEqual(len(self.server.calls), 3)
            finally:
                resume.set()
                reader.rollback()
        self.app.finish(ident, 'failed')
        self.assertEqual(len(self.server.calls), 3)
        self.assertFalse(self.server.turns)

    def test_401_during_rotation_stops_the_version_actually_used(self):
        key = self.connect()
        session = self.app.chat
        entered, resume = threading.Event(), threading.Event()
        execute = session.execute

        def pause(*args):
            entered.set()
            self.assertTrue(resume.wait(45))
            return execute(*args)

        with patch.object(session, 'execute', pause):
            first = self.app.submit('rotate-first-401', '第一条')
            try:
                self.assertTrue(entered.wait(15))
                self.server.secret = secrets.token_hex(24)
                self.assertEqual(self.connect(key=key), key)
                self.assertEqual(self.store.status(key)['version'], 2)
                second = self.app.submit('rotate-second-401', '留在队列')
                self.server.reject = 401
            finally:
                resume.set()
            self.app.finish(first, 'failed')
            wait(lambda: session.paused, seconds=10)
        self.assertFalse(self.store.status(key)['ready'])
        self.assertEqual(len(self.server.calls), 7)
        self.assertEqual(self.hub.backlog()['pending'], 1)
        self.server.reject = None
        self.assertEqual(self.connect(key=key), key)
        self.app.finish(second)

    def test_disconnected_history_sleeps_and_resumes_with_the_original_queue(self):
        key = self.connect()
        self.api(dict(action='forget', provider=key, version='1'))
        self.working.close()
        self.open()
        session = self.app.chat
        self.assertFalse(session.worker.is_alive())

        def revision():
            profiles = self.hub.snapshot()['conversation']['providers']
            return next(item['historyRevision'] for item in profiles if item['id'] == key)

        before = revision()
        with patch.object(session, '_claim') as claim:
            self.assertEqual(revision(), before)
            claim.assert_not_called()
        self.connect(key=key)
        self.app.finish(self.app.submit('restore-model-queue', '恢复后发送'))
        wait(lambda: not session.worker.is_alive(), seconds=10)
        self.assertEqual(self.hub.key, key)
        self.api(dict(action='forget', provider=key, version=str(self.store.status(key)['version'])))
        self.assertNotEqual(revision(), before)
        self.assertEqual(len(session.history()['items']), 1)

    def test_deadline_during_local_commit_can_be_retried_by_owner(self):
        self.connect()
        session = self.app.chat
        check = session.check_send
        with patch('sessions.model_protocol.time') as clock:
            clock.monotonic.return_value = 0

            def expire(job):
                check(job)
                clock.monotonic.return_value = float('inf')

            with patch.object(session, 'check_send', expire):
                ident = self.app.submit('model-local-timeout', '本地提交超时')
                failed = self.app.finish(ident, 'failed')
        self.assertIn('超时', failed['error'])
        self.assertFalse(failed['timeline'])
        self.assertEqual(self.store.usage()['used'], 4)
        self.assertEqual(len(self.server.calls), 3)
        session.resolve_job(ident, 'retry', failed['turn_id'], 'failed')
        self.app.finish(ident)
        self.assertEqual(len(self.server.turns), 1)

    def test_first_429_can_be_retried_only_by_owner(self):
        self.connect()
        self.server.reject = 429
        ident = self.app.submit('model-quota-test', '合成限流样本')
        failure = self.app.finish(ident, 'failed')
        self.assertIn('限流', failure['error'])
        self.assertFalse(failure['timeline'])
        self.assertEqual(len(self.server.calls), 4)
        self.server.reject = None
        self.app.chat.resolve_job(ident, 'retry', failure['turn_id'], 'failed')
        self.app.finish(ident)
        self.assertEqual(len(self.server.turns), 1)

    def test_saved_key_can_be_forgotten_then_refreshed_without_moving_jobs(self):
        with patch.object(self.vault, 'write', side_effect=ConnectionIssue('keyRequired')):
            with self.assertRaisesRegex(ValueError, '凭据库'):
                self.api(self.detect(self.request()))
        self.assertFalse(self.store.profiles())
        key = self.connect()
        thread = self.app.chat.thread_id
        stale = self.detect(self.request(key=key))
        forget = dict(action='forget', provider=key, version='1')
        self.api(forget)
        self.assertFalse(self.vault.values)
        self.assertTrue(self.app.chat.engine.paused())
        with self.assertRaises(ValueError):
            self.api(stale)
        with self.assertRaises(ValueError):
            self.api(forget)
        self.server.secret = secrets.token_hex(24)
        self.assertEqual(self.connect(key=key), key)
        self.assertEqual(self.app.chat.thread_id, thread)
        self.assertFalse(self.app.chat.engine.paused())
        self.assertEqual(len(self.vault.values), 1)
        self.app.chat.first_use.connection_lost(1, 'keyRequired')
        self.assertTrue(self.app.chat.engine.installed())
        self.app.finish(self.app.submit('rotate-test', '更换后发送'))

    def test_daily_cap_stops_pending_events_and_never_replays_partial_actions(self):
        key = self.connect(limit=7)
        self.app.finish(self.app.submit('limited-weekly', '周报提醒'))
        doc = self.app.confirm()
        self.assertEqual(self.store.usage()['used'], 7)
        self.assertEqual(len(self.server.calls), 7)
        self.assertTrue(self.app.chat.engine.paused())
        with self.assertRaises(ConnectionIssue):
            self.api(self.request(limit=50))
        self.assertEqual(self.store.usage()['limit'], 7)
        events = []
        for day in (4, 11):
            event, = adapters.timer(doc['sources'][-1], None, datetime(2030, 1, day, 8, 30, 15, tzinfo=timezone.utc))
            self.cfg.journal.route(doc, event, self.app.main.enqueue)
            events.append(event)
        wait(lambda: self.app.chat.paused, 5)
        self.assertEqual(self.hub.backlog()['pending'], 2)
        self.assertEqual(len(self.server.calls), 7)
        self.api(dict(action='limit', limit=9, previous=7))
        first = self.app.finish(events[0].id, 'uncertain')
        self.assertEqual(self.cfg.mailbox.listing()['unread'], 1)
        self.assertEqual(self.store.usage()['used'], 9)
        self.assertIn('上限', first['error'])
        self.assertEqual(first['timeline'][-1]['result']['status'], 'sent')
        self.working.close()
        self.open()
        self.assertEqual(self.hub.processor().provider, key)
        with self.assertRaises(ValueError):
            self.api(dict(action='limit', previous=7, limit=200))
        with patch.object(self.store, 'today', return_value='2050-05-02'):
            self.assertEqual(self.store.usage()['used'], 0)
            self.assertEqual(self.hub.backlog()['uncertain'], 1)
            self.assertEqual(self.hub.backlog()['pending'], 1)
            self.assertEqual(len(self.server.calls), 9)
            with self.assertRaises(ValueError):
                self.app.chat.resolve_job(first['id'], 'retry', first['turn_id'], 'uncertain')
            self.app.chat.resolve_job(first['id'], 'skip', first['turn_id'], 'uncertain')
            self.app.finish(events[1].id)
            self.assertEqual(len(self.server.calls), 13)
            self.assertEqual(self.store.usage()['used'], 4)
            self.assertEqual(self.cfg.mailbox.listing()['unread'], 2)

    def test_single_api_workspace_can_also_apply_an_existing_plan_with_guide(self):
        key = self.connect()
        stop = threading.Event()
        worker = threading.Thread(target=self.app.runtime.run, args=(stop,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 4)
        self.addCleanup(stop.set)
        args = SimpleNamespace(port=self.app.server.server_port, revision=1, action='apply',
                               plan=guide.ROOT/'examples/minutes.json', start_secretary=True,
                               activate=True, assistant=key)
        with patch.object(guide, 'DEFAULT_CONFIG', self.path):
            self.assertEqual(guide.execute(args)['appliedRevision'], 2)
            self.assertEqual(guide.Local(args.port).status()['automationProvider'], key)
            self.assertEqual(len(self.server.calls), 3)
