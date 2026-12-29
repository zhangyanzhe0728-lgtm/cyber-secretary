"""同一工作台、三种助手和独立秘书。使用临时数据库和合成事件，禁止启动真实 CLI。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import ConfigStore
from desktop.storage import validate_assignments
from events import Event, adapters
from sessions import task_lifecycle
from sessions.agent_cli import registered
from sessions.agents import AgentSession, AgentTasks
from sessions.config import session_defaults
from sessions.conversations import Conversations
from sessions.dispatch import approval_current, automatic_tools, invoke
from sessions.model_api import ToolModel
from sessions.model_store import Endpoint
from sessions.roles import DEFAULT, profiles
from sessions.tool_session import ToolSession
from sessions.tool_turn import ToolTurn
from web.server import make_server


OTHER = 'r' + 'a' * 16
API = 'api_' + 'b' * 24
READ = 'ext_local_synthetic_read'
AUTO = 'ext_local_synthetic_auto'


class TeamTools(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = root / '工作台'
        self.project = root / '项目'
        self.project.mkdir()
        self.enterContext(patch.object(AgentSession, 'start'))
        self.enterContext(patch.object(ToolSession, 'start'))
        self.enterContext(patch.dict(adapters.tools))
        for name, scoped in [('synthetic_read', False), ('synthetic_auto', True)]:
            adapters.register_tool(dict(type='function', name=name, description='读取合成数据',
                readOnlyHint=True, allowSubscriptionApproval=scoped,
                inputSchema=dict(type='object', properties={})),
                lambda ctx, args: {'role': ctx.role_id}, contextual=True, scoped=scoped)
        self.store = ConfigStore(self.directory / 'config.json')
        doc = self.store.read()
        doc['secretary'].update(enabled=True, developerInstructions='原秘书的偏好')
        doc['secretary']['availableTools'].append('helper')
        doc['extensions']['local'] += ['synthetic_read', 'synthetic_auto']
        doc['agentTools'] = [
            dict(session_defaults(), id='helper', name='inspect_note', displayName='核查', enabled=True,
                 availableTools=['reader', READ], description='核查',
                 projects=[dict(id='project', cwd=str(self.project))]),
            dict(session_defaults(), id='reader', name='read_note', displayName='读取', enabled=True,
                 availableTools=[READ], description='读取', projects=[])]
        for key in ('first', 'second'):
            doc['sources'].append(dict(kind='manual', id=key, name=key, config={}))
            doc['subscriptions'].append(dict(id=key, enabled=True, tools=['inspect_note', READ, AUTO],
                autoTools=[AUTO], delivery='internal', match={'type':'manual.request', 'sourceId':key}))
            doc['subscriptions'].append(dict(id=key+'-return', enabled=True, delivery='internal',
                match={'type':'agent.report', 'sourceId':'agent-tools'}))
        self.store.save(doc)
        self.addCleanup(self.store.setup.connections.close)
        fake = SimpleNamespace(status=lambda key: dict(ready=True, version=1, used=0, limit=50))
        engine = ToolModel(fake, API, Endpoint('custom', 'https://model.example/v1', 'demo'))
        self.hub = Conversations(self.store, registered() + [engine])
        self.addCleanup(self.hub.primary.close)
        self.addCleanup(self.hub.close)
        doc = self.store.read()
        second = dict(id=OTHER, name='独立秘书', instructions='只关注合成内容', automationProvider='codex', paused=False)
        doc['team'] = dict(roles=profiles(doc) + [second], assignments={'second':OTHER, 'second-return':OTHER})
        self.other = self.hub.create_role(OTHER, doc)
        self.agents = self.manager()
        # 即使不同助手给出一样的原生线程名，也不能互相继承事项。
        for session in self.hub.all_sessions():
            session.thread_id = session.meta('threadId', 'same-native-id')

    def manager(self):
        manager = AgentTasks(self.store, self.directory)
        manager.secretary = self.hub.primary
        manager.bridge_url = 'http://127.0.0.1:1/not-used'
        manager.secretary.agent_bridge = dict(url=manager.bridge_url, token='test')
        self.hub.bind(manager, None)
        self.addCleanup(manager.close)
        return manager

    def call(self, parent, name, args=None, caller='secretary'):
        return invoke(self.store, self.agents.for_secretary(parent), parent, None, caller, name, args or {})

    def active(self, hub, key, provider='codex'):
        session = hub.session(provider)
        source = 'first' if hub is self.hub else 'second'
        stamp = datetime.now(timezone.utc).isoformat()
        event = Event(key, source, 'manual.request', stamp, stamp, dict(text='合成输入'))
        _, state = self.store.journal.route(self.store.read(), event, session.enqueue,
                                            session.target, role_id=session.role_id)
        self.assertEqual(state, 'queued')
        with session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE status='running'")
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (key,))
        found = self.call(session, 'get_event_definition', dict(type=event.type))
        self.assertEqual([s['id'] for s in found['subscriptions']], [source])
        return session

    def create(self, parent, key='shared-key', **options):
        return self.call(parent, 'inspect_note', dict(callerTaskId='secretary',
            callerThreadId=parent.thread_id, message='合成核查', requestKey=key, **options))

    def finish(self, result):
        child = self.agents.sessions[result['taskId']]
        child.thread_id = child.meta('threadId', 'worker-' + result['taskId'])
        with child.db() as db:
            db.execute("UPDATE jobs SET status='completed',answer='合成结果'")
        task = self.agents.task(result['taskId'])
        item = self.agents.for_task(task).snapshot(task)
        return {k:item[k] for k in task_lifecycle.KEYS}

    def report(self, parent, item, key):
        self.finish(item)
        manager = self.agents.for_secretary(parent)
        result = manager.report_to_caller(item['taskId'], parent.thread_id, '合成回报', key)
        self.assertEqual(result['status'], 'queued')
        with parent.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE status='running'")
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (result['reportId'],))
        self.call(parent, 'get_event_definition', {'type':'agent.report'})
        return result['reportId']

    def test_followup_uses_the_report_that_delegated_the_new_task(self):
        doc = self.store.read()
        doc['agentTools'][0]['subscriptionOnly'] = True
        doc['secretary']['availableTools'].append('reader')
        next(s for s in doc['subscriptions'] if s['id']=='second-return')['tools'] = ['read_note']
        self.store.save(doc)
        for provider in ('codex', 'codebuddy', API):
            with self.subTest(provider=provider):
                parent = self.active(self.other, 'source-' + provider, provider)
                first = self.create(parent)
                grant = self.report(parent, first, 'first')
                second = self.call(parent, 'read_note', dict(callerTaskId='secretary',
                    callerThreadId=parent.thread_id, message='根据回报继续核对', requestKey='second'))
                report = self.report(parent, second, 'second')
                followup = dict(taskId=second['taskId'], message='补充结果', requestKey='followup')
                with self.assertRaises(PermissionError):
                    self.call(parent, 'send_agent_message', dict(followup, taskId=first['taskId']))
                self.call(parent, 'send_agent_message', followup)
                final = self.report(parent, second, 'followup')
                manager = self.agents.for_secretary(parent)
                self.assertEqual(manager.authorization_path(second['taskId'], final, delivery=True),
                                 ('source-' + provider, grant, report, final))
                task = manager.task(second['taskId'])
                child = manager.sessions[task['id']]
                result = self.call(parent, 'get_agent_result', {'taskId':task['id']})
                manager.check_resolution(task, child, result['jobId'], retry=True)
                with manager.db() as db:
                    digest = db.execute('SELECT message_hash FROM report_receipts WHERE id=?', (grant,)).fetchone()[0]
                    db.execute("UPDATE report_receipts SET message_hash='changed' WHERE id=?", (grant,))
                with self.assertRaises(PermissionError):
                    manager.check_resolution(task, child, result['jobId'], retry=True)
                with manager.db() as db:
                    db.execute("UPDATE report_receipts SET message_hash=? WHERE id=?", (digest, grant))
                proof = {k:result[k] for k in task_lifecycle.KEYS}
                done = self.call(parent, 'complete_agent_task', dict(proof, reason='已核对两次回报'))
                self.assertEqual(done['callerJobId'], final)

    def test_codex_delegate_uses_only_workspace_tools_even_on_resume(self):
        doc = self.store.read()
        doc['agentTools'][0].update(sandbox='danger-full-access', approvalPolicy='never',
                                    approvalsReviewer='auto_review')
        self.store.save(doc)
        parent = self.active(self.other, 'native')
        tasks = [self.create(parent), self.create(parent, 'explicit', project='project')]
        for restored in (False, True):
            if restored:
                self.agents.close()
                self.agents = self.manager()
                self.agents.start()
            for task in tasks:
                child = self.agents.sessions[task['taskId']]
                settings = child.settings()
                params = child.thread_params(settings)
                self.assertEqual((params['sandbox'], params['approvalPolicy'], params['approvalsReviewer']),
                                 ('read-only', 'on-request', 'user'))
                self.assertEqual(params['config']['project_doc_max_bytes'], 0)
                self.assertEqual(params['config']['web_search'], 'disabled')
                for feature in ('shell_tool','unified_exec','view_image','memories','multi_agent','apps','plugins'):
                    self.assertIs(params['config']['features.'+feature], False)
                self.assertEqual(set(params['config']['mcp_servers']), {'secretary_events'})
                tools = json.loads(params['config']['mcp_servers']['secretary_events']['env']['CYBER_SECRETARY_TOOLS'])
                self.assertIn('read_note', [t['name'] for t in tools])
                original = json.loads(self.agents.task(task['taskId'])['settings'])
                self.assertEqual(original['sandbox'], 'danger-full-access')
                self.finish(task)

    def test_team_transition_considers_saved_project_until_explicit_completion(self):
        parent = self.active(self.hub, 'legacy')
        self.create(parent)  # 无项目的受托队列属于工作台，不能误判成显式项目。
        item = self.create(parent, 'explicit', project='project')
        proof = self.finish(item)
        with self.agents.lock:
            task_lifecycle.check_team_transition(self.agents)
            for cwd in (self.directory.parent, self.directory, self.directory / 'agents'):
                # 还原旧版快照，模板中的项目目录已经改到别处。
                with self.agents.db() as db:
                    db.execute("UPDATE tasks SET settings=json_set(settings,'$.cwd',?) WHERE id=?",
                               (str(cwd), item['taskId']))
                with self.assertRaisesRegex(PermissionError, '数据目录'):
                    task_lifecycle.check_team_transition(self.agents)
            task_lifecycle.confirm(self.agents, proof)
            task_lifecycle.check_team_transition(self.agents)
            with self.assertRaisesRegex(PermissionError, '数据目录'):
                task_lifecycle.reopen(self.agents, proof)

    def test_project_overlapping_a_restored_workspace_remains_read_only(self):
        parent = self.active(self.other, 'legacy', API)
        normal = self.create(parent)
        item = self.create(parent, 'explicit', project='project')
        proof = self.finish(item)
        self.agents.close()
        with self.agents.db() as db:
            db.execute("UPDATE tasks SET settings=json_set(settings,'$.cwd',?) WHERE id=?",
                       (str(self.directory.parent), item['taskId']))
        self.agents = self.manager()
        self.agents.start()
        self.assertIn(normal['taskId'], self.agents.sessions)
        self.assertNotIn(item['taskId'], self.agents.sessions)
        self.assertNotIn(item['taskId'], self.agents.caller_tokens)
        manager = self.agents.for_secretary(parent)
        task = manager.task(item['taskId'])
        history = manager.snapshot(task)
        self.assertEqual(history['jobId'], proof['jobId'])
        self.assertEqual(history['result'], '合成结果')
        self.assertIn('数据目录', history['error'])
        self.assertEqual(history['connection'], 'released')
        self.assertIsNone(task['completion'])
        with self.assertRaisesRegex(PermissionError, '数据目录'):
            manager.session(task)
        with self.assertRaisesRegex(PermissionError, '数据目录'):
            task_lifecycle.confirm(manager, proof)

    def test_global_tool_switch_also_revokes_a_child_approval(self):
        doc = self.store.read()
        doc['agentTools'][0]['availableTools'].append('get_event_definition')
        self.store.save(doc)
        item = self.create(self.active(self.other, 'builtin'))
        child = self.agents.sessions[item['taskId']]
        request = dict(method='workspace/toolApproval', params=dict(_meta=dict(tool_name='get_event_definition')))
        self.assertTrue(approval_current(self.store, child, request))
        doc = self.store.read()
        doc['secretary']['mcpServers']['events']['enabled'] = False
        self.store.save(doc)
        self.assertFalse(approval_current(self.store, child, request))

    def test_same_request_per_role_and_provider_restores_exact_parent(self):
        created = []
        for provider in ('codex', 'codebuddy', API):
            left = self.active(self.hub, 'left-' + provider, provider)
            right = self.active(self.other, 'right-' + provider, provider)
            a, b = self.create(left), self.create(right)
            self.assertNotEqual(a['taskId'], b['taskId'])
            for owner, other, result in ((left, right, a), (right, left, b)):
                self.assertEqual(self.create(owner)['taskId'], result['taskId'])
                self.assertEqual((result['roleId'], result['provider']), (owner.role_id, provider))
                with self.assertRaises(ValueError):
                    self.call(other, 'get_agent_result', {'taskId':result['taskId']})
                with self.assertRaises(ValueError):
                    self.agents.for_secretary(other).report_to_caller(result['taskId'], owner.thread_id, '回报', 'report')
                with self.assertRaises(PermissionError):
                    self.agents.for_secretary(other).runtime_details(result['taskId'])
                with self.assertRaises(PermissionError):
                    self.agents.for_secretary(other).snapshot(self.agents.task(result['taskId']))
                self.finish(result)
                created.append((owner, result['taskId']))
        self.assertEqual(len(self.agents.list(all_roles=True)), 6)
        self.assertEqual(len(self.agents.list()), 3)
        self.assertEqual(len(self.agents.for_secretary(self.other.primary).list()), 3)
        self.agents.close()
        self.agents = self.manager()
        self.agents.start()
        for owner, ident in created:
            manager = self.agents.for_task(self.agents.task(ident))
            self.assertIs(manager.secretary, owner)
            self.assertEqual(manager.sessions[ident].role_id, owner.role_id)
            receipt = manager.report_to_caller(ident, owner.thread_id, '只给原秘书', 'report')
            self.assertEqual(receipt['status'], 'queued')
            self.assertEqual(self.store.journal.role_for(receipt['reportId']), owner.role_id)
            self.assertEqual(self.store.journal.target_for(receipt['reportId']), owner.target)
            self.assertTrue(manager.report_to_caller(ident, owner.thread_id, '只给原秘书', 'report')['deduplicated'])
            with owner.db() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE status='pending'").fetchone()[0], 1)

    def test_changing_responsibility_revokes_old_grant_not_the_history(self):
        parent = self.active(self.other, 'outgoing', 'codebuddy')
        left = self.active(self.hub, 'incoming')
        self.assertNotIn('原秘书的偏好', parent.settings()['developerInstructions'])
        self.assertEqual(self.call(parent, READ)['role'], OTHER)
        self.assertEqual(self.call(left, READ)['role'], DEFAULT)
        event = {'id':'outgoing'}
        self.assertEqual(automatic_tools(self.store, event, parent), [AUTO])
        self.assertEqual(automatic_tools(self.store, event, left), [])
        requested = lambda name: dict(method='workspace/toolApproval', params={'_meta':{'tool_name':name}})
        for name in (READ, AUTO, 'inspect_note'):
            self.assertTrue(approval_current(self.store, parent, requested(name)))
        result = self.create(parent)
        task_id = result['taskId']
        child = self.agents.sessions[task_id]
        with child.db() as db:
            db.execute("UPDATE jobs SET status='running'")
        self.assertEqual(self.call(parent, READ, caller=task_id)['role'], OTHER)
        with self.assertRaises(ValueError):
            self.call(left, READ, caller=task_id)
        doc = self.store.read()
        doc['team']['assignments'].pop('second')
        self.store.save(doc, team_change=True)
        for name in (READ, AUTO, 'inspect_note'):
            self.assertFalse(approval_current(self.store, parent, requested(name)))
        self.assertEqual(automatic_tools(self.store, event, parent), [])
        self.assertFalse(approval_current(self.store, child, requested(READ)))
        with self.assertRaises(PermissionError):
            self.call(parent, READ, caller=task_id)
        with self.assertRaises(PermissionError):
            self.call(parent, READ)
        with self.assertRaises(PermissionError):
            self.call(parent, 'send_agent_message', dict(taskId=task_id, message='补充', requestKey='more'))
        self.assertEqual(self.call(parent, 'get_agent_result', {'taskId':task_id})['taskId'], task_id)
        with self.assertRaises(ValueError):
            self.call(left, 'get_agent_result', {'taskId':task_id})

    def test_project_exclusion_survives_one_turn_and_restart_and_applies_to_reopen(self):
        left, right = self.active(self.hub, 'one'), self.active(self.other, 'two', API)
        def attempt(parent):
            try:
                return self.create(parent, project='project')
            except PermissionError:
                return None
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(attempt, [left, right]))
        self.assertEqual(sum(bool(x) for x in outcomes), 1)
        first, second = (left, right) if outcomes[0] else (right, left)
        proof = self.finish(outcomes[0] or outcomes[1])
        self.agents.close()
        self.agents = self.manager()
        self.agents.start()
        original = self.agents.for_secretary(first)
        self.assertTrue(task_lifecycle.has_open_children(original, 'secretary', first.thread_id))
        self.assertFalse(task_lifecycle.has_open_children(self.agents.for_secretary(second), 'secretary', second.thread_id))
        with self.assertRaises(PermissionError):
            self.create(second, project='project')
        with self.assertRaises(ValueError):
            task_lifecycle.confirm(self.agents.for_secretary(second), proof)
        task_lifecycle.confirm(original, proof)
        self.create(second, project='project')
        with self.assertRaises(PermissionError):
            task_lifecycle.reopen(original, proof)
        self.assertEqual(original.task(proof['taskId'])['cycle'], 1)

    def test_assignment_verification_rejects_mixed_queue_and_owner(self):
        result = self.create(self.active(self.other, 'two'))
        validate_assignments(self.directory, live=True)
        child = self.agents.sessions[result['taskId']]
        child.meta('taskOwner', json.dumps([result['taskId'], DEFAULT, None]))
        self.agents.close()
        with self.assertRaisesRegex(ValueError, '不匹配'):
            validate_assignments(self.directory, live=True)
        with self.assertRaisesRegex(ValueError, '不匹配'):
            self.manager().start()

    def interrupted_creation(self, parent, key):
        # 已分配事项 ID 和首次请求，尚未启动工作线程。
        with patch.object(AgentTasks, 'session', side_effect=OSError('模拟中断')):
            with self.assertRaisesRegex(OSError, '模拟中断'):
                self.create(parent, key)
        with self.agents.db() as db:
            ident = db.execute('SELECT id FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        self.assertEqual(self.agents.task(ident)['creating_queue'], 1)
        path = self.agents.queue_path(ident)
        path.touch()
        return ident, path

    def test_interrupted_task_schema_recovers_only_an_unpublished_empty_queue(self):
        from web.workspace import activity
        owners = {}
        for provider in ('codex', 'codebuddy', API):
            parent = self.active(self.other, 'creating-' + provider, provider)
            for stage in ('empty', 'meta'):
                ident, path = self.interrupted_creation(parent, stage)
                if stage == 'meta':
                    with closing(sqlite3.connect(path)) as db:
                        db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                owners[ident] = parent
        self.assertEqual(list(self.agents.attention(all_roles=True)), [])
        overview = activity(self.store, parent, self.agents.for_secretary(parent))
        self.assertEqual({t['taskId'] for t in overview['tasks'] if not t['rounds']}, set(owners))
        self.agents.close()
        for _ in range(2):
            validate_assignments(self.directory, live=True)
            self.agents = self.manager()
            self.agents.start()
            self.assertEqual(set(self.agents.sessions), set(owners))
            for ident, parent in owners.items():
                child = self.agents.sessions[ident]
                self.assertIs(child.agent_manager.secretary, parent)
                self.assertEqual(self.agents.task(ident)['creating_queue'], 0)
                self.assertEqual(child.snapshot()['counts'], {'pending': 1})
                self.assertEqual(child.snapshot()['jobs'][0]['id'], self.agents.initial_job_id)
            self.agents.close()

    def test_task_owner_and_first_request_survive_initialization_boundaries(self):
        parent = self.active(self.other, 'init-worker', API)
        enqueue = AgentTasks.enqueue

        def abort_after_enqueue(manager, *args):
            enqueue(manager, *args)
            raise OSError('模拟中断')

        for stage, fault in (
                ('schema', patch('sessions.log.turn_control.initialize', side_effect=OSError('模拟中断'))),
                ('thread', patch.object(ToolSession, 'meta', side_effect=OSError('模拟中断'))),
                ('enqueued', patch.object(AgentTasks, 'enqueue', abort_after_enqueue))):
            with self.subTest(stage=stage), fault, self.assertRaisesRegex(OSError, '模拟中断'):
                self.create(parent, stage)
            with self.agents.db() as db:
                ident = db.execute('SELECT id FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()[0]
            task = self.agents.task(ident)
            self.assertEqual(task['creating_queue'], 1)
            with closing(sqlite3.connect(self.agents.queue_path(ident))) as db:
                if stage == 'schema':
                    self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone())
                else:
                    owner = db.execute("SELECT value FROM meta WHERE key='taskOwner'").fetchone()
                    self.assertEqual(json.loads(owner[0]), [ident, OTHER, API])
                    self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], int(stage == 'enqueued'))
            validate_assignments(self.directory, live=True)
            manager = self.agents.for_task(task)
            with self.assertRaisesRegex(ValueError, '初始化'):
                manager.session(task, inspect_only=True)
            restored = manager.session(task)
            self.assertEqual(restored.snapshot()['counts'], {'pending': 1})
            self.assertEqual(self.agents.task(ident)['creating_queue'], 0)

    def test_unpublished_task_does_not_claim_a_partial_queue_with_records(self):
        ident, path = self.interrupted_creation(self.active(self.other, 'partial'), 'partial')
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute("INSERT INTO meta VALUES('threadId','existing')")
        self.agents.close()
        with self.assertRaises(ValueError):
            validate_assignments(self.directory, live=True)
        with self.assertRaises(ValueError):
            self.manager().start()
        self.assertEqual(self.agents.task(ident)['creating_queue'], 1)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT * FROM meta').fetchall(), [('threadId', 'existing')])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone())

    def legacy_workspace(self):
        """用单秘书配置生成旧版首次请求。测试的两种工作线程均已在 setUp 中替换。"""
        doc = self.store.read()
        doc.pop('team')
        self.directory = self.directory.parent / '旧版工作台'
        self.store = ConfigStore(self.directory / 'config.json')
        self.addCleanup(self.store.setup.connections.close)
        self.store.save(dict(doc, revision=1))
        self.hub = Conversations(self.store, registered() + [self.hub.providers[API]])
        self.addCleanup(self.hub.primary.close)
        self.addCleanup(self.hub.close)
        self.hub.primary.thread_id = self.hub.primary.meta('threadId', 'original')
        self.agents = self.manager()

    def legacy_initial(self, provider, key):
        parent = self.active(self.hub, key, provider)
        ident = self.create(parent, key)['taskId']
        child = self.agents.sessions[ident]
        # v0.14 在首次入队后才清除创建标记，尚无 taskOwner 和 _role。
        with self.agents.db() as db:
            self.assertIsNone(db.execute("SELECT json_extract(settings,'$._role') FROM tasks WHERE id=?",
                                         (ident,)).fetchone()[0])
            db.execute('UPDATE tasks SET creating_queue=1 WHERE id=?', (ident,))
        with child.db() as db:
            db.execute("DELETE FROM meta WHERE key='taskOwner'")
        return ident, child

    def test_legacy_initial_queue_recovers_before_worker_start_without_replay(self):
        self.legacy_workspace()
        original = {}
        for provider in ('codex', 'codebuddy', API):
            if provider == 'codebuddy':
                doc = self.store.read()
                doc['agentTools'][0]['subscriptionOnly'] = True
                self.store.save(doc)
            for stage in ('pending', 'local-thread') if provider != 'codex' else ('pending',):
                ident, child = self.legacy_initial(provider, provider + stage)
                with child.db() as db:
                    if stage == 'local-thread':
                        db.execute('DELETE FROM jobs')
                    initial = db.execute('SELECT event FROM jobs').fetchone()
                original[ident] = (provider, child.thread_id, initial[0] if initial else None)
        self.agents.close()
        for _ in range(2):
            validate_assignments(self.directory, live=True)
            self.agents = self.manager()
            self.assertEqual(list(self.agents.attention()), [])
            self.agents.start()
            for ident, (provider, thread, event) in original.items():
                child = self.agents.sessions[ident]
                self.assertEqual(child.thread_id, thread)
                self.assertEqual(json.loads(child.meta('taskOwner')), [ident, DEFAULT, None if provider == 'codex' else provider])
                self.assertEqual(self.agents.task(ident)['creating_queue'], 0)
                self.assertEqual(child.snapshot()['counts'], {'pending': 1})
                if event:
                    with child.db() as db:
                        self.assertEqual(db.execute('SELECT event FROM jobs').fetchone()[0], event)
            self.agents.close()

    def test_legacy_initial_queue_rejects_unrelated_or_started_work(self):
        self.legacy_workspace()
        ident, child = self.legacy_initial('codex', 'original-request')
        self.agents.close()
        manager = self.manager()
        with child.db() as db:
            original = db.execute('SELECT id,event,status,created_at FROM jobs').fetchone()
        for sql in (
                "INSERT INTO meta VALUES('threadId','chat-00000000000000000000000000000000')",
                "INSERT INTO archives VALUES('other','before','now')",
                "INSERT INTO jobs(id,event,status,created_at) VALUES('other','{}','pending','before')",
                "UPDATE jobs SET turn_id='existing'", "UPDATE jobs SET queue_version=1",
                "UPDATE jobs SET execution_config='{}'", "UPDATE jobs SET status='running'",
                "UPDATE jobs SET event=json_set(event,'$.data.callerJobId','another')",
                "UPDATE jobs SET event=json_set(event,'$.data.message','another')",
                "UPDATE jobs SET event=json_set(event,'$.data.taskCycle',2)",
                "UPDATE jobs SET event=json_set(event,'$.type','agent.report')",
                "UPDATE jobs SET event=json_set(event,'$.data.ownerReplyTo','another')"):
            with self.subTest(sql=sql), child.db() as db:
                db.execute(sql)
                db.commit()
                with self.assertRaises(ValueError):
                    validate_assignments(self.directory, live=True)
                with self.assertRaises(ValueError):
                    manager.start()
                self.assertIsNone(child.meta('taskOwner'))
                self.assertEqual(self.agents.task(ident)['creating_queue'], 1)
                db.execute('DELETE FROM meta')
                db.execute('DELETE FROM archives')
                db.execute('DELETE FROM jobs')
                db.execute('INSERT INTO jobs(id,event,status,created_at) VALUES(?,?,?,?)', tuple(original))

    def test_empty_legacy_tool_queue_requires_only_the_original_local_thread(self):
        self.legacy_workspace()
        ident, child = self.legacy_initial('codebuddy', 'local')
        self.agents.close()
        with child.db() as db:
            db.execute('DELETE FROM jobs')
            db.execute("UPDATE meta SET value='native-thread' WHERE key='threadId'")
        with self.assertRaises(ValueError):
            validate_assignments(self.directory, live=True)
        with child.db() as db:
            db.execute("UPDATE meta SET value=? WHERE key='threadId'", (child.thread_id,))
            db.execute("INSERT INTO meta VALUES('lastTurn','1')")
        with self.assertRaises(ValueError):
            self.manager().start()
        self.assertEqual(self.agents.task(ident)['creating_queue'], 1)
        self.assertIsNone(child.meta('taskOwner'))

    def test_team_initial_queue_cannot_use_legacy_recovery(self):
        ident = self.create(self.active(self.other, 'team', 'codebuddy'))['taskId']
        child = self.agents.sessions[ident]
        self.agents.close()
        with child.db() as db:
            db.execute("DELETE FROM meta WHERE key='taskOwner'")
        with self.agents.db() as db:
            db.execute('UPDATE tasks SET creating_queue=1 WHERE id=?', (ident,))
        with self.assertRaises(ValueError):
            validate_assignments(self.directory, live=True)
        with self.agents.db() as db:
            db.execute("UPDATE tasks SET settings=json_remove(settings,'$._role') WHERE id=?", (ident,))
        with self.assertRaises(ValueError):
            validate_assignments(self.directory, live=True, legacy=False)
        with self.assertRaises(ValueError):
            self.manager().start()
        self.assertIsNone(child.meta('taskOwner'))

    def test_project_cannot_contain_data_or_be_inside_it(self):
        parent = self.active(self.other, 'two')
        for path in (self.directory, self.directory.parent, self.directory / 'agents'):
            doc = self.store.read()
            doc['agentTools'][0]['projects'][0]['cwd'] = str(path)
            self.store.save(doc)
            with self.assertRaisesRegex(PermissionError, '数据目录'):
                self.create(parent, project='project')
        self.assertEqual(self.agents.list(all_roles=True), [])

    def test_nested_delegation_routes_through_its_actual_parent_and_rechecks_each_hop(self):
        parent = self.active(self.other, 'nested', API)
        outer = self.create(parent)['taskId']
        top = self.agents.sessions[outer]
        with top.db() as db:
            db.execute("UPDATE jobs SET status='running'")
        result = self.call(parent, 'read_note', dict(callerTaskId=outer, callerThreadId=top.thread_id,
            message='合成子任务', requestKey='nested'), outer)
        inner = result['taskId']
        manager = self.agents.for_secretary(parent)
        self.assertEqual(manager.report_origin(manager.task(inner)), 'nested')
        child = self.agents.sessions[inner]
        with child.db() as db:
            db.execute("UPDATE jobs SET status='running'")
            job = db.execute('SELECT * FROM jobs').fetchone()
        self.assertTrue(manager.can_submit(child, job))
        self.assertEqual(self.call(parent, READ, caller=inner)['role'], OTHER)
        doc = self.store.read()
        doc['agentTools'][0]['availableTools'].remove('reader')
        self.store.save(doc)
        self.assertFalse(manager.can_submit(child, job))
        with self.assertRaises(PermissionError):
            self.call(parent, READ, caller=inner)
        report = self.call(parent, 'report_to_caller', dict(taskId=inner, targetThreadId=top.thread_id,
            message='已完成部分的回执', requestKey='nested'), inner)
        self.assertEqual(self.store.journal.target_for(report['reportId']), outer)
        self.assertEqual(self.store.journal.role_for(report['reportId']), OTHER)
        self.assertEqual(self.agents.for_secretary(self.hub.primary).list(), [])
        with top.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE status='running'")
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (report['reportId'],))
            inbound = db.execute("SELECT * FROM jobs WHERE status='running'").fetchone()
        self.assertTrue(manager.can_submit(top, inbound))
        upstream = self.call(parent, 'report_to_caller', dict(taskId=outer, targetThreadId=parent.thread_id,
            message='合成汇总', requestKey='aggregate'), outer)
        self.assertEqual(self.store.journal.target_for(upstream['reportId']), parent.target)
        with parent.db() as db:
            data = db.execute('SELECT event FROM jobs WHERE id=?', (upstream['reportId'],)).fetchone()
        self.assertEqual(json.loads(data[0])['data']['callerJobId'], 'nested')

    def local_server(self):
        server = make_server(self.store, None, 0, self.hub.primary, self.agents, 'test')
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def task_request(self, server, document=None):
        client = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
        headers = {'Content-Type':'application/json', 'X-Event-Config':'1', 'X-Secretary-Role':OTHER,
                   'Origin':f'http://127.0.0.1:{server.server_port}', 'Sec-Fetch-Site':'same-origin'}
        try:
            if document is None:
                client.request('GET', '/api/agent-tasks', headers=headers)
            else:
                client.request('POST', '/api/agent-tasks/respond', json.dumps(document).encode(), headers)
            response = client.getresponse()
            return response.status, json.load(response)
        finally:
            client.close()

    def test_revoked_delegate_approval_is_visible_and_only_decline_consumes_it(self):
        server = self.local_server()
        for provider in ('codex', 'codebuddy', API):
            with self.subTest(provider=provider):
                doc = self.store.read()
                doc['team']['assignments']['second'] = OTHER
                self.store.save(doc, team_change=True)
                self.other.select(provider)
                parent = self.active(self.other, 'approval-' + provider, provider)
                item = self.create(parent)
                child = self.agents.sessions[item['taskId']]
                child.thread_id, child.turn_id = 'worker', 'approved-turn'
                self.addCleanup(setattr, child, 'turn_id', None)
                with child.db() as db:
                    db.execute("UPDATE jobs SET status='running'")
                    job = db.execute("SELECT * FROM jobs").fetchone()
                params = dict(threadId=child.thread_id, turnId=child.turn_id,
                              _meta=dict(tool_name='read_note', tool_params={}))
                if provider == 'codex':
                    method = 'mcpServer/elicitation/request'
                    params.update(serverName='secretary_events', mode='form',
                                  requestedSchema=dict(type='object', properties={}))
                    params['_meta']['codex_approval_kind'] = 'mcp_tool_call'
                    send = self.enterContext(patch.object(child, 'send'))
                else:
                    method = 'workspace/toolApproval'
                    turn = self.enterContext(ToolTurn(child, job, child.settings(), threading.Event()))
                    child.active_turn = turn
                    turn.started = True
                    turn.requests['review'] = [threading.Event(), False]
                child.requests['review'] = dict(id='review', method=method, params=params)
                request = dict(taskId=item['taskId'], cycle=item['cycle'], selection=self.other.selection,
                               requestId='review', response=dict(threadId=child.thread_id, turnId=child.turn_id,
                                                                   tool='read_note', decision='accept'))
                code, tasks = self.task_request(server)
                self.assertEqual(code, 200, tasks)
                task = next(t for t in tasks if t['taskId']==item['taskId'])
                self.assertNotIn('revoked', task['requests'][0])
                child.requests['allowed'] = dict(child.requests['review'], id='allowed')
                if provider != 'codex':
                    turn.requests['allowed'] = [threading.Event(), False]
                code, body = self.task_request(server, dict(request, requestId='allowed'))
                self.assertEqual(code, 200, body)
                self.assertNotIn('allowed', child.requests)
                if provider == 'codex':
                    send.assert_called_once_with(dict(id='allowed', result=dict(action='accept', content={})))
                    send.reset_mock()
                else:
                    self.assertTrue(turn.requests['allowed'][0].is_set())
                    self.assertTrue(turn.requests['allowed'][1])
                doc = self.store.read()
                doc['team']['assignments'].pop('second')
                self.store.save(doc, team_change=True)
                # 按旧页面同意也必须重新核实，不能等待刷新或在实际工具执行时才发现。
                code, body = self.task_request(server, request)
                self.assertEqual(code, 403, body)
                self.assertIn('review', child.requests)
                if provider == 'codex':
                    send.assert_not_called()
                else:
                    self.assertFalse(turn.requests['review'][0].is_set())
                code, tasks = self.task_request(server)
                self.assertEqual(code, 200, tasks)
                task = next(t for t in tasks if t['taskId']==item['taskId'])
                self.assertTrue(task['requests'][0]['revoked'])
                warning = next(t for t in self.agents.attention(all_roles=True) if t['taskId']==item['taskId'])
                self.assertEqual(warning['requests'], [dict(id='review', method=method, revoked=True)])
                self.assertNotIn('revoked', child.requests['review'])
                request['response']['decision'] = 'decline'
                code, body = self.task_request(server, request)
                self.assertEqual(code, 200, body)
                self.assertNotIn('review', child.requests)
                if provider == 'codex':
                    send.assert_called_once_with(dict(id='review', result=dict(action='decline', content=None)))
                else:
                    self.assertTrue(turn.requests['review'][0].is_set())
                    self.assertFalse(turn.requests['review'][1])
                child.turn_id = None

    def test_native_requests_cannot_grant_local_access_to_a_team_delegate(self):
        self.other.select('codex')
        parent = self.active(self.other, 'approval-native')
        item = self.create(parent)
        server = self.local_server()
        child = self.agents.sessions[item['taskId']]
        send = self.enterContext(patch.object(child, 'send'))
        for action in ('commandExecution', 'fileChange', 'permissions'):
            with self.subTest(action=action):
                method = 'item/' + action + '/requestApproval'
                child.requests[action] = dict(id=action, method=method, params={'permissions':{'network':{'enabled':True}}})
                request = dict(taskId=item['taskId'], cycle=item['cycle'], selection=self.other.selection,
                               requestId=action, decision='accept')
                self.assertFalse(approval_current(self.store, child, child.requests[action]))
                code, body = self.task_request(server, request)
                self.assertEqual(code, 403, body)
                send.assert_not_called()
                self.assertIn(action, child.requests)
                code, body = self.task_request(server, dict(request, decision='decline'))
                self.assertEqual(code, 200, body)
                denied = dict(permissions={}, scope='turn') if action == 'permissions' else dict(decision='decline')
                send.assert_called_once_with(dict(id=action, result=denied))
                send.reset_mock()

    def test_bridge_uses_session_identity_and_ignores_the_current_browser_role(self):
        left = self.active(self.hub, 'left')
        right = self.active(self.other, 'right')
        a, b = self.create(left), self.create(right)
        server = self.local_server()

        def get(token, role, name, args):
            client = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                client.request('POST', '/api/agent-tools/call', json.dumps(dict(name=name, arguments=args)).encode(),
                               {'Content-Type':'application/json', 'Authorization':'Bearer '+token,
                                'X-Event-Config':'1', 'X-Secretary-Role':role})
                response = client.getresponse()
                return response.status, json.load(response)
            finally:
                client.close()

        for owner, other, result, forbidden in ((left,right,a,b), (right,left,b,a)):
            token = owner.agent_bridge['token']
            code, item = get(token, other.role_id, 'get_agent_result', {'taskId':result['taskId']})
            self.assertEqual(code, 200, item)
            self.assertEqual(item['roleId'], owner.role_id)
            code, item = get(token, other.role_id, 'get_agent_result', {'taskId':forbidden['taskId']})
            self.assertNotEqual(code, 200)
            self.assertNotIn('result', item)
            child = self.agents.sessions[result['taskId']]
            with child.db() as db:
                db.execute("UPDATE jobs SET status='running'")
            code, item = get(child.agent_bridge['token'], other.role_id, READ, {})
            self.assertEqual(code, 200, item)
            self.assertEqual(item['role'], owner.role_id)

    def test_queued_delegation_loses_permission_on_every_assistant(self):
        workers = []
        for key in ('codex', 'codebuddy', API):
            parent = self.active(self.other, 'check-' + key, key)
            task = self.create(parent)['taskId']
            child = self.agents.sessions[task]
            with child.db() as db:
                job = db.execute("SELECT * FROM jobs WHERE status='pending'").fetchone()
            self.assertTrue(child.delegation_current(job))
            workers.append((child, job))
        doc = self.store.read()
        doc['team']['assignments'].pop('second')
        self.store.save(doc, team_change=True)
        for child, job in workers:
            self.assertFalse(child.delegation_current(job))
            if isinstance(child, AgentSession):
                with patch.object(child, 'prepare_thread'), patch.object(child, 'rpc') as rpc:
                    child.process_job(job, child.settings())
                    rpc.assert_not_called()
            else:
                with child.db() as db:
                    self.assertIsNone(child._next_job(db))
            self.assertEqual(child.snapshot()['counts'], {'pending':1})

    def test_queued_delegation_warning_tracks_the_original_job_and_clears_on_resume_or_cancel(self):
        from configuration import ConfigurationConflict
        from web.workspace import workspace
        workers = []
        for key in ('codex', 'codebuddy', API):
            parent = self.active(self.other, 'waiting-' + key, key)
            task = self.create(parent, **({'project':'project'} if key == API else {}))
            child = self.agents.sessions[task['taskId']]
            self.call(parent, 'send_agent_message', dict(taskId=task['taskId'], message='待补充', requestKey='more'))
            workers.append((parent, child, task))
        doc = self.store.read()
        doc['team']['assignments'].pop('second')
        self.store.save(doc, team_change=True)
        for parent, child, task in workers:
            with child.db() as db:
                first = db.execute('SELECT * FROM jobs ORDER BY rowid LIMIT 1').fetchone()
                if isinstance(child, AgentSession):
                    self.assertFalse(child.delegation_current(first))
                else:
                    self.assertIsNone(child._next_job(db))
            view = parent.agent_manager.snapshot(parent.agent_manager.task(task['taskId']), read_only=True)
            self.assertEqual(view['blockedReason'], 'delegation')
            self.assertEqual(view['jobId'], first['id'])
            self.assertIn('授权', view['error'])
            self.assertEqual((view['status'], view['taskStatus']), ('pending', 'open'))
            self.assertEqual(child.snapshot()['counts'], {'pending':2})
        self.assertFalse(list(self.agents.attention()))
        alerts = list(self.agents.attention(all_roles=True))
        self.assertEqual({r['provider'] for r in alerts}, {'codex', 'codebuddy', API})
        for alert in alerts:
            self.assertEqual((alert['blockedReason'], alert['jobId'], alert['status']),
                             ('delegation', self.agents.initial_job_id, 'pending'))
        other = self.active(self.hub, 'blocked-project')
        with self.assertRaisesRegex(PermissionError, '占用'):
            self.create(other, project='project')
        parent, child, task = workers[-1]
        stop = dict(op='stop', task=task['taskId'], id=self.agents.initial_job_id, queueVersion=0)
        with self.assertRaises(ConfigurationConflict):
            workspace(stop, self.store, other, other.agent_manager, None)
        with self.assertRaises(ConfigurationConflict):
            workspace(dict(stop, queueVersion=1), self.store, parent, parent.agent_manager, None)
        self.assertEqual(workspace(stop, self.store, parent, parent.agent_manager, None), {'status':'stopped'})
        self.assertEqual(child.snapshot()['counts'], {'pending': 1, 'stopped': 1})
        self.assertEqual(len(list(self.agents.attention(all_roles=True))), 2)
        with self.assertRaisesRegex(PermissionError, '占用'):
            self.create(other, project='project')
        doc = self.store.read()
        doc['team']['assignments']['second'] = OTHER
        self.store.save(doc, team_change=True)
        for parent, child, task in workers:
            with child.db() as db:
                pending = db.execute("SELECT * FROM jobs WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
                if isinstance(child, AgentSession):
                    self.assertTrue(child.delegation_current(pending))
                else:
                    self.assertEqual(child._next_job(db)['id'], pending['id'])
            view = parent.agent_manager.snapshot(parent.agent_manager.task(task['taskId']), read_only=True)
            self.assertFalse(view.get('blockedReason'))
            self.assertFalse(view['error'])
        self.assertFalse(list(self.agents.attention(all_roles=True)))

    def test_running_call_returns_to_original_provider_after_move_and_pause(self):
        parent = self.active(self.other, 'source', 'codebuddy')
        worker = self.create(parent)
        manager = self.agents.for_secretary(parent)
        before = self.store.read()
        current = self.store.read()
        current['team']['assignments'] = {}
        current['team']['roles'][1].update(name='新名称', paused=True, automationProvider=API)
        self.store.save(current, team_change=True)
        self.finish(worker)
        report = manager.report_to_caller(worker['taskId'], parent.thread_id, '合成回报', 'after-transfer')
        self.assertEqual(report['status'], 'queued')
        self.assertEqual(report['matchedSubscriptions'], ['second-return'])
        self.assertEqual(self.store.journal.target_for(report['reportId']), parent.target)
        self.assertEqual(self.store.journal.role_for(report['reportId']), OTHER)
        with self.store.journal.db() as db:
            at = db.execute('SELECT revision FROM inbox WHERE id=?', (report['reportId'],)).fetchone()[0]
        self.assertEqual(at, before['revision'])
        with parent.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE status='running'")
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (report['reportId'],))
        result = self.call(parent, 'get_agent_result', dict(taskId=worker['taskId']))
        self.assertEqual(result['result'], '合成结果')
        with self.assertRaises(PermissionError):
            self.call(parent, 'send_agent_message', dict(taskId=worker['taskId'], requestKey='again', message='继续'))

    def test_codebuddy_and_model_api_recheck_scope_after_automatic_approval(self):
        for provider in ('codebuddy', API):
            doc = self.store.read()
            doc['team']['assignments']['second'] = OTHER
            self.store.save(doc, team_change=True)
            session = self.active(self.other, 'approved-' + provider, provider)
            session.turn_id = 'synthetic'
            with session.db() as db:
                job = db.execute("SELECT * FROM jobs WHERE status='running'").fetchone()
            with ToolTurn(session, job, session.settings(), threading.Event()) as turn:
                turn.started = True
                args = {'type':'manual.request'}
                self.assertTrue(turn.confirm('get_event_definition', args))
                turn.invoke('get_event_definition', args)
                self.assertTrue(turn.confirm(READ, {}))
                self.assertEqual(turn.invoke(READ, {})['role'], OTHER)
                self.assertTrue(turn.automatic(AUTO))
                self.assertTrue(turn.confirm(AUTO, {}))
                doc = self.store.read()
                doc['team']['assignments'].pop('second')
                self.store.save(doc, team_change=True)
                with self.assertRaises(PermissionError):
                    turn.invoke(AUTO, {})
            session.turn_id = None

    def test_control_approval_and_reopening_check_owner_before_changing_cycle(self):
        left = self.active(self.hub, 'left')
        right = self.active(self.other, 'right')
        item = self.create(right)
        request = dict(method='mcpServer/elicitation/request', params=dict(serverName='secretary_events',
            _meta=dict(tool_name='get_agent_result', tool_params=json.dumps({'taskId':item['taskId']}))))
        self.assertTrue(approval_current(self.store, right, request))
        self.assertFalse(approval_current(self.store, left, request))
        proof = self.finish(item)
        manager = self.agents.for_secretary(right)
        child = manager.sessions[item['taskId']]
        task_lifecycle.confirm(manager, proof)
        child.meta('taskOwner', json.dumps([item['taskId'], DEFAULT, None]))
        with self.assertRaisesRegex(ValueError, '不匹配'):
            task_lifecycle.reopen(manager, proof)
        self.assertEqual(manager.task(item['taskId'])['cycle'], 1)
