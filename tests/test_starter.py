"""仅在临时目录中验证初始状态、增量配置和真实本机工具链路。"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import guide
from events.impl.chat import CHAT_SOURCE, CHAT_SUBSCRIPTION, OWNER_MESSAGE
from http.client import HTTPConnection
from configuration import ConfigStore, initial_config, validate_config, ConfigurationConflict
from events import adapters
from events.runtime import EventRuntime
from integrations.dingtalk_streams import DingTalkStreams
from integrations.external import exposed
from sessions.agents import AgentTasks, AgentSession
from sessions.codex import CodexSession
from sessions.dispatch import invoke
from web.server import make_server
from web.workspace import workspace


def example(name='minutes'):
    return json.loads((guide.ROOT / 'examples' / (name + '.json')).read_text('utf-8'))


class PlanTests(unittest.TestCase):
    def test_all_examples_are_offline_and_additive(self):
        base = initial_config()
        paths = sorted((guide.ROOT / 'examples').glob('*.json'))
        self.assertTrue(paths)
        for path in paths:
            before = deepcopy(base)
            plan = example(path.stem)
            doc = guide.prepare(base, plan)
            self.assertEqual(base, before)
            self.assertEqual([s['id'] for s in doc['subscriptions']],
                             [s['id'] for s in before['subscriptions'] + plan['subscriptions']])
            self.assertEqual(doc, guide.prepare(doc, plan))
            result = guide.inspect_plan(doc, plan)
            self.assertEqual(len(result['samples']), len(plan['samples']))
            base = doc
        self.assertFalse(base['secretary']['enabled'])

    def test_bad_samples_and_missing_tools(self):
        for issue in ['missing', 'mismatch', 'no-negative', 'no-positive', 'conflict']:
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                plan = example()
                if issue == 'missing':
                    plan.pop('local')
                if issue == 'mismatch':
                    plan['samples'][0]['hits'] = []
                if issue == 'no-negative':
                    plan['samples'].pop(1)
                if issue == 'no-positive':
                    plan['samples'].pop(0)
                if issue == 'conflict':
                    plan['subscriptions'].append(dict(plan['subscriptions'][0], id='other', delivery='ask'))
                    plan['samples'][0]['hits'].append('other')
                guide.inspect_plan(guide.prepare(initial_config(), plan), plan)

    def test_conflicting_id_and_repeated_key(self):
        plan = example()
        base = guide.prepare(initial_config(), plan)
        for part in ('sources', 'subscriptions'):
            changed = deepcopy(plan)
            changed[part][0]['name'] = 'different'
            with self.assertRaises(ValueError):
                guide.prepare(base, changed)
        with self.assertRaises(ValueError):
            json.loads('{"k":1,"k":2}', object_pairs_hook=guide.unique_objects)
        with self.assertRaises(ValueError):
            guide.prepare(base, dict(plan, secret='not-a-field'))

    def test_no_collection_without_subscription(self):
        self.assertTrue(adapters.sources['timer'].subscription_required)
        self.assertTrue(adapters.sources['gitlab'].subscription_required)
        doc = initial_config()
        doc['dingtalk']['accounts'].append(dict(id='a', profile='test:local', name='Test'))
        doc['sources'].append(dict(id='s', kind='dingtalk', name='sample',
                                   config=dict(accountId='a', conversations=[dict(id='g', type='group', name='Group')])))
        validate_config(doc)
        streams = DingTalkStreams()
        with patch('integrations.dingtalk_streams.DingTalkStream.start') as start:
            streams.apply(doc, None)
            start.assert_not_called()
        self.assertEqual(streams.snapshot()['s']['state'], 'paused')

    def test_timer_and_mock_pipeline(self):
        source = example('weekly')['sources'][0]
        now = datetime(2030, 1, 4, 8, 30, 15, tzinfo=timezone.utc)
        event, = adapters.timer(source, None, now)
        self.assertEqual(event.data['slot'], '2030-01-04T16:30:00+08:00')
        self.assertFalse(list(adapters.timer(source, now.timestamp(), now)))
        self.assertFalse(list(adapters.timer(source, None, now.replace(minute=31))))
        pipeline = example('pipeline')
        response = SimpleNamespace(status_code=200, headers={}, json=lambda: [
            dict(status='failed', id=42, web_url='https://example.invalid/job', updated_at=now.isoformat())])
        with patch.dict(os.environ, {'DEMO_GITLAB_READ_TOKEN': 'stub'}), patch('httpx.get', return_value=response):
            job, = adapters.gitlab(pipeline['sources'][0], None, now)
        self.assertEqual(job.type, 'gitlab.pipeline')
        self.assertEqual(job.data['state'], 'failed')
        self.assertEqual(job.data['number'], '42')

    def test_restricted_event_cannot_enable_external_tool(self):
        for field, value in [('delivery', 'ask'), ('tools', ['ext_unknown_reader'])]:
            plan = example()
            plan['subscriptions'][1][field] = value
            with self.assertRaises(ValueError):
                guide.prepare(initial_config(), plan)


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.store = ConfigStore(self.directory / 'config.json')
        self.session = CodexSession(self.store, self.directory)
        # 普通工作台测试不读取真实账号。接入与授权在 test_first_use 单独覆盖。
        account = patch.object(self.session.first_use, '_account', return_value='chatgpt')
        self.account = account.start()
        self.addCleanup(account.stop)
        self.agents = AgentTasks(self.store, self.directory)
        self.agents.secretary = self.session
        self.runtime = EventRuntime(self.store, self.session.enqueue)
        self.server = make_server(self.store, self.runtime, 0, self.session, self.agents, 'test-bridge')
        self.session.agent_bridge = dict(url=f'http://127.0.0.1:{self.server.server_port}/api/agent-tools/call',
                                         token='test-bridge')
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def owner(self, **values):
        data = dict(op='ownerMessage', text='帮我整理一下', requestKey='chat-test-01',
                    threadId=None, revision=1, enable=True)
        if values.get('enable',True):
            data['connection']='chatgpt'
        return workspace({**data, **values}, self.store, self.session, self.agents, None)

    def running(self, ident):
        # 此夹具模拟原生进程已接受这一轮，复用真实收件逻辑，不能只改任务状态。
        expected = self.session.meta('connection:' + ident)
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE status='running'")
            self.assertEqual(db.execute("UPDATE jobs SET status='running' WHERE id=?", (ident,)).rowcount, 1)
            self.session.connection_accepted(db, expected)

    def manual(self, text='会议纪要示例'):
        return workspace(dict(op='manualRequest', sourceId='notes', text=text, requestKey='example-key'),
                         self.store, self.session, self.agents, None)


class WorkspaceTests(WorkspaceCase):
    def test_cancelled_poll_never_attempts_a_second_response(self):
        from unittest.mock import Mock
        handler = self.server.RequestHandlerClass
        for failure in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            for during_headers in (True, False):
                req = handler.__new__(handler)
                req.server = self.server
                req.path = '/api/config'
                req.request_version = 'HTTP/1.1'
                req.requestline = 'GET /api/config HTTP/1.1'
                req.headers = {'Host': f'127.0.0.1:{self.server.server_port}'}
                req.wfile = Mock()
                req.wfile.write.side_effect = [failure()] if during_headers else [None, failure()]
                req.do_GET()
                self.assertTrue(req.close_connection)
                self.assertEqual(req.wfile.write.call_count, 1 if during_headers else 2)

    def test_fresh_and_restart(self):
        doc = self.store.read()
        self.assertEqual(doc, initial_config())
        self.assertEqual(doc['subscriptions'], [CHAT_SUBSCRIPTION])
        self.assertFalse(doc['agentTools'] or doc['dingtalk']['accounts'])
        self.assertEqual([s['kind'] for s in doc['sources']], ['agent-tools', 'inbox', 'owner-chat'])
        self.assertEqual([t['name'] for t, _ in exposed(doc)], CHAT_SUBSCRIPTION['tools'])
        self.assertFalse(doc['extensions']['local'] or doc['extensions']['mcp'])
        self.assertFalse(doc['secretary']['enabled'])
        self.assertEqual(doc['secretary']['availableTools'], ['get_event_definition'])
        self.assertEqual(doc['secretary']['sandbox'], 'read-only')
        self.assertEqual(doc['secretary']['approvalsReviewer'], 'user')
        self.assertFalse(self.session.thread_id or self.session.snapshot()['jobs'] or self.agents.list())
        self.assertEqual(self.store.mailbox.listing()['unread'], 0)
        self.assertEqual(ConfigStore(self.store.path).read(), doc)
        self.store.save(guide.prepare(doc, example()))
        with self.assertRaises(ConfigurationConflict):
            self.store.save(doc)
        self.assertEqual(ConfigStore(self.store.path).read()['revision'], 2)

    def test_legacy_upgrade_is_single_and_additive(self):
        previous = guide.prepare(initial_config(), example())
        previous['sources'].remove(CHAT_SOURCE)
        previous['subscriptions'].remove(CHAT_SUBSCRIPTION)
        path = self.directory / 'previous.json'
        path.write_text(json.dumps(previous), 'utf-8')
        store = ConfigStore(path)
        updated = store.read()
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(store.journal.revision(1), previous)
        self.assertFalse(updated['secretary']['enabled'])
        self.assertEqual(updated['subscriptions'][:-1], previous['subscriptions'])
        self.assertEqual(updated['subscriptions'][-1], CHAT_SUBSCRIPTION)
        self.assertEqual(ConfigStore(path).read(), updated)
        for update in (dict(enabled=False), dict(delivery='ask'), dict(tools=['send_inbox_message'])):
            bad = deepcopy(updated)
            bad['subscriptions'][-1].update(update)
            with self.assertRaises(ValueError):
                store.save(bad)
        updated['subscriptions'].append(dict(CHAT_SUBSCRIPTION, id='unexpected'))
        with self.assertRaises(ValueError):
            store.save(updated)

    @patch('sessions.codex.codex_command')
    def test_chat_only_local_origin_can_submit(self, command):
        port = self.server.server_port
        headers = {'Content-Type':'application/json', 'X-Event-Config':'1',
                   'Origin':f'http://127.0.0.1:{port}', 'Sec-Fetch-Site':'same-origin'}
        data = dict(op='ownerMessage', text='只回到本页', threadId=None, revision=1,
                    requestKey='origin-test', enable=True, connection='chatgpt')
        for patch_headers in ({'Authorization':'Bearer mock'}, {'Origin':'http://elsewhere.invalid'},
                              {'Sec-Fetch-Site':'cross-site'}, {'Sec-Fetch-Site':''}, {}):
            client = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                client.request('POST', '/api/workspace', json.dumps(data), headers | patch_headers)
                response = client.getresponse()
                self.assertEqual(response.status, 403 if patch_headers else 200)
                result = json.loads(response.read())
                if patch_headers:
                    self.assertEqual(self.store.read()['revision'], 1)
                else:
                    self.assertEqual(result['state'], 'queued')
            finally:
                client.close()
        command.assert_called_once()

    @patch('sessions.codex.codex_command')
    def test_chat_internal_idempotent_and_uses_current_thread(self, command):
        self.store.save(guide.prepare(self.store.read(), example()))
        with self.assertRaisesRegex(ValueError, '积压'):
            self.owner(revision=2)
        doc = self.store.read()
        doc['secretary']['enabled'] = True
        self.store.save(doc)
        self.session.thread_id = 'current'
        send = dict(threadId='current', revision=3, enable=False)
        first = self.owner(**send)
        self.assertEqual(first['matches'], [CHAT_SUBSCRIPTION['id']])
        self.assertEqual(first, self.owner(**send))
        with self.assertRaisesRegex(ValueError, '提交内容'):
            self.owner(**send, text='换掉内容')
        second = self.owner(**send, requestKey='chat-test-02')
        self.assertNotEqual(second['id'], first['id'])
        history = self.session.history()['items']
        self.assertEqual([i['event']['type'] for i in history], [OWNER_MESSAGE, OWNER_MESSAGE])
        self.assertEqual(history[0]['event']['data'], dict(text='帮我整理一下'))
        self.running(first['id'])
        def call(name, **args):
            return invoke(self.store, self.agents, self.session, None, 'secretary', name, args)
        rules = call('get_event_definition', type=OWNER_MESSAGE)
        self.assertEqual(rules['deliveryPolicy'], 'internal')
        self.assertEqual([s['id'] for s in rules['subscriptions']], [CHAT_SUBSCRIPTION['id']])
        titles = [r['title'] for r in rules['handlingRules']]
        self.assertIn('本人对话', titles)
        self.assertIn('配置向导', titles)
        self.assertEqual(rules['subscriptions'][0]['tools'], ['inspect_setup','propose_setup'])
        for name in ('send_inbox_message', 'reply_dingtalk_message', 'get_agent_result'):
            with self.assertRaises(PermissionError):
                call(name)
        self.assertEqual(self.store.mailbox.listing()['unread'], 0)

    @patch('sessions.codex.codex_command')
    def test_chat_resend_after_lost_activation_response(self, command):
        result = self.owner()
        self.assertEqual(result['revision'], 2)
        self.assertTrue(result['enabled'])
        self.session.thread_id = 'new-thread'
        self.assertEqual(self.owner(), result)
        doc = self.store.read()
        doc['secretary']['enabled'] = False
        self.store.save(doc)
        retried = self.owner()
        self.assertEqual(retried['id'], result['id'])
        self.assertFalse(retried['enabled'])
        with self.assertRaisesRegex(ValueError, '积压'):
            self.owner(revision=3, threadId='new-thread', requestKey='chat-test-02')
        self.assertEqual(self.session.snapshot()['counts'], {'pending': 1})
        command.assert_called_once()

    @patch('sessions.codex.codex_command', side_effect=RuntimeError('未找到本机 Codex CLI'))
    def test_chat_rejects_invalid_requests_without_effect(self, command):
        for args in [dict(text='  '),dict(text='x'*8001),dict(text=None),dict(requestKey='x'),
                     dict(enable=False),dict(enable='yes'),dict(revision=True),dict(revision=3),
                     dict(threadId='old'),dict(sourceId='any'),dict(delivery='origin')]:
            with self.subTest(args=list(args)), self.assertRaises(ValueError):
                self.owner(**args)
        self.session.rebuild_state = {'state':'pending'}
        with self.assertRaises(ConfigurationConflict):
            self.owner()
        command.assert_not_called()
        self.session.rebuild_state = {'state':'idle'}
        with self.assertRaisesRegex(RuntimeError,'Codex CLI'):
            self.owner()
        self.assertEqual(self.store.read(), initial_config())
        self.assertFalse(self.session.history()['items'])
        with self.store.journal.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM inbox').fetchone()[0], 0)

    def test_live_preview_apply_pause_and_wrong_instance(self):
        port = self.server.server_port
        with patch.object(guide, 'DEFAULT_CONFIG', self.directory / 'elsewhere'):
            with self.assertRaises(ValueError):
                guide.Local(port)
        stop = threading.Event()
        worker = threading.Thread(target=self.runtime.run, args=(stop,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 4)
        self.addCleanup(stop.set)
        args = SimpleNamespace(port=port, revision=1, action='check', plan=guide.ROOT / 'examples/minutes.json',
                               start_secretary=False, activate=True, ids=['notes-check','notes-feedback'])
        with patch.object(guide, 'DEFAULT_CONFIG', self.store.path), patch('sessions.codex.codex_command'):
            self.assertEqual(guide.execute(args)['mode'], 'live-preview')
            self.assertEqual(self.store.read(), initial_config())
            args.action = 'apply'
            with self.assertRaises(ValueError):
                guide.execute(args)
            args.start_secretary = True
            self.assertEqual(guide.execute(args)['appliedRevision'], 2)
            with self.assertRaises(ValueError):
                guide.execute(args)
            args.revision = 2
            self.assertFalse(guide.execute(args)['changed'])
            args.action = 'pause'
            self.assertEqual(guide.execute(args)['appliedRevision'], 3)
            args.action = 'inspect'
            self.assertEqual([s['id'] for s in guide.execute(args)['subscriptions'] if s['enabled']],
                             [CHAT_SUBSCRIPTION['id']])
            args.action, args.revision = 'apply', 3
            self.assertEqual(guide.execute(args)['appliedRevision'], 4)

    def test_unmatched_is_not_enqueued(self):
        doc = guide.prepare(initial_config(), example())
        next(s for s in doc['subscriptions'] if s['id'] == 'notes-check')['enabled'] = False
        self.store.save(doc)
        self.assertEqual(self.manual()['state'], 'unmatched')
        self.assertFalse(self.session.snapshot()['jobs'])

    def test_mcp_round_trip_and_revocation(self):
        self.store.save(guide.prepare(initial_config(), example()))
        ticket = self.manual()
        self.assertEqual(ticket['state'], 'queued')
        self.assertEqual(self.manual(), ticket)
        self.assertEqual(self.session.snapshot()['counts'], {'pending': 1})
        with self.assertRaises(ValueError):
            self.manual('same key, changed text')
        self.running(ticket['id'])
        cfg = self.session.thread_params(self.session.settings())['config']['mcp_servers']['secretary_events']

        def call(name, **data):
            request = dict(id=1, method='tools/call', params=dict(name=name, arguments=data))
            proc = subprocess.run([cfg['command'], *cfg['args']], capture_output=True, timeout=15, check=True,
                                  input=(json.dumps(request) + '\n').encode(),
                                  env={**os.environ, **cfg['env'], 'NO_PROXY': '127.0.0.1,localhost'})
            result = json.loads(proc.stdout)['result']
            self.assertFalse(result['isError'], result)
            return json.loads(result['content'][0]['text'])

        rules = call('get_event_definition', type='manual.request')
        self.assertEqual(rules['subscriptions'][0]['id'], 'notes-check')
        args = dict(kind='action', title='请核对会议纪要', purpose='minutes', requestKey=ticket['id'],
                    caseKey=ticket['id'], body='周五演示', choices=['无误','需修改'])
        message = call('send_inbox_message', **args)
        self.assertEqual(message['status'], 'sent')
        self.assertEqual(call('send_inbox_message', **args)['status'], 'existing')
        feedback = self.store.mailbox.submit(dict(id=message['messageId'], requestKey='feedback', choice='无误'),
                                             self.session.enqueue)
        self.assertEqual(feedback['delivery'], 'queued')
        self.running(feedback['eventId'])
        rules = call('get_event_definition', type='inbox.responded')
        self.assertEqual([s['id'] for s in rules['subscriptions']], ['notes-feedback'])
        update = dict(requestKey=feedback['responseId'], body='已核对', state='done')
        self.assertEqual(call('send_inbox_message', **update)['status'], 'done')
        self.assertEqual(self.store.mailbox.detail(message['messageId'])['state'], 'done')
        doc = self.store.read()
        next(s for s in doc['subscriptions'] if s['id'] == 'notes-feedback')['enabled'] = False
        self.store.save(doc)
        with self.assertRaises(PermissionError):
            invoke(self.store, self.agents, self.session, None, 'secretary', 'send_inbox_message', update)

    @patch.object(AgentSession, 'start')
    def test_authorized_agent_is_runnable_and_only_reports_to_caller(self, start):
        plan = example()
        plan['agentTools'] = [dict(id='toolA', name='summarize', displayName='整理',
                                  enabled=True, description='整理给定文字', subscriptionOnly=True)]
        plan['availableTools'] = ['toolA']
        plan['subscriptions'][0]['tools'].append('summarize')
        doc = guide.prepare(initial_config(), plan)
        doc['secretary']['enabled'] = True
        doc['subscriptions'].append(dict(id='returns', enabled=True, delivery='internal',
            match={'sourceId':'agent-tools', 'type':'agent.report', 'data.tool':'summarize'}))
        self.store.save(doc)
        self.session.thread_id = 'parent'
        args = dict(callerTaskId='secretary', callerThreadId='parent', message='整理文字', requestKey='once')
        with self.assertRaises(PermissionError):
            self.agents.call('summarize', args)
        self.running(self.manual()['id'])
        task = self.agents.call('summarize', args)
        self.assertEqual(self.agents.call('summarize', args)['taskId'], task['taskId'])
        start.assert_called_once()
        child = self.agents.sessions[task['taskId']]
        self.assertTrue(child.settings()['enabled'])
        self.assertEqual(child.settings()['sandbox'], 'read-only')
        child.thread_id = 'child'
        with child.db() as db:
            db.execute("UPDATE jobs SET status='running'")
        with self.assertRaises(ValueError):
            self.agents.report_to_caller(task['taskId'], 'another', 'ok', 'answer')
        answer = self.agents.report_to_caller(task['taskId'], 'parent', 'ok', 'answer')
        self.assertEqual(answer['status'], 'queued')
        self.assertEqual(answer['matchedSubscriptions'], ['returns'])
        self.assertEqual(self.session.snapshot()['counts'].get('pending'), 1)
