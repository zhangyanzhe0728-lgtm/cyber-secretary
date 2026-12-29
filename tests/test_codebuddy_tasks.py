"""仅以合成输入验证本地工具助手。真实官方 CLI 路径另见 probe_codebuddy.py。"""
from contextlib import ExitStack
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import guide
from configuration import ConfigurationConflict
from events import adapters
from sessions import task_lifecycle
from sessions.agent_cli import Cancelled, ConnectionIssue
from sessions.codebuddy import CodeBuddy, PREFIX, ToolExchange
from sessions.text_session import TextSession
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from events.adapters import make_event

try:
    from .probe_codebuddy import Workspace, delegation, lock_held
except ImportError:
    from probe_codebuddy import Workspace, delegation, lock_held


def until(read):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = read()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError('等待本机合成任务超时')


def call(turn, name, **args):
    assert turn.confirm(name, args), name
    return turn.invoke(name, args)


class Tasks(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.path = Path(stack.enter_context(TemporaryDirectory())) / '工作台' / 'config.json'
        self.history, self.errors = [], []
        self.action = lambda turn, event: '已按当前规则处理。'
        stack.enter_context(patch('sessions.codex.codex_command', side_effect=RuntimeError('未安装')))
        self.launch = stack.enter_context(patch('sessions.codex._launch', side_effect=AssertionError('不可启动')))
        stack.enter_context(patch.object(CodeBuddy, 'installed', return_value=True))
        stack.enter_context(patch.object(CodeBuddy, 'check_access', return_value=None))
        stack.enter_context(patch.object(CodeBuddy, 'run_turn', self.execute))
        self.session = ExitStack()
        stack.callback(self.session.close)
        self.open()

    def open(self):
        self.app = Workspace(self.session, self.path)
        self.hub, self.chat, self.cfg = self.app.hub, self.app.chat, self.app.config
        self.assertEqual(self.hub.key, 'codebuddy')
        self.app.click(op='connections', action='select', provider='codebuddy', selection=self.hub.selection)

    def tearDown(self):
        self.launch.assert_not_called()
        self.assertFalse(self.errors, self.errors)

    def execute(self, prompt, submitted, cancel, timeout, tools):
        try:
            body = json.loads(prompt)
            self.history.append(body)
            event = body['event']
            if event['data'].get('text') == '未登录':
                raise ConnectionIssue('login')
            submitted()
            if event['data'].get('text') == '已提交后中断':
                raise ConnectionIssue('protocol')
            if body['role'] == 'secretary':
                self.assertFalse(tools.confirm('get_event_definition', {'type': 'other'}))
                self.assertFalse(tools.confirm('inspect_setup', {}))
                call(tools, 'get_event_definition', type=event['type'])
            return self.action(tools, event)
        except ConnectionIssue:
            raise
        except Exception as exc:
            self.errors.append(repr(exc))
            raise

    def row(self, ident, expected='completed'):
        def read():
            return next((r for r in self.chat.history()['items'] if r['id'] == ident
                         and r['status'] not in ('pending', 'running')), None)
        row = until(read)
        self.assertEqual(row['status'], expected, (row, self.errors))
        return row

    def draft(self):
        def configure(turn, event):
            self.assertEqual(set(turn.tools), {'get_event_definition', 'inspect_setup', 'propose_setup'})
            state = call(turn, 'inspect_setup', example='weekly')
            outcome = call(turn, 'propose_setup', mode='create', plan=state['example'],
                           baseRevision=state['baseRevision'])
            self.assertEqual(outcome['status'], 'awaiting_confirmation')
            return '请核对试配。'

        self.action = configure
        self.row(self.app.submit('fixture-setup', '每周五提醒我写周报'))
        self.assertEqual(len(self.cfg.read()['subscriptions']), 1)
        self.assertIs(self.hub.processor(), self.chat)
        return self.hub.snapshot()['setupReview']

    def timer(self, manual=False):
        review = self.draft()
        if manual:
            args = dict(op='setupDecision', threadId=self.chat.thread_id, id=review['id'])
            self.app.click(action='askInbox', **args)
            changed = self.hub.snapshot()['setupReview']
            self.assertNotEqual(changed['id'], review['id'])
            self.assertEqual(len(self.cfg.read()['subscriptions']), 1)
            with self.assertRaises((ValueError, ConfigurationConflict)):
                self.cfg.setup.decide(self.chat, dict(args, action='apply'))
        doc = self.app.confirm()
        schedule = doc['sources'][-1]
        event, = adapters.timer(schedule, None, datetime(2030, 1, 4, 8, 30, 15, tzinfo=timezone.utc))
        self.assertEqual(doc['subscriptions'][-1]['autoTools'], [] if manual else ['send_inbox_message'])
        args = dict(requestKey=event.id, kind='notice', purpose='weekly', caseKey=event.data['slot'],
                    title='周报', body='请写周报')
        return doc, event, args

    def test_reenabling_legacy_processor_through_other_chat_preserves_automatic_owner(self):
        enabled = self.cfg.read()
        enabled['secretary']['enabled'] = True
        disabled = self.cfg.save(enabled)
        disabled['secretary']['enabled'] = False
        self.cfg.save(disabled)
        self.session.close()
        self.open()
        self.assertFalse(self.hub.snapshot()['conversation']['initialProcessor'])
        self.row(self.app.submit('fixture-legacy', '重新启用'))
        self.assertIs(self.hub.processor(), self.app.main)
        self.assertEqual(self.cfg.read()['automationProvider'], 'codex')
        self.assertFalse(self.app.main.history()['items'])

    def test_paused_subscription_alone_preserves_legacy_processor(self):
        plan = json.loads((guide.ROOT/'examples/weekly.json').read_text('utf-8'))
        doc = guide.prepare(self.cfg.read(), plan)
        doc['subscriptions'][-1]['enabled'] = False
        self.cfg.save(doc)
        self.assertFalse(self.hub.snapshot()['conversation']['initialProcessor'])
        self.row(self.app.submit('fixture-paused', '启用对话'))
        self.assertIs(self.hub.processor(), self.app.main)

    def test_first_match_of_plan_without_tools_is_visible_in_both_status_views(self):
        def configure(turn, event):
            state = call(turn, 'inspect_setup', example='weekly')
            plan = state['example']
            del plan['local']
            sub = plan['subscriptions'][-1]
            del sub['tools']
            sub.pop('autoTools', None)
            sub['rules'][0]['rules'] = ['在秘书会话总结时间，无需其他动作。']
            call(turn, 'propose_setup', mode='create', plan=plan, baseRevision=state['baseRevision'])
            return '请核对时间。'

        self.action = configure
        self.row(self.app.submit('fixture-no-tool', '仅记录当次日期'))
        doc = self.app.confirm()
        self.assertNotIn('tools', doc['subscriptions'][-1])
        self.action = lambda *_: '日期已核对。'
        event, = adapters.timer(doc['sources'][-1], None, datetime(2030,1,4,8,30,15,tzinfo=timezone.utc))
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        self.row(event.id)
        with patch.object(guide, 'DEFAULT_CONFIG', self.path):
            client = guide.Local(self.app.server.server_port)
            for route in ('secretary/status', 'secretary/status?scope=conversation'):
                progress = client.request(route)['setupReview']['progress']
                self.assertIsNone(progress['letter'])
                self.assertEqual(progress['job'], 'completed')

    def test_cli_exit_dismisses_pending_permission_before_deadline(self):
        doc, event, args = self.timer(manual=True)
        def send(turn, event):
            self.exchange = ToolExchange(SimpleNamespace(stdout=BytesIO()), turn.cancel, turn)
            with self.assertRaises(PermissionError):
                turn.confirm('send_inbox_message', args)
            raise ConnectionIssue('protocol')
        self.action = send
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        question, = until(lambda: self.chat.snapshot()['requests'])
        self.exchange.start_reader().join(2)
        self.row(event.id, 'uncertain')
        self.assertFalse(self.chat.snapshot()['requests'])
        self.assertFalse(self.cfg.mailbox.listing()['unread'])
        with self.assertRaises(ValueError):
            self.chat.respond(question['id'], {'decision':'accept'})

    def test_approval_binds_one_call_to_exact_inputs_and_sender(self):
        doc, event, args = self.timer(manual=True)
        name = 'send_inbox_message'
        def send(turn, event):
            self.turn = turn
            self.assertTrue(turn.confirm(name, args))
            with self.assertRaises(PermissionError):
                turn.invoke(name, dict(args, body='不同内容'))
            self.assertEqual(turn.invoke(name, args)['status'], 'sent')
            with self.assertRaises(PermissionError):
                turn.invoke(name, args)
            return '发送成功'

        self.action = send
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        question, = until(lambda: self.chat.snapshot()['requests'])
        self.assertFalse(self.cfg.mailbox.listing()['unread'])
        summary = self.app.click(op='inbox', action='list')
        self.assertEqual(summary['pending'], 1)
        item, = summary['items']
        self.assertEqual((item['reason'], item['target']['provider']), ('authorize', self.chat.provider))
        self.assertNotIn(question['id'], json.dumps(item))
        self.assertFalse(self.cfg.mailbox.listing()['total'])
        response = dict(threadId=self.chat.thread_id, turnId=self.chat.turn_id, tool=name, decision='accept')
        for change in (dict(threadId='other'), dict(turnId='next'), dict(tool='x'), dict(decision='always')):
            with self.assertRaises(ValueError):
                self.chat.respond(question['id'], dict(response, **change))
        self.chat.respond(question['id'], response)
        self.row(event.id)
        self.assertEqual(self.app.click(op='inbox', action='counts')['pending'], 0)
        self.assertEqual(self.history[-1]['history'], [])
        self.assertEqual(self.cfg.mailbox.listing()['unread'], 1)
        self.assertNotIn(self.turn.token, self.app.agents.turn_bridges)
        with self.assertRaises(PermissionError):
            self.turn.invoke(name, args)
        with self.assertRaises(ValueError):
            self.chat.respond(question['id'], response)
        self.assertFalse(self.app.main.history()['items'])

    def test_revoked_request_can_only_be_declined(self):
        doc, event, args = self.timer(manual=True)
        def send(turn, event):
            self.assertFalse(turn.confirm('send_inbox_message', args))
            return '未授权'
        self.action = send
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        question, = until(lambda: self.chat.snapshot()['requests'])
        self.assertEqual(self.app.click(op='inbox', action='counts')['pending'], 1)
        doc['subscriptions'][-1]['enabled'] = False
        self.cfg.save(doc)
        data = self.app.click(op='inbox', action='list')
        self.assertEqual(data['pending'], 0)
        item, = data['items']
        self.assertEqual((item['section'], item['reason']), ('following', 'revoked'))
        response = dict(threadId=self.chat.thread_id, turnId=self.chat.turn_id,
                        tool='send_inbox_message', decision='accept')
        old = dict(id=question['id'], response=response, selection=self.hub.selection)
        with self.assertRaisesRegex(AssertionError, '403'):
            self.app.post('secretary/respond', old)
        self.assertEqual(self.chat.snapshot()['requests'][0]['id'], question['id'])
        response['decision'] = 'decline'
        self.app.post('secretary/respond', old)
        self.assertEqual(self.row(event.id)['timeline'][1]['status'], 'declined')
        self.assertEqual(self.cfg.mailbox.listing()['total'], 0)

    def test_other_subscription_cannot_approve_a_request_for_a_revoked_subscription(self):
        doc, event, args = self.timer(manual=True)
        args['subscriptionId'] = doc['subscriptions'][-1]['id']
        doc['subscriptions'].append(dict(doc['subscriptions'][-1], id='also', name='另一条规则'))
        doc = self.cfg.save(doc)
        def send(turn, event):
            self.assertFalse(turn.confirm('send_inbox_message', args))
            return '未授权'
        self.action = send
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        question, = until(lambda: self.chat.snapshot()['requests'])
        self.assertEqual(self.app.click(op='inbox', action='counts')['pending'], 1)
        doc['subscriptions'][-2]['enabled'] = False
        self.cfg.save(doc)
        self.assertEqual(self.app.click(op='inbox', action='counts')['pending'], 0)
        response = dict(threadId=self.chat.thread_id, turnId=self.chat.turn_id,
                        tool='send_inbox_message', decision='accept')
        old = dict(id=question['id'], response=response, selection=self.hub.selection)
        with self.assertRaisesRegex(AssertionError, '403'):
            self.app.post('secretary/respond', old)
        response['decision'] = 'decline'
        self.app.post('secretary/respond', old)
        self.assertEqual(self.row(event.id)['timeline'][1]['status'], 'declined')
        self.assertFalse(self.cfg.mailbox.listing()['total'])

    def test_declined_operation_and_no_agent_on_replay(self):
        doc, event, args = self.timer(manual=True)
        def send(turn, event):
            self.assertFalse(turn.confirm('send_inbox_message', args))
            with self.assertRaises(PermissionError):
                turn.invoke('send_inbox_message', args)
            return '本次未发送。'
        self.action = send
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        pending, = until(lambda: self.chat.snapshot()['requests'])
        self.chat.respond(pending['id'], dict(threadId=self.chat.thread_id, turnId=self.chat.turn_id,
                                             tool='send_inbox_message', decision='decline'))
        self.assertEqual(self.row(event.id)['timeline'][1]['status'], 'declined')
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        self.assertEqual(self.app.click(op='deliveryCheck',id=event.id)['result'], 'declined')
        self.assertFalse(self.cfg.mailbox.listing()['unread'])
        self.assertEqual(len(self.chat.history()['items']), 2)

    def test_revoking_auto_grant_between_check_and_call_is_effective(self):
        doc, event, args = self.timer()
        def revoke(turn, event):
            name = 'send_inbox_message'
            self.assertTrue(turn.automatic(name))
            self.assertTrue(turn.confirm(name, args))
            after = self.cfg.read()
            after['subscriptions'][-1]['autoTools'] = []
            self.cfg.save(after)
            with self.assertRaises(PermissionError):
                turn.invoke(name, args)
            return '授权有变化，未发送。'
        self.action = revoke
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        self.assertEqual(self.row(event.id)['timeline'][1]['status'], 'failed')
        self.assertFalse(self.cfg.mailbox.listing()['unread'])

    def test_switch_changes_only_new_events_even_after_restart(self):
        doc, event, _ = self.timer()
        doc['secretary']['enabled'] = False
        doc = self.cfg.save(doc)
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        self.assertIs(self.hub.for_job(event.id), self.chat)
        doc['automationProvider'] = 'codex'
        doc = self.cfg.save(doc)
        self.session.close()
        self.open()
        self.assertIs(self.hub.processor(), self.app.main)
        self.cfg.journal.route(doc, event, self.app.main.enqueue)
        self.assertIs(self.hub.for_job(event.id), self.chat)
        self.assertEqual(self.chat.history()['items'][-1]['status'], 'pending')
        schedule = doc['sources'][-1]
        newer, = adapters.timer(schedule, None, datetime(2030, 1, 11, 8, 30, 15, tzinfo=timezone.utc))
        self.cfg.journal.route(doc, newer, self.app.main.enqueue)
        self.assertIs(self.hub.for_job(newer.id), self.app.main)
        self.assertEqual(self.hub.backlog()['pending'], 2)

    def test_command_line_setup_can_start_with_only_the_connected_tool_assistant(self):
        self.session.close()
        # 从未打开页面、未显式选择过聊天助手的新工作台。
        self.path = self.path.parent/'仅命令行'/'config.json'
        self.app = Workspace(self.session, self.path)
        self.hub, self.chat = self.app.hub, self.app.chat
        self.assertEqual(self.chat.first_use.handle({'action':'status'})['phase'], 'idle')
        stop = threading.Event()
        worker = threading.Thread(target=self.app.runtime.run, args=(stop,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(stop.set)
        args = SimpleNamespace(port=self.app.server.server_port, revision=1, action='apply',
                               plan=guide.ROOT/'examples/minutes.json', start_secretary=True,
                               activate=True, assistant='codebuddy')
        with patch.object(guide, 'DEFAULT_CONFIG', self.path):
            self.assertEqual(guide.execute(args)['appliedRevision'], 2)
            self.assertIs(self.hub.processor(), self.chat)
            self.assertEqual(guide.Local(args.port).status()['automationProvider'], 'codebuddy')
            args.revision, args.assistant = 2, 'codex'
            with self.assertRaises(ValueError):
                guide.execute(args)
            self.assertIs(self.hub.processor(), self.chat)
        self.assertFalse(self.app.main.meta('ownerSelection'))
        self.session.close()
        self.open()
        self.assertEqual(self.hub.snapshot()['conversation']['provider'], 'codebuddy')
        self.assertIs(self.hub.processor(), self.chat)

    def test_two_subscriptions_require_separate_inbox_decisions(self):
        def configure(turn, event):
            state = call(turn, 'inspect_setup', example='minutes')
            call(turn, 'propose_setup', mode='create', plan=state['example'], baseRevision=state['baseRevision'])
            return '请确认。'
        self.action = configure
        self.row(self.app.submit('fixture-multi', '纪要核对'))
        review = self.hub.snapshot()['setupReview']
        choice = dict(op='setupDecision', threadId=self.chat.thread_id, action='askInbox', id=review['id'])
        for wrong in ({}, {'subscriptionId':'other'}):
            with self.assertRaises(ValueError):
                self.cfg.setup.decide(self.chat, dict(choice, **wrong))
        self.app.click(**choice, subscriptionId='notes-feedback')
        self.assertEqual(len(self.cfg.read()['subscriptions']), 1)
        doc = self.app.confirm()
        self.assertEqual(doc['subscriptions'][-1]['autoTools'], [])
        self.assertEqual(doc['subscriptions'][-2]['autoTools'], ['send_inbox_message'])

    def test_login_loss_and_unknown_result_are_distinct(self):
        failed = self.row(self.app.submit('fixture-expired', '未登录'), 'failed')
        issue, = self.hub.snapshot()['disconnected']
        self.assertEqual((issue['id'], issue['phase']), ('codebuddy', 'login'))
        access = self.chat.first_use
        generation = access.generation
        self.assertEqual(access.check_now()['phase'], 'ready')
        access.connection_lost(generation, 'login')
        self.assertFalse(self.hub.snapshot()['disconnected'])
        self.chat.resolve_job(failed['id'], 'skip', failed['turn_id'], 'failed')
        lost = self.row(self.app.submit('fixture-uncertain', '已提交后中断'), 'uncertain')
        self.session.close()
        self.open()
        self.assertEqual(len(self.history), 2)
        with self.assertRaises(ValueError):
            self.chat.resolve_job(lost['id'], 'retry', lost['turn_id'], 'uncertain')
        self.chat.resolve_job(lost['id'], 'skip', lost['turn_id'], 'uncertain')
        self.row(self.app.submit('fixture-ok', '新消息'))
        self.assertEqual(self.history[-1]['history'], [])

    def delegate(self):
        def respond(turn, event):
            if event['type'] == 'owner.message':
                return '收到'
            body = dict(role=turn.caller, event=event)
            step = self.next_call(body, 0 if body['role'] != 'secretary' else 1, [])
            if step:
                name, args = step
                call(turn, name, **args)
            return '等待补材料'

        self.action = respond
        self.row(self.app.submit('fixture-delegate', '核对会议材料'))
        return delegation(self.app, self)

    def test_failed_task_cannot_restart_after_a_later_message_in_the_same_cycle(self):
        task = self.delegate()['taskId']
        child = self.app.agents.sessions[task]
        report = self.history[-1]['event']
        with patch.object(CodeBuddy, 'run_turn', side_effect=ConnectionIssue('launch')):
            self.app.click(op='continueReport', id=report['id'], message='继续核实')
            until(lambda: self.app.agents.list()[0]['status']=='failed')
        first, = self.app.agents.list()
        old = {k:first[k] for k in ('taskId','jobId','status','turnId','queueVersion','cycle')}
        def send(turn, event):
            if turn.caller=='secretary':
                self.chat.agents.call('send_agent_message', dict(taskId=task, requestKey='new', message='新材料'))
            return '已完成新一轮'
        self.action = send
        receipt = self.app.click(op='manualRequest', sourceId='inspect-notes', requestKey='new-request', text='新增材料')
        self.row(receipt['id'])
        until(lambda: self.app.agents.list()[0]['status']=='completed')
        current, = self.app.agents.list()
        self.assertNotEqual(first['jobId'], current['jobId'])
        self.assertEqual(first['cycle'], current['cycle'])
        with self.assertRaisesRegex(AssertionError, '400'):
            self.app.post('agent-tasks/resolve', dict(old, action='retry', selection=self.hub.selection))
        binding = {k:current[k] for k in task_lifecycle.KEYS}
        self.app.click(op='confirmTask', **binding)
        self.assertFalse(lock_held(child.path))
        self.app.click(op='reopenTask', **binding)
        with child.db() as db:
            self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?',(first['jobId'],)).fetchone()[0], 'failed')
        self.assertTrue(lock_held(child.path))

    def test_old_delegated_task_controls_cannot_target_a_new_attempt(self):
        task = self.delegate()['taskId']
        child = self.app.agents.sessions[task]
        report = self.history[-1]['event']
        self.assertEqual(report['type'], 'agent.report')
        paused, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def execute(prompt, before_send, cancel, timeout, tools):
            if not paused.is_set():
                paused.set()
                raise ConnectionIssue('launch')
            before_send()
            release.wait(6)
            raise ConnectionIssue('protocol')
        def status(expected):
            def read():
                state = self.app.agents.snapshot(self.app.agents.task(task))
                return state if state['status']==expected else None
            return until(read)
        def resolve(item, action):
            body = {k:item[k] for k in ('taskId','jobId','status','turnId','queueVersion')}
            return self.app.post('agent-tasks/resolve', dict(body, action=action, cycle=item['cycle'],
                                                            selection=self.hub.selection))

        def attention():
            rows = self.app.click(op='inbox', action='list')['items']
            return [m for m in rows if m.get('target', {}).get('task')==task]

        with patch.object(CodeBuddy, 'run_turn', side_effect=execute):
            self.app.click(op='continueReport', id=report['id'], message='继续核实')
            first = status('failed')
            self.assertTrue(paused.is_set() and first['turnId'])
            problem, = attention()
            target = problem['target']
            self.assertEqual((target['provider'], target['job'], target['cycle']),
                             (self.chat.provider, first['jobId'], first['cycle']))
            with self.assertRaisesRegex(AssertionError, '409'):
                resolve(dict(first, cycle=first['cycle']+1), 'retry')
            doc = self.cfg.read()
            rule = next(s for s in doc['subscriptions'] if s['id']=='review')
            rule['enabled'] = False
            self.cfg.save(doc)
            with self.assertRaisesRegex(AssertionError, '403'):
                resolve(first, 'retry')
            self.assertEqual(status('failed')['jobId'], first['jobId'])
            self.assertTrue(lock_held(child.path))
            doc = self.cfg.read()
            next(s for s in doc['subscriptions'] if s['id']=='review')['enabled'] = True
            self.cfg.save(doc)
            self.assertEqual(attention(), [problem])
            with patch.object(child, '_claim', return_value=None):
                resolve(first, 'retry')
                with self.assertRaisesRegex(AssertionError, '409'):
                    self.app.click(op='stop', task=task, id=first['jobId'], queueVersion=0)
            child.wakeup.set()
            running = status('running')
            self.assertNotEqual(running['turnId'], first['turnId'])
            for old in ({}, dict(turnId=first['turnId'])):
                with self.assertRaisesRegex(AssertionError, '400'):
                    self.app.click(op='stop', task=task, id=first['jobId'], **old)
            self.assertFalse(child.active[1].is_set())
            release.set()
            newer = status('uncertain')
            pending, = attention()
            self.assertNotEqual(pending['id'], problem['id'])
            self.assertEqual(pending['reason'], 'uncertain')
            with self.assertRaisesRegex(AssertionError, '400'):
                resolve(first, 'skip')
            with self.assertRaisesRegex(AssertionError, '400'):
                resolve(dict(first,status='uncertain'), 'skip')
            self.assertEqual(status('uncertain')['turnId'], newer['turnId'])
            resolve(newer, 'skip')
            status('skipped')
            self.assertEqual(attention(), [])
        self.assertTrue(lock_held(child.path))

    def test_delegated_reports_keep_original_assistant_and_lock(self):
        binding = self.delegate()
        result = self.history[-1]
        self.assertFalse(result['history'])
        origin = result['originalRequest']
        self.assertEqual(origin['event']['data']['text'], '核查材料')
        self.assertEqual(origin['rules'][0]['id'], 'review')
        self.assertNotIn('核对会议材料', json.dumps(origin, ensure_ascii=False))
        self.assertEqual(self.chat.linked_request(dict(result['event'], id='missing')), {})
        task = binding['taskId']
        child = self.app.agents.sessions[task]
        with self.assertRaises(ValueError):
            self.app.agents.call('get_agent_result', dict(taskId=task))
        self.assertEqual(self.chat.agents.call('get_agent_result', dict(taskId=task))['provider'], 'codebuddy')
        doc = self.cfg.read()
        doc['automationProvider'] = 'codex'
        self.cfg.save(doc)
        self.session.close()
        self.open()
        self.assertTrue(lock_held(child.path))
        self.assertIs(self.hub.processor(), self.app.main)
        self.assertEqual(self.app.agents.sessions[task].provider, 'codebuddy')
        total = len(self.history)
        self.app.click(op='confirmTask', **binding)
        self.assertFalse(lock_held(child.path))
        self.assertEqual(self.app.click(op='reopenTask', **binding)['cycle'], 2)
        self.assertTrue(lock_held(child.path))
        self.assertEqual(len(self.history), total)

    def test_pre_upgrade_queued_text_never_receives_tools(self):
        self.session.close()
        old = TextSession(self.cfg, self.chat.path.parent, CodeBuddy())
        with old.db() as db:
            db.execute("DELETE FROM meta WHERE key='toolQueue'")
        now = datetime.now(timezone.utc)
        event = make_event(CHAT_SOURCE, OWNER_MESSAGE, 'old-text', now.isoformat(), now, {'text':'旧消息'})
        self.cfg.journal.route(self.cfg.read(), event, old.enqueue, 'chat/codebuddy')
        def text(prompt, before_send, cancel):
            self.assertEqual(json.loads(prompt)['event']['data']['text'], '旧消息')
            before_send()
            return '仅文字'
        with patch.object(CodeBuddy, 'complete', side_effect=text):
            self.open()
            row = self.row(event.id)
        self.assertEqual(row['answer'], '仅文字')
        self.assertFalse(self.history)
        self.assertFalse(self.cfg.read()['secretary']['enabled'])
        self.assertTrue(self.chat.snapshot()['reviewConnection'])
        self.row(self.app.submit('fixture-first-tools', '启用'))
        self.assertEqual(len(self.history), 1)
        self.assertEqual(self.history[0]['history'][0]['assistant'], '仅文字')


class Permissions(unittest.TestCase):
    def test_tool_exchange_requires_its_own_list_response_before_submitting(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp) / 'empty'
            folder.mkdir()
            cancel, disconnected = threading.Event(), threading.Event()
            submit = Mock()
            wire = ToolExchange(SimpleNamespace(), cancel, SimpleNamespace(disconnected=disconnected))
            def phase(rpc, method, params):
                return {1: dict(protocolVersion=1), 2: dict(sessionId='only'), 3: dict(stopReason='end_turn')}[rpc]
            wire.rpc = Mock(side_effect=phase)
            wire.answer = ['ok']
            def run():
                return wire.exchange(str(folder), '合成消息', submit)
            with patch('sessions.codebuddy.time.monotonic', side_effect=[1, 17]):
                with self.assertRaises(ConnectionIssue):
                    run()
            disconnected.set()
            with self.assertRaises(ConnectionIssue):
                run()
            disconnected.clear()
            cancel.set()
            with self.assertRaises(Cancelled):
                run()
            cancel.clear()
            submit.assert_not_called()
            self.assertTrue(all(c.args[0] != 3 for c in wire.rpc.call_args_list))
            (Path(temp) / 'bridge.ready').touch()
            self.assertEqual(run(), 'ok')
            submit.assert_called_once_with()

    def request(self, name, *, repeat=False, session='one', raw=None, announced=True):
        proc = SimpleNamespace(stdin=BytesIO())
        tool = Mock()
        tool.confirm.return_value = True
        wire = ToolExchange(proc, threading.Event(), tool)
        wire.session = 'one'
        wire.sent.set()
        args = {'type':'owner.message'}
        request = dict(toolCallId='tool-1', rawInput=args)
        if announced:
            change = dict(request, sessionUpdate='tool_call', title=name, status='pending')
            wire.update(dict(method='session/update', params=dict(sessionId='one', update=change)))
        call = dict(request, rawInput=raw or args, _meta={'codebuddy.ai/toolName':name})
        choices = [dict(kind=k, optionId=k) for k in ('allow_always','allow_once','reject_once')]
        params = dict(sessionId=session, toolCall=call, options=choices)
        for i in range(2 if repeat else 1):
            wire.client_request(dict(method='session/request_permission', id=i, params=params))
        return [json.loads(s)['result']['outcome']['optionId'] for s in proc.stdin.getvalue().splitlines()], tool

    def test_only_one_correlated_mcp_invocation_can_be_approved(self):
        name = PREFIX + 'get_event_definition'
        result, tool = self.request(name, repeat=True)
        self.assertEqual(result, ['allow_once', 'reject_once'])
        tool.confirm.assert_called_once_with('get_event_definition', {'type':'owner.message'})
        for operation, extras in [('Terminal', {}), ('mcp__other__inspect_setup', {}),
                                  (name, {'session':'two'}), (name, {'announced':False}),
                                  (name, {'raw':{'type':'timer.tick'}})]:
            result, tool = self.request(operation, **extras)
            self.assertEqual(result, ['reject_once'])
            tool.confirm.assert_not_called()
