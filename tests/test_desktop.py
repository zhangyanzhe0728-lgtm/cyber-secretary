"""打包版与源码版的共用约束。只使用合成记录、临时密钥和回环服务。"""
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.util
from io import BytesIO, StringIO
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

import desktop
from desktop import launcher, releases, storage
from desktop.lease import exclusive, InUse
from desktop.service import Maintenance, allowed_while_paused
from configuration import ConfigStore
from integrations.dingtalk_messages import DingTalkMessages
from sessions.agents import AgentTasks
from sessions.agent_cli import ConnectionIssue, registered
from sessions.conversations import Conversations
from sessions.model_api import ModelAccess


class Workspace(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='工作台 fixture ')
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.home = self.folder / '本机'
        self.old = self.folder / 'v013'
        self.old.mkdir()
        (self.old / 'main.py').touch()
        self.data = self.old / 'data'
        self.cfg = ConfigStore(self.data / 'config.json')
        self.chats = Conversations(self.cfg, registered())
        self.tasks = AgentTasks(self.cfg, self.data)
        DingTalkMessages(self.cfg, self.data)
        self.box = self.cfg.mailbox
        self.addCleanup(self.chats.primary.close)
        self.addCleanup(self.chats.close)
        (self.data / 'conversations/codebuddy/secretary.lock').touch()

    def send(self):
        return self.box.send('sub', 'origin', 'source', dict(kind='notice', requestKey='req', purpose='test',
                                                             caseKey='id', title='消息', body='正文'), update_notice=True)

    def initialize(self):
        self.active = self.home / 'workspaces' / ('a'*24)
        shutil.copytree(self.data, self.active)
        (self.active / '.managed').touch()
        self.current = dict(version=desktop.VERSION, data=self.active.name, build='build-bbbbbbbb',
                            previous=None, paused=False, result='idle')
        (self.home / 'work').mkdir()

    def import_data(self):
        found = storage.inspect_old(self.old, self.home)
        return launcher.plan(self.home, self.current, dict(action='import', root=found['root'],
                                                           fingerprint=found['version']))

    def test_other_writer_including_alternate_path_and_subprocess(self):
        with exclusive(self.data):
            with self.assertRaises(InUse):
                ConfigStore(self.data / '..' / 'data/config.json')
            code = ('from desktop.lease import exclusive, InUse\nfrom pathlib import Path\nimport sys\n'
                    'try:\n with exclusive(Path(sys.argv[1])):sys.exit(2)\nexcept InUse:sys.exit(0)\n')
            self.assertEqual(0, subprocess.run([sys.executable, '-B', '-c', code, str(self.data)],
                             cwd=Path(__file__).resolve().parents[1], timeout=20).returncode)
        with exclusive(self.data):
            pass

    def test_stale_store_must_not_overwrite_changes_or_reset_revision(self):
        other = ConfigStore(self.data / 'config.json')
        doc = self.cfg.read()
        doc['secretary']['developerInstructions'] = '合成配置'
        self.cfg.save(doc)
        with self.assertRaises(ValueError):
            other.save(other.read())
        self.assertEqual(ConfigStore(self.data / 'config.json').read()['secretary']['developerInstructions'], '合成配置')
        (self.data / 'config.json').write_text(json.dumps(other.read()), 'utf-8')
        with self.assertRaisesRegex(ValueError, '版本'):
            storage.inspect_old(self.old, self.home)

    def test_legacy_guard_checks_original_running_even_when_defaults_disabled(self):
        lock = self.data / 'conversations/codebuddy/secretary.lock'
        with closing(sqlite3.connect(lock)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            with self.assertRaises(InUse):
                storage.inspect_old(self.old, self.home)
            with self.assertRaises(InUse):
                ConfigStore(self.cfg.path)
            with self.assertRaises(InUse):
                self.cfg.save(self.cfg.read())
            import main
            with patch.object(main, 'serve') as serve, patch.object(sys, 'argv', [
                    'main.py', '--config', str(self.cfg.path), '--port', '0']), patch('sys.stderr', StringIO()):
                with self.assertRaises(SystemExit):
                    main.main()
                serve.assert_not_called()
        lock.unlink()
        with self.assertRaisesRegex(ValueError, '停机'):
            storage.inspect_old(self.old, self.home)

    def test_only_the_store_owning_the_running_queue_can_commit(self):
        other = ConfigStore(self.cfg.path)
        with patch.object(self.chats.sessions['codebuddy'].worker, 'start'):
            self.chats.start()
            with self.assertRaises(InUse):
                other.save(other.read())
            with self.assertRaises(InUse):
                ConfigStore(self.cfg.path)
            self.cfg.save(self.cfg.read())
            self.assertEqual(self.cfg.read()['revision'], 2)
            self.chats.close()
        self.assertFalse(self.cfg.queue_leases)
        self.assertEqual(ConfigStore(self.cfg.path).read()['revision'], 2)

    def test_snapshot_keeps_records_and_does_not_copy_credentials_or_runtime_leases(self):
        self.initialize()
        self.send()
        marker = self.old / '.local' / 'login'
        marker.parent.mkdir()
        marker.write_bytes(b'private-fixture')
        (self.data / 'records').mkdir()
        (self.data / 'records' / 'project-journal').write_bytes(b'journal')
        note = self.data / 'records/project-journal'
        os.utime(note, (1689906000, 1689906000))
        if os.name == 'posix':
            note.chmod(0o751)
        (self.data / 'records' / 'example.sqlite3').write_bytes(b'attachment')
        preview = storage.inspect_old(self.old, self.home)
        self.assertEqual(1, preview['summary']['mail'])
        again = storage.inspect_old(self.old, self.home)
        self.assertEqual(preview, again)
        state = self.import_data()
        self.assertTrue(state['paused'])
        new = launcher.checked_data(self.home, state)
        self.assertEqual(1, storage.summary(new)['mail'])
        self.assertFalse((new / '.local').exists())
        self.assertFalse((new / 'conversations/codebuddy/secretary.lock').exists())
        self.assertEqual((new / 'records/project-journal').read_bytes(), b'journal')
        self.assertEqual((new / 'records/project-journal').stat().st_mtime_ns, note.stat().st_mtime_ns)
        if os.name == 'posix':
            self.assertEqual((new / 'records/project-journal').stat().st_mode & 0o777, 0o700)
        self.assertEqual((new / 'records/example.sqlite3').read_bytes(), b'attachment')
        self.assertEqual(storage.summary(self.active)['mail'], 0)
        with self.assertRaisesRegex(ValueError, '安装版'):
            ConfigStore(new / 'config.json')
        with storage.legacy(self.data), self.assertRaises(InUse):
            launcher.plan(self.home, state, dict(action='resume'))
        (self.data / 'records/project-journal').write_bytes(b'later')
        with self.assertRaisesRegex(ValueError, '变化'):
            launcher.plan(self.home, state, dict(action='resume'))
        restored = launcher.plan(self.home, state, dict(action='undo'))
        self.assertEqual(restored['data'], self.current['data'])
        self.assertEqual(restored['backup'], state['data'])
        self.assertFalse(restored['paused'])
        self.assertEqual((new / 'records/project-journal').read_bytes(), b'journal')

    def test_no_merge_into_used_workspace_or_after_stale_preview(self):
        self.initialize()
        before = storage.inspect_old(self.old, self.home)
        self.send()
        with self.assertRaisesRegex(ValueError, '变化'):
            launcher.plan(self.home, self.current, dict(action='import', root=str(self.data),
                                                        fingerprint=before['version']))
        for path in (self.active / 'records', self.active / 'guides'):
            path.mkdir()
            with self.assertRaisesRegex(ValueError, '已有数据'):
                self.import_data()
            path.rmdir()
        shutil.copyfile(self.data / 'config.mail.sqlite3', self.active / 'config.mail.sqlite3')
        with self.assertRaisesRegex(ValueError, '已有数据'):
            self.import_data()

    def test_foreign_links_and_partial_database_are_rejected(self):
        path = self.data / 'config.mail.sqlite3-wal'
        path.write_bytes(b'incomplete')
        with self.assertRaisesRegex(ValueError, '未合并'):
            storage.inspect_old(self.old, self.home)
        path.unlink()
        other = self.folder / 'other'
        other.write_bytes(b'unchanged')
        os.link(other, self.data / 'copy')
        with self.assertRaisesRegex(ValueError, '链接'):
            storage.inspect_old(self.old, self.home)
        with self.assertRaises(ValueError):
            storage.validate_workspace(self.data)
        self.assertEqual(other.read_bytes(), b'unchanged')

    def test_notification_preferences_are_not_an_empty_workspace(self):
        with self.box.db() as db:
            db.execute("INSERT INTO preferences VALUES('desktop',1)")
        with self.assertRaisesRegex(ValueError, '已有数据'):
            storage.ensure_empty(self.data)

    def test_incomplete_or_occupied_workspaces_never_become_new(self):
        self.initialize()
        with self.assertRaisesRegex(ValueError, '记录缺失'):
            launcher.initial(self.home, self.folder)
        storage.atomic_json(self.home / 'current.json', self.current)
        (self.active / 'secretary.sqlite3').unlink()
        with self.assertRaises(FileNotFoundError):
            launcher.initial(self.home, self.folder)
        self.assertFalse((self.active / 'secretary.sqlite3').exists())
        with self.assertRaises(ValueError):
            launcher.data_path(self.home, '../elsewhere')
        with self.assertRaises(ValueError):
            launcher.version_path(self.home, 'build-../../secret')
        with self.assertRaises(ValueError):
            launcher.checked_data(self.home, dict(self.current, paused=True))

    def test_copy_fails_before_low_space_and_after_interrupted_copy_without_switch(self):
        self.initialize()
        storage.atomic_json(self.home / 'current.json', self.current)
        with patch.object(shutil, 'disk_usage', return_value=SimpleNamespace(free=1)):
            with self.assertRaisesRegex(ValueError, '空间'):
                self.import_data()
        before = storage.inventory(self.data)
        with patch.object(shutil, 'copyfileobj', side_effect=OSError('停电')):
            with self.assertRaises(OSError):
                self.import_data()
        self.assertEqual(storage.inventory(self.data), before)
        self.assertEqual(launcher.initial(self.home, self.folder), self.current)
        self.assertEqual(0, storage.summary(self.active)['events'])

    def test_last_gate_checks_all_queues_including_other_assistant(self):
        for session in self.chats.sessions.values():
            for status in ('pending', 'running', 'uncertain'):
                with session.db() as db:
                    db.execute("INSERT OR REPLACE INTO jobs(id,event,status,created_at) VALUES('job','{}',?,'now')",
                               (status,))
                with self.assertRaisesRegex(ValueError, '原会话'):
                    storage.check_idle(self.data)
            with session.db() as db:
                db.execute("UPDATE jobs SET status='completed'")
        storage.check_idle(self.data)
        task = 'c' * 32
        with self.tasks.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at)
                          VALUES(?,'tool','key','','original','{}','','','now')""", (task,))
        with self.assertRaisesRegex(ValueError, '受托事项'):
            storage.check_idle(self.data)
        with self.tasks.db() as db:
            proof = dict(taskId=task, cycle=1, jobId=AgentTasks.initial_job_id, threadId='thread')
            db.execute("INSERT INTO task_completions VALUES(?,1,?)", (task, json.dumps(proof)))
        with self.assertRaises(FileNotFoundError):
            storage.check_idle(self.data)
        queue = self.data / 'agents' / task / 'secretary.sqlite3'
        queue.parent.mkdir()
        shutil.copyfile(self.data / 'secretary.sqlite3', queue)
        with self.assertRaisesRegex(ValueError, '秘书会话目录'):
            storage.check_idle(self.data)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute("DELETE FROM meta WHERE key='secretaryTarget'")  # 兼容缺少身份字段的旧版受托队列
        with self.assertRaisesRegex(ValueError, '原始请求'):
            storage.check_idle(self.data)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute("INSERT INTO meta(key,value) VALUES('threadId','thread')")
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES(?,?,'completed','now')",
                       (AgentTasks.initial_job_id, json.dumps(dict(data=dict(message='original')))))
        storage.check_idle(self.data)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute("UPDATE meta SET value='wrong' WHERE key='threadId'")
        with self.assertRaisesRegex(ValueError, '完成凭据'):
            storage.check_idle(self.data)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute("DELETE FROM meta WHERE key='threadId'")
            db.execute("UPDATE jobs SET status='stopped' WHERE id=?", (AgentTasks.initial_job_id,))
        with self.tasks.db() as db:
            db.execute("UPDATE task_completions SET receipt=?", (json.dumps(dict(proof, threadId=None, confirmedBy='owner')),))
        storage.check_idle(self.data)
        self.initialize()
        (self.active / queue.relative_to(self.data)).unlink()
        with self.assertRaises(FileNotFoundError):
            launcher.checked_data(self.home, self.current)

    def test_only_unpublished_queues_can_finish_initializing_after_an_interruption(self):
        from sessions.model_store import Endpoint
        store = self.chats.models.store
        with patch.object(store.vault, 'write'):
            key = store.save(Endpoint('custom', 'https://model.example/v1', 'demo'), 'example-only', False, 50, 100)
        storage.validate_history(self.data)
        other = Conversations(self.cfg, registered())
        other.close()
        other.primary.close()
        storage.validate_history(self.data)
        queue = self.data / 'conversations' / key / 'secretary.sqlite3'
        original = queue.read_bytes()
        queue.unlink()
        with self.assertRaises(FileNotFoundError):
            storage.validate_history(self.data)
        shutil.copyfile(self.data / 'secretary.sqlite3', queue)
        with self.assertRaisesRegex(ValueError, '历史队列'):
            storage.validate_history(self.data)
        queue.write_bytes(original)
        with self.tasks.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at,creating_queue)
                          VALUES(?,'tool','key','','original','{}','','','now',1)""", ('b'*32,))
        storage.validate_history(self.data)
        with self.assertRaisesRegex(ValueError, '受托事项'):
            storage.check_idle(self.data)
        with self.tasks.db() as db:
            db.execute('UPDATE tasks SET creating_queue=0')
        with self.assertRaises(FileNotFoundError):
            storage.validate_history(self.data)

    def test_team_transition_defers_unfinished_sensitive_work_and_protects_rollback(self):
        from web.workspace import workspace
        from configuration import ConfigurationConflict
        self.tasks.secretary = self.chats.primary
        before = self.cfg.read()
        request = dict(op='team', action='save', roleId='', name='新秘书', instructions='',
                       automationProvider='codex', paused=False, revision=before['revision'])
        def create():
            with patch.object(self.chats.primary.first_use, 'handle', return_value={'phase':'ready'}):
                return workspace(request, self.cfg, self.chats.primary, self.tasks, None)
        with self.tasks.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at)
                          VALUES(?,'tool','key','root','sample',?,'','','now')""",
                       ('a'*32, json.dumps({'cwd': str(self.data.parent)})))
        with self.assertRaisesRegex(PermissionError, '重叠'):
            create()
        self.assertEqual(self.cfg.read(), before)
        with self.tasks.db() as db:
            db.execute('DELETE FROM tasks')
        with self.chats.primary.db() as db:
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('original','{}','running','now')")
        with self.assertRaises(ConfigurationConflict):
            create()
        self.assertEqual(self.cfg.read(), before)
        with self.chats.primary.db() as db:
            db.execute("UPDATE jobs SET status='completed'")
        rid = create()['savedId']
        self.assertIn(rid, self.chats.roles)
        with self.chats.primary.db() as db:
            self.assertEqual(db.execute('SELECT id FROM jobs').fetchall()[0][0], 'original')
        self.initialize()
        self.current['previous'] = 'build-aaaaaaaa'
        with patch.object(launcher, 'version_path', return_value=self.folder), \
                patch.object(launcher, 'bundle_info', return_value={'version':'0.14.0'}), \
                patch.object(launcher, 'snapshot') as snapshot:
            with self.assertRaisesRegex(ValueError, '分工'):
                launcher.plan(self.home, self.current, {'action':'rollback'})
            snapshot.assert_not_called()
        storage.validate_history(self.active)

    def rollback_service(self, target='0.15.0'):
        self.initialize()
        self.current['previous'] = 'build-aaaaaaaa'
        (self.home / 'versions' / self.current['previous']).mkdir(parents=True)
        storage.atomic_json(self.home / 'current.json', self.current)
        for module in (launcher, releases):
            self.enterContext(patch.object(module, 'bundle_info', return_value={'version': target}))
        service = Maintenance(self.home, self.current, StringIO())
        service.root, service.server = self.active, Mock()
        service.config = ConfigStore(self.active / 'config.json', leased=True)
        service.chats = Conversations(service.config, registered())
        self.addCleanup(service.chats.primary.close)
        self.addCleanup(service.chats.close)
        return service

    def test_rollback_checks_configured_capabilities_before_preview_or_copy(self):
        from events.impl.voice import KIND, LOCAL, REQUEST
        service = self.rollback_service()
        original = service.config.read()
        source = dict(id='fixture', kind=KIND, name='合成查询', config=dict(
            subscriptionId='sample', phrases='查进度', showNumber='no', stateLabels='{}'))
        for label, fields in (
                ('配对设备事件源', dict(sources=original['sources'] + [source])),
                ('语音状态查询工具', dict(extensions=dict(local=[LOCAL]))),
                ('语音查询事件规则', dict(eventHandlingRules={REQUEST: []}))):
            with self.subTest(label=label), patch.object(launcher, 'snapshot') as copy:
                doc = dict(original, revision=service.config.published_revision, **fields)
                service.config.save(doc)
                before = storage.inventory(self.active)
                with self.assertRaisesRegex(ValueError, label):
                    service.handle({'action': 'previous'}, service.instance)
                with self.assertRaisesRegex(ValueError, label):
                    launcher.plan(self.home, self.current, {'action': 'rollback'})
                copy.assert_not_called()
                self.assertIsNone(service.ticket)
                self.assertIsNone(service.command)
                self.assertEqual(storage.inventory(self.active), before)
                self.assertEqual(list(self.active.parent.iterdir()), [self.active])
                self.assertEqual(json.loads((self.home / 'current.json').read_text('utf-8')), self.current)
                launcher.require_compatible(self.active, '0.16.0')

    def test_rollback_rechecks_changes_at_shutdown_even_with_an_older_launcher(self):
        from events.impl.voice import LOCAL
        service = self.rollback_service()
        ticket = service.handle({'action': 'previous'}, service.instance)['ticket']
        doc = service.config.read()
        doc['extensions']['local'].append(LOCAL)
        service.config.save(doc)
        before = storage.inventory(self.active)
        with self.assertRaisesRegex(ValueError, '语音状态查询工具'):
            service.handle(dict(action='rollback', ticket=ticket), service.instance)
        service.server.shutdown.assert_not_called()
        self.assertIsNone(service.command)
        self.assertFalse(getattr(service.config.journal, 'draining', False))
        self.assertEqual(storage.inventory(self.active), before)
        with self.assertRaisesRegex(ValueError, '过期'):
            service.handle(dict(action='rollback', ticket=ticket), service.instance)

        # 旧版能读取普通说明和已支持的工具。保留过往语音配置版本也不影响当前回退。
        doc = service.config.read()
        doc['secretary']['developerInstructions'] = 'voice.requested 和 voice_status 是说明文字'
        doc['extensions']['local'] = ['send_inbox_message']
        service.config.save(doc)
        ticket = service.handle({'action': 'previous'}, service.instance)['ticket']
        result = service.handle(dict(action='rollback', ticket=ticket), service.instance)
        self.assertTrue(result['switching'])
        self.assertEqual(service.command, {'action': 'rollback'})
        planned = launcher.plan(self.home, self.current, service.command)
        self.assertEqual(planned['version'], '0.15.0')
        self.assertEqual(planned['backup'], self.active.name)
        copy = launcher.data_path(self.home, planned['data'])
        self.assertEqual(storage.summary(copy), storage.summary(self.active))

    def test_reopening_legacy_workspace_before_activation_cannot_start_imported_tasks(self):
        self.initialize()
        state = self.import_data()
        resumed = launcher.plan(self.home, state, {'action':'resume'})
        storage.atomic_json(self.home / 'current.json', state)
        process = Mock(stdin=StringIO(), poll=Mock(return_value=None), _activated=False)
        ready = dict(instance='new', port=1234)
        with patch.object(launcher, 'wait_ready', return_value=ready), storage.legacy(self.data):
            with self.assertRaises(InUse):
                launcher.activate(self.home, process, ready, resumed)
        self.assertFalse(process._activated)
        self.assertEqual(process.stdin.getvalue(), '')
        self.assertTrue(json.loads((self.home / 'current.json').read_text('utf-8'))['paused'])

    def test_source_recovery_never_replays_a_lost_original_request(self):
        ident = 'b' * 32
        with self.tasks.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at,creating_queue)
                          VALUES(?,'tool','key','','original','{}','','','now',1)""", (ident,))
        storage.validate_assignments(self.data, live=True)
        with patch('sessions.agents.AgentSession.start') as start:
            self.tasks.start()
            start.assert_called_once()
            session = self.tasks.sessions[ident]
            with session.db() as db:
                self.assertEqual(db.execute("UPDATE jobs SET status='completed'").rowcount, 1)
            self.tasks.close()
            storage.validate_assignments(self.data, live=True)
            (self.data / 'agents' / ident / 'secretary.sqlite3').unlink()
            with self.assertRaises(FileNotFoundError):
                storage.validate_assignments(self.data, live=True)
            with self.assertRaisesRegex(ValueError, '阻止自动重发'):
                AgentTasks(self.cfg, self.data).start()
            start.assert_called_once()

    def test_disk_full_on_first_write_does_not_strand_an_empty_workspace(self):
        self.home.mkdir()
        with patch.object(launcher, 'prepare_program', return_value=Path('build-aaaaaaaa')):
            with patch.object(storage.os, 'replace', side_effect=OSError('disk full')), self.assertRaises(OSError):
                launcher.initial(self.home, self.folder)
            self.assertFalse((self.home / 'current.json').exists())
            self.assertEqual(list((self.home / 'workspaces').iterdir()), [])
            with patch.object(Path, 'touch', side_effect=OSError('disk full')), self.assertRaises(OSError):
                launcher.initial(self.home, self.folder)
            pending = json.loads((self.home / 'current.json').read_text('utf-8'))
            recovered = launcher.initial(self.home, self.folder)
            self.assertEqual(recovered['data'], pending['data'])
            self.assertTrue((launcher.checked_data(self.home, recovered) / '.managed').is_file())

    def test_first_launch_rejects_partial_extraction_then_retries_in_place(self):
        self.home.mkdir()
        origin = self.folder / 'extracted'
        (origin / 'app').mkdir(parents=True)
        (origin / 'python').mkdir()
        (origin / 'bundle.json').touch()
        with (patch.object(launcher, 'bundle_info', return_value=dict(version=desktop.VERSION)),
              patch.object(launcher, 'interpreter', return_value=sys.executable),
              patch.object(launcher.subprocess, 'run') as check):
            check.return_value = SimpleNamespace(returncode=1)
            with self.assertRaisesRegex(ValueError, '完整解压'):
                launcher.initial(self.home, origin)
            self.assertFalse((self.home / 'current.json').exists())
            self.assertEqual(list((self.home / 'workspaces').iterdir()), [])
            check.return_value = SimpleNamespace(returncode=0, stdout=(desktop.VERSION+' os').encode())
            first = launcher.initial(self.home, origin)
            marker = self.home / 'workspaces' / first['data'] / 'kept'
            marker.touch()
            second = launcher.initial(self.home, origin)
            self.assertNotEqual(first['build'], second['build'])
            self.assertEqual(first['data'], second['data'])
            self.assertTrue(marker.exists())

    def test_connections_and_delivery_history_must_survive_startup(self):
        self.initialize()
        models = self.active / 'config.models.sqlite3'
        key = 'api_' + 'c' * 24
        with closing(sqlite3.connect(models)) as db, db:
            db.execute('CREATE TABLE profiles(id TEXT)')
            db.execute('INSERT INTO profiles VALUES(?)', (key,))
        with self.assertRaisesRegex(ValueError, '模型连接'):
            launcher.checked_data(self.home, self.current)
        queue = self.active / 'conversations' / key / 'secretary.sqlite3'
        queue.parent.mkdir()
        shutil.copyfile(self.data / 'secretary.sqlite3', queue)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute("UPDATE meta SET value=? WHERE key='secretaryTarget'", ('chat/' + key,))
        launcher.checked_data(self.home, self.current)
        (self.active / 'dingtalk-messages.sqlite3').unlink()
        with self.assertRaises(FileNotFoundError):
            launcher.checked_data(self.home, self.current)
        shutil.copyfile(self.data / 'dingtalk-messages.sqlite3', self.active / 'dingtalk-messages.sqlite3')
        models.unlink()
        with self.assertRaisesRegex(ValueError, '模型连接'):
            storage.validate_history(self.active)

    def test_guards_config_confirmation_and_unknown_external_receipt(self):
        with self.cfg.journal.db() as db:
            db.execute("INSERT INTO receipts VALUES('event',1,?)", (json.dumps(dict(status='unknown')),))
        with self.assertRaisesRegex(ValueError, '外部操作'):
            storage.check_idle(self.data)
        with self.cfg.journal.db() as db:
            db.execute("UPDATE receipts SET detail=?", (json.dumps(dict(status='unknown', reviewedAt='now')),))
            db.execute("""INSERT INTO setup_reviews(thread,id,state,revision,preview,event)
                          VALUES('thread','id','ready',1,'{}','job')""")
        with self.chats.primary.db() as db:
            db.execute("INSERT INTO meta VALUES('threadId','thread')")
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('job',?,'completed','now')",
                       (json.dumps(dict(type='owner.message')),))
        with self.assertRaisesRegex(ValueError, '待确认'):
            storage.check_idle(self.data)
        with self.chats.primary.db() as db:
            db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('other',?,'completed','now')",
                       (json.dumps(dict(type='owner.message')),))
        storage.check_idle(self.data)
        with self.cfg.journal.db() as db:
            db.execute("UPDATE setup_reviews SET state='saved'")
        storage.check_idle(self.data)

    def test_only_current_browser_can_operate_and_late_job_blocks_switch(self):
        service = Maintenance(self.home, dict(paused=False), StringIO())
        service.root, service.chats, service.config = self.data, self.chats, self.cfg
        service.server = Mock()
        with self.assertRaises(PermissionError):
            service.handle({'action': 'quit'}, 'old-page')
        with self.assertRaises(ValueError):
            service.handle({'action': 'choose', 'path': str(self.data)}, service.instance)
        with self.assertRaises(PermissionError):
            service.admit('/api/config', {}, 'old-page')
        service.admit('/api/config', {}, service.instance)
        with self.assertRaisesRegex(ValueError, '处理'):
            service.switch('install')
        service.leave()
        service.chats.primary.requests = {'approval': {}}
        with self.assertRaisesRegex(ValueError, '等待确认'):
            service.switch('install')
        service.chats.primary.requests.clear()
        def enqueue(home, release, *, files=None):
            with self.chats.primary.db() as db:
                db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES('job','{}','pending','now')")
            return 'build-abcdefgh'
        ticket = service.offer('install', release={})
        with patch.object(releases, 'download', side_effect=enqueue):
            with self.assertRaisesRegex(ValueError, '原会话'):
                service.handle(dict(action='install', ticket=ticket), service.instance)
        self.assertIsNone(service.command)
        service.server.shutdown.assert_not_called()
        with self.assertRaisesRegex(ValueError, '过期'):
            service.consume('install', ticket)

    def test_read_only_inbox_and_no_approvals_or_tools_before_resume(self):
        data = dict(op='inbox', action='open')
        self.assertTrue(allowed_while_paused('/api/workspace', data))
        self.assertEqual('view', data['action'])
        self.assertTrue(allowed_while_paused('/api/workspace', dict(op='inbox', action='attachment')))
        for op in ('trace', 'deliveryCheck'):
            self.assertTrue(allowed_while_paused('/api/workspace', dict(op=op)))
        self.assertTrue(allowed_while_paused('/api/model-api', dict(action='limit')))
        for op in ('respond', 'acknowledge', 'redeliver', 'testNotification'):
            self.assertFalse(allowed_while_paused('/api/workspace', dict(op='inbox', action=op)))
        for op in ('ownerMessage', 'manualRequest', 'setupDecision', 'reopenTask', 'continueReport'):
            self.assertFalse(allowed_while_paused('/api/workspace', dict(op=op)))
        for path in ('/api/config', '/api/secretary/respond', '/api/agent-tools/call'):
            self.assertFalse(allowed_while_paused(path, {}))

    def test_old_browser_cannot_write_to_source_workspace_on_reused_port(self):
        from web.server import WorkspaceServer, workspace_handler
        with WorkspaceServer(('127.0.0.1', 0), workspace_handler(self.cfg, None)) as server:
            host = '127.0.0.1:' + str(server.server_port)
            def request(method, path, token=None):
                headers = {'X-Event-Config': '2' if token else '1', 'Content-Type':'application/json',
                           'Origin':'http://' + host, 'Sec-Fetch-Mode':'cors'}
                if token is not None:
                    headers['X-Workspace-Instance'] = token
                with closing(HTTPConnection(host, timeout=10)) as conn:
                    conn.request(method, path, json.dumps(self.cfg.read()) if method == 'POST' else None, headers)
                    server.handle_request()
                    response = conn.getresponse()
                    return response.status, response.read(), response.getheader('X-Workspace-Instance')
            current = json.loads(request('GET', '/api/version')[1])['instance']
            self.assertIn(current.encode(), request('GET', '/')[1])
            self.assertEqual(request('GET', '/api/config', current)[2], current)
            self.assertEqual(request('GET', '/api/config')[0], 403)
            with patch.object(self.cfg, 'save', wraps=self.cfg.save) as save:
                self.assertEqual(request('POST', '/api/config', 'previous')[0], 403)
                self.assertEqual(request('POST', '/api/config')[0], 403)
                self.assertEqual(request('GET', '/api/config', 'previous')[0], 403)
                save.assert_not_called()
                self.assertEqual(request('POST', '/api/config', current)[0], 200)
                save.assert_called_once()

    def test_resume_requires_the_original_integration_before_receiving_or_sending(self):
        from integrations import dingtalk_access
        doc = self.cfg.read()
        doc['dingtalk']['accounts'] = [dict(id='work', name='测试组织', profile='corp:person')]
        doc['sources'].append(dict(kind='dingtalk', id='group', name='示例群',
                                   config=dict(accountId='work', conversations=[{'id':'group1','type':'group'}])))
        rule = dict(id='sub', name='示例订阅', enabled=False, match={'sourceId':'group','type':'dingtalk.message.received'})
        doc['subscriptions'].append(rule)
        adapter = self.cfg.setup.connections.adapters['dingtalk']
        self.addCleanup(adapter.close)
        service = Maintenance(self.home, dict(paused=True), StringIO())
        service.root, service.chats, service.config = self.data, self.chats, self.cfg
        service.server = Mock()
        def act(action, **options):
            return service.handle(dict(action=action, **options), service.instance)
        with (patch.object(self.cfg, 'read', return_value=doc), patch('desktop.service.check_origin'),
              patch.object(dingtalk_access, 'installed', return_value=False) as installed,
              patch.object(dingtalk_access, 'install') as install,
              patch.object(dingtalk_access, 'run_cli') as cli):
            self.assertFalse(service.connections())
            rule['enabled'] = True
            self.assertFalse(service.connections()[0]['installed'])
            cli.assert_not_called()
            with self.assertRaisesRegex(ValueError, '核对原有'):
                act('review')
            with self.assertRaises(PermissionError):
                act('prepareConnection', connector='dingtalk', login=False, consent=False)
            install.assert_not_called()
            def simulate_install():
                installed.return_value = True
            install.side_effect = simulate_install
            identity = dict(corp_id='corp', user_id='person', authenticated=True, success=True)
            profile = dict(profile='corp:person', corpId='corp', userId='person')
            def invoke(args, account=None):
                if args[0] == 'profile':
                    return dict(success=True, profiles=[profile])
                self.assertEqual(args[:2], ['auth', 'status'])
                return identity
            cli.side_effect = invoke
            act('prepareConnection', connector='dingtalk', login=False, consent=True)
            adapter.worker.join(5)
            self.assertEqual(act('connectionStatus', connector='dingtalk')['stage'], 'ready')
            install.assert_called_once()
            review = act('review')
            self.assertEqual(review['subscriptions'][0]['delivery'], 'ask')
            ticket = review['ticket']
            identity['user_id'] = 'another'
            with self.assertRaisesRegex(ValueError, '原钉钉账号'):
                act('resume', ticket=ticket)
            service.server.shutdown.assert_not_called()
            self.assertFalse(service.connections()[0]['verified'])
            rule.update(match=dict(sourceId='timer', type='timer.fired'), selfTarget={'accountId':'work'})
            self.assertEqual(service.connections()[0]['accounts'], ['测试组织'])

    def test_review_shows_group_destination_and_mentions_without_credentials(self):
        doc = self.cfg.read()
        doc['dingtalk']['accounts'] = [dict(id='work', name='工作', profile='corp:person')]
        doc['sources'].append(dict(kind='dingtalk', id='group', name='示例群',
                                   config=dict(accountId='work', conversations=[{'id':'g1','name':'甲群','type':'group'},
                                                                               {'id':'g2','name':'乙群','type':'group'}])))
        target = dict(sourceId='group', accountId='work', conversationId='g1', atAll=False)
        doc['subscriptions'].append(dict(id='sub', enabled=True, delivery='group', groupTarget=target,
                                         match={'sourceId':'group','type':'dingtalk.message.received'}))
        plan = self.cfg.setup.connections.resume_plan
        self.assertIn('不 @所有人', plan(doc)[0]['target'])
        target.update(conversationId='g2',atAll=True)
        actual = plan(doc)[0]['target']
        self.assertIn('乙群', actual)
        self.assertTrue(actual.endswith(' · @所有人'))
        self.assertNotIn('corp:person', actual)

    def test_review_includes_project_and_model_log_scope(self):
        doc = self.cfg.read()
        project = dict(url='https://gitlab.example.com', project='demo/team/repo', feed='pipelines', tokenEnv='FIXTURE_TOKEN')
        doc['sources'].append(dict(id='git', kind='gitlab', name='项目', config=project))
        binding = dict(kind='gitlab', sourceId='git', includeLogs=False)
        doc['subscriptions'].append(dict(id='sub', enabled=True, delivery='internal', caseBinding=binding,
                                         match={'sourceId':'git','type':'gitlab.pipeline'}))
        with patch.dict(os.environ, FIXTURE_TOKEN='not-a-real-token'):
            plan = self.cfg.setup.connections.resume_plan
            self.assertIn('不读取日志', plan(doc)[0]['scope'])
            binding['includeLogs'] = True
            project['project'] = 'demo/team/other'
            result = plan(doc)[0]
            self.assertIn('demo/team/other', result['scope'])
            self.assertIn('脱敏日志', result['scope'])
            self.assertIn('敏感信息', result['scope'])
            self.assertNotIn('not-a-real-token', str(result))

    def test_event_scope_comes_from_source_not_example(self):
        doc = self.cfg.read()
        source = dict(kind='dingtalk', id='group', name='示例群', config=dict(accountId='work', conversations=[]))
        doc['sources'].append(source)
        doc['subscriptions'].append(dict(id='sub', enabled=True, delivery='internal', caseBinding=dict(kind='event'),
                                         match={'sourceId':'group','type':'dingtalk.message.received'}))
        plan = self.cfg.setup.connections.resume_plan
        self.assertIn('「示例群」自动触发', plan(doc)[0]['scope'])
        self.assertNotIn('手动提交', plan(doc)[0]['scope'])
        source.update(kind='manual', name='提交', config={})
        self.assertIn('手动提交', plan(doc)[0]['scope'])

    def test_another_tab_cannot_change_keys_between_final_check_and_resume(self):
        service = Maintenance(self.home, dict(paused=True), StringIO())
        service.root, service.chats, service.config = self.data, self.chats, self.cfg
        service.server = Mock()
        def race(_):
            with self.assertRaisesRegex(ValueError, '正在核对'):
                service.admit('/api/model-api', {'action':'save'}, service.instance)
            raise ValueError('模拟核对失败')
        with patch('desktop.service.check_origin'):
            result = service.handle(dict(action='review'), service.instance)
            with (patch.object(self.cfg.setup.connections, 'resume_plan', side_effect=race),
                  self.assertRaisesRegex(ValueError, '模拟核对失败')):
                service.handle(dict(action='resume', ticket=result['ticket']), service.instance)
            self.assertIsNone(service.command)
            service.admit('/api/model-api', {'action':'save'}, service.instance)
            service.leave()

    def test_same_plan_different_codex_account_requires_a_new_confirmation(self):
        from sessions.first_use import FirstUse
        client = Mock(stopping=threading.Event())
        client.config.read.return_value = {'secretary':{'modelProvider':''}}
        client.rpc.side_effect = [{'account':dict(type='chatgpt', planType='plus', email=mail)} if mail else {}
                                  for mail in ('a@example.invalid', '', 'b@example.invalid', '')]
        access = FirstUse(client)
        self.addCleanup(access.close)
        service = Maintenance(self.home, dict(paused=True), StringIO())
        service.root, service.chats, service.config = self.data, self.chats, self.cfg
        service.server = Mock()
        doc = self.cfg.read()
        doc['secretary']['enabled'] = True
        with (patch.object(self.cfg, 'read', return_value=doc), patch('desktop.service.check_origin'),
              patch.object(self.chats.primary, 'first_use', access)):
            result = service.handle(dict(action='review'), service.instance)
            self.assertTrue(result['identityChecked'])
            self.assertNotIn('example.invalid', json.dumps(result))
            self.assertNotIn('identity', access.handle(dict(action='status')))
            with self.assertRaisesRegex(ValueError, '已变化'):
                service.handle(dict(action='resume', ticket=result['ticket']), service.instance)
        self.assertIsNone(service.command)
        self.assertEqual(client.rpc.call_count, 4)

    def test_resume_confirmation_cannot_reuse_a_stale_credential_check(self):
        doc = self.cfg.read()
        doc['secretary']['enabled'] = True
        engine = Mock(key='api_test', endpoint='example')
        engine.status.return_value = dict(ready=True, used=1, limit=10, version=3)
        engine.store.read_key.side_effect = ['synthetic', ConnectionIssue('keyRequired')]
        original = SimpleNamespace(first_use=ModelAccess(engine, threading.Event()), provider=engine.key)
        service = Maintenance(self.home, dict(paused=True), StringIO())
        service.root, service.chats, service.config = self.data, self.chats, self.cfg
        service.server = Mock()
        with (patch.object(self.cfg, 'read', return_value=doc), patch('desktop.service.check_origin'),
              patch.object(self.chats, 'processor', return_value=original)):
            ticket = service.handle(dict(action='review'), service.instance)['ticket']
            with self.assertRaisesRegex(ValueError, '未就绪'):
                service.handle(dict(action='resume', ticket=ticket), service.instance)
            self.assertEqual(engine.store.read_key.call_count, 2)
            engine.run_turn.assert_not_called()
            self.assertIsNone(service.command)

    def test_resume_checks_the_actual_model_credential_locally(self):
        engine = Mock(key='api_test', endpoint='example')
        engine.status.return_value = dict(ready=True, used=1, limit=10, version=3)
        access = ModelAccess(engine, threading.Event())
        engine.store.read_key.side_effect = ConnectionIssue('keyRequired')
        self.assertTrue(access.check_for_resume()['disconnected'])
        engine.store.read_key.side_effect = None
        engine.store.read_key.return_value = 'synthetic-only'
        result = access.check_for_resume()
        self.assertFalse(result['disconnected'])
        self.assertNotIn('synthetic-only', str(result))
        engine.store.read_key.assert_called_with('example','api_test',3)
        engine.run_turn.assert_not_called()


class Packages(unittest.TestCase):
    platform = 'windows-x64'

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), '签名验证只在安装版使用')
    def test_public_key_only_accepts_authenticated_manifest_for_the_right_platform_and_repo(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        entry = dict(file=releases.asset('1.2.3', self.platform), size=2, sha256='a'*64)
        fields = dict(repository=desktop.REPOSITORY, version='1.2.3', protocol=1, files={self.platform: entry})

        def sign(info):
            payload = json.dumps(info, separators=(',', ':'), sort_keys=True).encode('ascii')
            return dict(release=info, signature=key.sign(payload).hex())

        envelope = sign(fields)
        with self.assertRaises(ValueError):
            releases.verify(json.dumps(envelope), self.platform)
        with patch.object(releases, 'PUBLIC_KEY', public):
            self.assertEqual('1.2.3', releases.verify(json.dumps(envelope), self.platform)['version'])
            with self.assertRaises(ValueError):
                releases.verify(json.dumps(envelope), 'macos-arm64')
            changed = deepcopy(envelope)
            changed['release']['files'][self.platform]['sha256'] = '0'*64
            with self.assertRaises(ValueError):
                releases.verify(json.dumps(changed), self.platform)
            for data in (dict(fields, repository='wrong/project'), dict(fields, version='../local'),
                         dict(fields, protocol=2), dict(fields, files={self.platform: dict(entry, file='bad.zip')}),
                         dict(fields, files={self.platform: dict(entry, size=-1)})):
                with self.assertRaises(ValueError):
                    releases.verify(json.dumps(sign(data)), self.platform)

    def test_extract_separates_startup_program_and_rejects_traversal_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def extract(member):
                content = BytesIO()
                with ZipFile(content, 'w') as archive:
                    archive.writestr('CyberSecretary/启动赛博秘书.cmd', b'not copied')
                    archive.writestr(member, b'data')
                # Windows 的 zip 写入器会预先规范化反斜杠，用等长替换保留归档中的异常路径。
                raw = content.getvalue().replace(b'app/sub/other', b'app/sub\\other')
                releases.extract(BytesIO(raw), root, self.platform)
            link = ZipInfo('CyberSecretary/app/link')
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            for name in ('app/../other', 'python/c:/other', 'app/sub/other', 'app/.../file', 'data/config.json'):
                with self.assertRaises(ValueError):
                    extract('CyberSecretary/'+name)
            with self.assertRaises(ValueError):
                extract(link)
            extract('CyberSecretary/app/main.py')
            self.assertEqual(b'data', (root / 'app/main.py').read_bytes())
            self.assertFalse((root / '启动赛博秘书.cmd').exists())

    def test_download_checks_integrity_before_extracting_and_refuses_downgrade(self):
        @contextmanager
        def fetch(_url):
            yield iter([b'bad'])
        with tempfile.TemporaryDirectory() as temp, patch.object(releases, 'fetch', fetch), \
                patch.object(releases, 'extract') as extract:
            home = Path(temp)
            (home / 'versions').mkdir()
            release = dict(version='99.0.0', file='package.zip', size=3, sha256=hashlib.sha256(b'zip').hexdigest())
            for item in (release, dict(release, size=2), dict(release, version='0.0.1')):
                with self.assertRaises(ValueError):
                    releases.download(home, item)
            extract.assert_not_called()
            self.assertEqual([], list((home / 'versions').iterdir()))

    def test_failed_candidate_keeps_original_pointer_and_never_retries_a_broken_original(self):
        original = dict(build='old', version=desktop.VERSION, data='original', result='idle', paused=False)
        other = dict(original, build='candidate', data='copy', result='updated')
        for broken in (False, True):
            attempts = []
            @contextmanager
            def candidate(home, state, port):
                attempts.append(state['build'])
                if len(attempts) == 2 or broken and len(attempts) == 3:
                    raise ValueError('startup check failed')
                self.assertLessEqual(len(attempts), 3)
                child = Mock(stdin=StringIO(), wait=Mock(return_value=0), poll=Mock(return_value=None))
                yield child, dict(port=12345, instance='local')
            with tempfile.TemporaryDirectory() as temp, patch.object(launcher, 'initial', return_value=original), \
                    patch.object(launcher, 'plan', return_value=other), patch.object(launcher, 'candidate', candidate), \
                    patch.object(launcher, 'wait_ready', return_value={'instance': 'local'}), \
                    patch.object(launcher, 'read_message', side_effect=[dict(action='install'), dict(action='quit')]):
                home = Path(temp)
                if broken:
                    with self.assertRaises(ValueError):
                        launcher.supervise(home, None, show=False)
                else:
                    launcher.supervise(home, None, show=False)
                self.assertEqual(['old', 'candidate', 'old'], attempts)
                current = json.loads((home / 'current.json').read_text('utf-8'))
                self.assertEqual('original', current['data'])
                self.assertEqual('idle' if broken else 'recovered', current['result'])

    def test_interrupted_handshake_does_not_release_or_switch_the_working_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            state = {'data':'original', 'activation':'old'}
            storage.atomic_json(home / 'current.json', state)
            for broken in ('write', 'read', 'exit', 'late_exit', 'other'):
                process = Mock(poll=Mock(return_value=1 if broken == 'exit' else None), _activated=False)
                if broken == 'late_exit':
                    process.poll.side_effect = [None, 1]
                if broken == 'write':
                    process.stdin.write.side_effect = BrokenPipeError()
                ack = dict(instance='wrong' if broken == 'other' else 'new')
                with patch.object(launcher, 'wait_ready', return_value=ack,
                                  side_effect=ValueError() if broken == 'read' else None):
                    with self.assertRaises((ValueError, BrokenPipeError)):
                        launcher.activate(home, process, dict(instance='new',port=1234), dict(data='next'))
                    self.assertFalse(process._activated)
                    self.assertEqual(state, json.loads((home / 'current.json').read_text('utf-8')))

    def test_candidate_timeout_terminates_before_closing_blocked_stdout(self):
        child = Mock(_activated=False)
        child.poll.side_effect = [None, 1]
        with (patch.object(launcher, 'version_path', return_value=Path('demo')),
              patch.object(launcher, 'bundle_info', return_value={'version': desktop.VERSION}),
              patch.object(launcher, 'checked_data'), patch.object(launcher.subprocess, 'Popen', return_value=child),
              patch.object(launcher, 'wait_ready', side_effect=ValueError('timeout'))):
            with self.assertRaisesRegex(ValueError, 'timeout'):
                with launcher.candidate(Path('.'), dict(build='demo', version=desktop.VERSION), 0):
                    self.fail()
        calls = [name for name, *args in child.mock_calls]
        self.assertLess(calls.index('terminate'), calls.index('stdout.close'))
        child.wait.assert_called_once_with(timeout=5)

    def test_after_accepting_events_never_silently_restore_a_backup(self):
        state = dict(data='latest', result='updated', version=desktop.VERSION)
        @contextmanager
        def active(*_args):
            yield Mock(stdin=StringIO(), wait=Mock(return_value=1), poll=Mock(return_value=None)), dict(port=12345, instance='local')
        with tempfile.TemporaryDirectory() as temp, patch.object(launcher, 'initial', return_value=state), \
                patch.object(launcher, 'candidate', active), patch.object(launcher, 'read_message', return_value=None), \
                patch.object(launcher, 'wait_ready', return_value={'instance': 'local'}):
            home = Path(temp)
            with self.assertRaises(RuntimeError):
                launcher.supervise(home, None, show=False)
            self.assertEqual(dict(state, activation='local'), json.loads((home / 'current.json').read_text('utf-8')))
