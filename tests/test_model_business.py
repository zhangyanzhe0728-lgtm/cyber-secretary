"""仅模型 API 的工作台业务验收。真实本机 HTTP、数据库、工具、队列和审批，隔离目录与合成账号。"""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __package__:
    from . import probe_codebuddy as cases
    from .probe_model import MemoryVault, serve_model
    from .test_stream import document as stream_config
else:
    import probe_codebuddy as cases
    from probe_model import MemoryVault, serve_model
    from test_stream import document as stream_config

import guide
from configuration import ConfigStore, ConfigurationConflict, initial_config, missing_tools
from events import adapters
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from sessions.text_session import TextSession
from sessions.tool_session import ToolSession
from web.workspace import simulate


class ModelToolReadiness(unittest.TestCase):
    provider = 'api_' + 'a' * 24
    image = 'download_dingtalk_image'

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'config.json'

    def plan(self, nested=False):
        source = stream_config()
        sub, = source['subscriptions']
        sub.pop('enabled')
        sub.update(delivery='internal', tools=[self.image], rules=[dict(title='核查', rules=['核查所附图片。'])])
        sub['match']['data.raw.text'] = '示例内容'
        sample = dict(sourceId='source', type='dingtalk.message.received',
                      data=dict(conversation=dict(id='chat'), raw=dict(text='示例内容')))
        other = deepcopy(sample)
        other['data']['raw']['text'] = '无关内容'
        plan = dict(accounts=source['dingtalk']['accounts'], sources=source['sources'], subscriptions=[sub],
                    availableTools=[self.image], samples=[dict(event=sample, hits=[sub['id']]), dict(event=other, hits=[])])
        if nested:
            plan['availableTools'].append('parent')
            sub['tools'] = ['check_parent']
            plan['agentTools'] = [
                dict(id='parent', name='check_parent', displayName='核对', description='核对',
                     enabled=True, availableTools=['child']),
                dict(id='child', name='check_child', displayName='读取', description='读取',
                     enabled=True, availableTools=[self.image])]
        return plan

    def test_simulation_and_guide_use_the_automation_assistant_at_every_level(self):
        for nested in (False, True):
            plan = self.plan(nested)
            doc = guide.prepare(initial_config(), plan)
            if nested:
                # 下级读取工具不要求秘书持有同一权限。
                doc['secretary']['availableTools'].remove(self.image)
            settings = SimpleNamespace(read=lambda: deepcopy(doc))
            request = dict(subscription=plan['subscriptions'][0], sample=plan['samples'][0]['event'])
            for provider in ('codex', 'codebuddy', self.provider):
                with self.subTest(provider=provider, nested=nested):
                    doc['automationProvider'] = provider
                    result = simulate(settings, request)
                    self.assertTrue(result['hit'])
                    if provider == self.provider:
                        self.assertEqual(result['missing'], [self.image])
                        with self.assertRaisesRegex(ValueError, self.image):
                            guide.inspect_plan(doc, plan)
                    else:
                        self.assertFalse(result['missing'])
                        self.assertEqual(len(guide.inspect_plan(doc, plan)['samples']), 2)

    def test_first_activation_checks_requested_assistant_before_save(self):
        plan = self.path.with_name('plan.json')
        plan.write_text(cases.dump(self.plan()), encoding='utf-8')
        args = SimpleNamespace(action='apply', port=1, plan=plan, revision=1, start_secretary=True,
                               assistant=self.provider)
        with patch.object(guide, 'Local') as server:
            server.return_value.request.return_value = initial_config()
            with self.assertRaisesRegex(ValueError, self.image):
                guide.execute(args)
            server.return_value.save.assert_not_called()

    def test_switch_and_reenable_only_block_affected_subscriptions(self):
        store = ConfigStore(self.path)
        store.journal.secretary_targets.add('chat/' + self.provider)
        doc = guide.prepare(store.read(), self.plan(nested=True))
        doc['automationProvider'] = 'codebuddy'
        doc['secretary']['enabled'] = True
        doc = store.save(doc)
        doc['automationProvider'] = self.provider
        with self.assertRaisesRegex(ConfigurationConflict, self.image):
            store.save(doc)
        self.assertEqual(store.read()['automationProvider'], 'codebuddy')
        doc['subscriptions'][-1]['enabled'] = False
        doc = store.save(doc)
        doc['subscriptions'][-1]['enabled'] = True
        with self.assertRaisesRegex(ConfigurationConflict, self.image):
            store.save(doc)
        doc['agentTools'][-1]['availableTools'] = ['get_event_definition']
        doc = store.save(doc)
        self.assertIn(self.image, doc['secretary']['availableTools'])
        self.assertFalse(missing_tools(doc, doc['subscriptions'][-1]))
        doc['agentTools'][-1]['availableTools'] = [self.image]
        with self.assertRaisesRegex(ConfigurationConflict, self.image):
            store.save(doc)

    def test_old_profile_can_open_stop_and_repair_incompatible_subscriptions(self):
        saved = guide.prepare(initial_config(), self.plan())
        saved['automationProvider'] = self.provider
        saved['secretary']['enabled'] = True
        self.path.write_text(cases.dump(saved), encoding='utf-8')
        store = ConfigStore(self.path)
        doc = store.read()
        doc['secretary']['enabled'] = False
        doc = store.save(doc)
        doc['secretary']['enabled'] = True
        with self.assertRaisesRegex(ConfigurationConflict, self.image):
            store.save(doc)
        doc['subscriptions'][-1]['enabled'] = False
        self.assertTrue(store.save(doc)['secretary']['enabled'])


class PausedQueue(unittest.TestCase):
    def test_pause_checks_status_index_before_priority_sort(self):
        engine = SimpleNamespace(access=lambda _: None, paused=Mock(return_value=True))
        with TemporaryDirectory() as directory:
            session = TextSession(None, Path(directory), engine)
            self.assertIsNone(session._claim())
            engine.paused.assert_not_called()
            with session.db() as db:
                for index in range(100):
                    body = dict(sourceId=CHAT_SOURCE['id'], type=OWNER_MESSAGE, data=dict(priority=int(index == 99)))
                    db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES(?,?,'pending','0')",
                               (str(index), cases.dump(body)))
            with patch('sessions.turn_control.next_job') as sort:
                self.assertIsNone(session._claim())
                self.assertTrue(session.paused)
                sort.assert_not_called()
            engine.paused.return_value = False
            self.assertEqual(session._claim()['id'], '99')
            self.assertFalse(session.paused)

    def test_completed_legacy_text_does_not_trigger_sort_while_disabled(self):
        engine = SimpleNamespace(key='fixture', access=lambda _: None, paused=lambda: False)
        config = SimpleNamespace(read=lambda: dict(secretary=dict(enabled=False)))
        with TemporaryDirectory() as directory:
            session = ToolSession(config, Path(directory), engine)
            session.meta('text:old', '1')
            with session.db() as db:
                db.executemany("INSERT INTO jobs(id,event,status,created_at) VALUES(?,'{}',?,'0')",
                               [('old', 'completed'), ('new', 'pending')])
            with patch('sessions.turn_control.next_job') as sort:
                self.assertIsNone(session._claim())
                sort.assert_not_called()
            with session.db() as db:
                db.execute("UPDATE jobs SET status='pending' WHERE id='old'")
            self.assertEqual(session._claim()['id'], 'old')


class ApiOnlyBusiness(unittest.TestCase):
    def setUp(self):
        self.stack = stack = self.enterContext(ExitStack())
        self.path = Path(stack.enter_context(TemporaryDirectory())) / '模型工作台' / 'config.json'
        self.model = model = serve_model(stack)
        self.local_reservations = 0
        self.vault = MemoryVault()
        stack.enter_context(patch('sessions.model_store.SystemVault', return_value=self.vault))
        stack.enter_context(patch('sessions.model_store.ModelStore.today', return_value='2030-01-04'))
        stack.enter_context(patch('sessions.codex.codex_command', side_effect=RuntimeError('未安装')))
        stack.enter_context(patch('sessions.codebuddy.command', return_value=None))
        self.launch = stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('不应启动任何 CLI')))
        self.open()
        app = self.app
        ident, selection = secrets.token_hex(16), app.hub.selection
        probe = app.post('model-api', dict(action='test', id=ident, selection=selection,
                         service='custom', base=model.base, model=model.model, secret=model.secret,
                         limit=100, previous=100, replace='', version=''))
        self.assertFalse(probe['textOnly'])
        self.assertEqual(probe['usage']['used'], 3)
        self.assertFalse(self.vault.values)
        self.assertEqual(app.hub.selection, selection)
        result = app.post('model-api', dict(action='save', id=ident, selection=selection, ticket=probe['ticket']))
        self.assertEqual(result['current'], app.hub.key)
        self.assertTrue(app.hub.key.startswith('api_'))
        self.assertEqual(len(self.vault.values), 1)
        self.assertNotIn(model.secret, cases.dump([probe, result]))
        self.assertFalse(app.config.read()['secretary']['enabled'])
        self.assertFalse(model.turns)
        self.assertEqual(len(model.calls), 3)
        app.chat = app.hub.current(app.hub.selection)

    def open(self):
        self.session = self.stack.enter_context(ExitStack())
        self.app = cases.Workspace(self.session, self.path)

    def tearDown(self):
        self.launch.assert_not_called()
        self.assertFalse(self.model.errors, self.model.errors)
        self.assertEqual(self.app.hub.models.store.usage()['used'], len(self.model.calls) + self.local_reservations)
        self.assertFalse(self.app.agents.turn_bridges)
        for name in ('codex', 'codebuddy'):
            self.assertFalse(self.app.hub.session(name).history()['items'])

    def test_weekly_and_group_watch(self):
        cases.weekly(self.app, self.model)
        self.assertIs(self.app.hub.processor(), self.app.chat)
        cases.group_watch(self.session, self.app, self.model)
        self.assertEqual(len(self.model.turns), 4)
        self.assertFalse(self.model.turns[-1]['history'])

    def test_reminder_with_confirmation_changes_and_one_delivery(self):
        cases.reminder(self.app, self.model)
        self.assertEqual([turn['event']['type'] for turn in self.model.turns],
                         ['owner.message', 'owner.message', 'timer.tick'])

    def test_minutes_with_per_call_approval_and_feedback(self):
        cases.minutes(self.app, self.model)
        self.assertIs(self.app.hub.processor(), self.app.chat)
        self.assertEqual([turn['event']['type'] for turn in self.model.turns],
                         ['owner.message', 'manual.request', 'manual.request', 'inbox.responded'])

    def test_workflow_conflict_is_a_refusal_not_an_uncertain_submission(self):
        def decide(prompt, index, messages):
            if index == 0:
                return 'get_event_definition', dict(type='owner.message')
            if index == 1:
                return 'inspect_setup', {}
            if index == 2:
                return 'propose_setup', dict(mode='workflow', workflow='minutes', answers=dict(layout='owner'),
                                             baseRevision=cases.tool_result(messages[-1])['baseRevision'])

        cfg = self.app.config
        doc = cfg.read()
        doc['sources'].append(dict(id='notes', name='原有手动入口', kind='manual', config={}))
        cfg.save(doc)
        self.model.next_call = decide
        self.app.finish(self.app.submit('fixture-legacy-conflict', '保留刚才的整理方式。'))
        refused = self.model.results[-1]
        self.assertIn('已有手动入口', refused['error'])
        self.assertFalse(refused['retryable'])
        self.assertIsNone(cfg.setup.visible(self.app.chat))
        before = cfg.read()
        self.assertEqual(before['sources'], doc['sources'])
        self.assertEqual(before['subscriptions'], doc['subscriptions'])
        self.model.next_call = lambda p,i,m: None if i else ('get_event_definition', dict(type='owner.message'))
        self.app.finish(self.app.submit('fixture-next-message', '只整理这一次。'))
        self.assertEqual(len(self.model.turns), 2)
        self.assertEqual(cfg.read(), before)
        self.assertEqual(cfg.mailbox.listing()['total'], 0)

        # 旧入口已移走。模板编译完毕，但另一页面抢在试配入库前保存了一次配置。
        from integrations import workflows
        doc = cfg.read()
        doc['sources'] = [s for s in doc['sources'] if s['id'] != 'notes']
        cfg.save(doc)
        previous = cfg.read()
        preview = workflows.preview
        def edit_elsewhere(*args):
            result = preview(*args)
            cfg.save(cfg.read())
            return result
        self.model.next_call = decide
        with patch.object(workflows, 'preview', side_effect=edit_elsewhere):
            self.app.finish(self.app.submit('fixture-stale-reuse', '保存整理方式。'))
        self.assertIn('版本已变化', self.model.results[-1]['error'])
        self.assertIsNone(cfg.setup.visible(self.app.chat))
        self.assertEqual(cfg.read(), dict(previous, revision=previous['revision']+1))
        self.model.next_call = lambda p,i,m: None if i else ('get_event_definition', dict(type='owner.message'))
        self.app.finish(self.app.submit('fixture-after-stale', '只整理当前材料。'))
        self.assertEqual(len(self.model.turns), 4)

    def delegate(self):
        self.model.next_call = lambda prompt, index, messages: (
            ('get_event_definition', dict(type=prompt['event']['type'])) if not index else None)
        self.app.finish(self.app.submit('init-delegation', '确认连接'))
        return cases.delegation(self.app, self.model)

    def test_agent_report_lock_and_restart_without_replaying(self):
        binding = self.delegate()
        report = self.model.turns[-1]
        self.assertEqual(report['event']['type'], 'agent.report')
        self.assertEqual(report['originalRequest']['event']['id'], report['event']['data']['callerJobId'])
        self.assertEqual(report['originalRequest']['rules'][0]['id'], 'review')
        self.assertFalse(report['history'])
        total = len(self.model.calls)
        provider = self.app.chat.provider
        self.session.close()
        self.open()
        self.assertEqual(self.app.hub.key, provider)
        self.assertEqual(self.app.hub.processor().provider, provider)
        child = self.app.agents.sessions[binding['taskId']]
        self.assertEqual(child.thread_id, binding['threadId'])
        self.assertTrue(cases.lock_held(child.path))
        self.assertEqual(self.app.click(op='confirmTask', **binding)['confirmedBy'], 'owner')
        self.assertFalse(cases.lock_held(child.path))
        self.session.close()
        self.open()
        self.assertFalse(self.app.agents.sessions)
        self.assertFalse(cases.lock_held(child.path))
        self.assertEqual(self.app.click(op='reopenTask', **binding)['cycle'], 2)
        self.assertTrue(cases.lock_held(child.path))
        self.assertEqual(len(self.model.calls), total)

    def test_disabled_secretary_blocks_delegated_claim_submission_and_tools(self):
        app = self.app
        binding = self.delegate()
        child = app.agents.sessions[binding['taskId']]
        report = self.model.turns[-1]['event']['id']
        used = len(self.model.calls)

        def enable(value):
            doc = app.config.read()
            doc['secretary']['enabled'] = value
            app.post('config', doc)

        app.post('model-api', dict(action='limit', limit=used, previous=100))
        app.click(op='continueReport', id=report, message='请再核实一次')
        cases.wait(lambda: child.paused, seconds=20)
        enable(False)
        with patch.object(app.hub.models.store, 'today', return_value='2030-01-05'), child.lock:
            # 额度跨日恢复。即使委派时的模板已启用，也不能越过秘书全局停用。
            self.assertFalse(child.engine.paused())
            self.assertIsNone(child._claim())
            self.assertTrue(child.paused)
            self.assertTrue(cases.lock_held(child.path))
            job = child.history()['items'][-1]
            self.assertEqual(job['status'], 'pending')

        app.post('model-api', dict(action='limit', limit=100, previous=used))
        checked = threading.Event()
        check = child.check_send

        def pause_before_submit(current):
            enable(False)
            checked.set()
            check(current)

        with patch.object(child, 'check_send', pause_before_submit):
            enable(True)
            self.assertTrue(checked.wait(30))
            cases.wait(lambda: child.paused and child.history()['items'][-1]['status'] == 'pending', seconds=20)
        self.assertEqual(child.history()['items'][-1]['id'], job['id'])
        self.assertEqual(len(self.model.calls), used)
        self.assertEqual(app.hub.models.store.usage()['used'], used)

        # 在队列已提交但最终凭据校验尚未完成时停用，不能发出委派正文。
        stopped = threading.Event()
        status = child.engine.status

        def pause_during_auth():
            result = status()
            turn = child.active_turn
            if threading.current_thread() is child.worker and turn and turn.started and not stopped.is_set():
                enable(False)
                stopped.set()
            return result

        with patch.object(child.engine, 'status', pause_during_auth):
            enable(True)
            self.assertTrue(stopped.wait(30))
            cases.wait(lambda: child.paused and child.history()['items'][-1]['status'] == 'pending', seconds=20)
        self.assertEqual(child.history()['items'][-1]['id'], job['id'])
        self.assertTrue(cases.lock_held(child.path))
        self.assertEqual(len(self.model.calls), used)
        # 用量库已经提交的这一次预占属于失败尝试，仍计入本地上限。
        self.local_reservations = 1
        self.assertEqual(app.hub.models.store.usage()['used'], used + 1)

        def pause_before_tool(prompt, index, messages):
            enable(False)
            return 'report_to_caller', dict(taskId=prompt['role'], targetThreadId=app.chat.thread_id,
                                            requestKey='after-stop', message='停用后不得提交回报')

        self.model.next_call = pause_before_tool
        enable(True)
        row = app.finish(job['id'], 'uncertain', child)
        self.assertFalse(row['timeline'])
        self.assertEqual(len(self.model.calls), used + 1)
        self.assertEqual(app.chat.history()['items'][-1]['id'], report)
        self.assertTrue(cases.lock_held(child.path))

    def test_revoked_approval_in_flight_prevents_delivery_and_replay(self):
        app = self.app
        app.finish(app.submit('init-weekly', '每周五提醒写周报'))
        doc = app.confirm()
        # 只模拟轮询器的时间，让接收服务自己应用版本、采集定时事件并投递。
        first = datetime(2030, 1, 4, 8, 30, 15, tzinfo=timezone.utc)
        with patch.object(adapters, 'datetime') as clock:
            clock.now.return_value = first
            stopping = threading.Event()
            runtime = threading.Thread(target=app.runtime.run, args=(stopping,), daemon=True)
            runtime.start()
            try:
                cases.wait(lambda: app.runtime.poller.states.get('weekly') or app.runtime.error, seconds=30)
                self.assertFalse(app.runtime.error)
                self.assertEqual(app.runtime.applied_revision, doc['revision'])
                self.assertEqual(app.runtime.poller.states['weekly']['state'], 'connected')
            finally:
                stopping.set()
                runtime.join(10)
                self.assertFalse(runtime.is_alive())
        source = doc['sources'][-1]
        delivered, = adapters.timer(source, None, first)
        app.finish(delivered.id)
        self.assertEqual(app.config.mailbox.listing()['total'], 1)

        # 一周后再触发。已撤销的授权不能因旧快照或重复投递再次生效。
        event, = adapters.timer(source, first.timestamp(), datetime(2030, 1, 11, 8, 30, 15, tzinfo=timezone.utc))
        decide = self.model.next_call

        def revoke(prompt, index, messages):
            if index == 1:
                # 模型已读原规则，真正调工具前撤销自动发送权限。
                latest = app.config.read()
                latest['subscriptions'][-1]['autoTools'] = []
                app.config.save(latest)
            return decide(prompt, index, messages)

        self.model.next_call = revoke
        app.config.journal.route(doc, event, app.main.enqueue)
        row = app.finish(event.id, 'uncertain')
        self.assertEqual([(s['tool'], s['status']) for s in row['timeline']],
                         [('get_event_definition', 'completed'), ('send_inbox_message', 'failed')])
        count = len(self.model.calls)
        app.config.journal.route(doc, event, app.main.enqueue)
        self.assertEqual(len(app.chat.history()['items']), 3)
        self.assertEqual(app.config.mailbox.listing()['total'], 1)
        self.assertEqual(len(self.model.calls), count)


if __name__ == '__main__':
    unittest.main()
