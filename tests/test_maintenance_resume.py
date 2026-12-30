"""维护、配对与更新交接。使用独立工作台、合成包和本机回环，签名契约另见 test_desktop。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import hashlib
from http.client import HTTPConnection
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
from threading import Event, RLock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from zipfile import ZipFile

from configuration import ConfigurationConflict
from desktop import releases
from desktop.service import Maintenance
from integrations.dingtalk_messages import DingTalkMessages
from sessions.agents import AgentTasks
from sessions.conversations import browser_tab
from sessions.roles import DEFAULT
from web.server import WorkspaceServer, workspace_handler

if __package__:
    from . import test_voice
else:
    import test_voice


class PhoneMaintenance(unittest.TestCase):
    def setUp(self):
        v = self.voice = test_voice.Voice()
        self.addCleanup(v.doCleanups)
        v.setUp()
        self.addCleanup(AgentTasks(v.cfg, v.root).close)
        DingTalkMessages(v.cfg, v.root)
        self.mailbox = v.cfg.mailbox
        self.enterContext(patch('web.phone.DeviceServer', return_value=Mock(server_port=8877)))
        self.enterContext(patch('web.phone.qr', return_value=''))
        state = dict(paused=False, previous=None, result='idle')
        service = self.service = v.portal.maintenance = Maintenance(v.root.parent, state, StringIO())
        service.root, service.config, service.chats, service.server = v.root, v.cfg, v.hub, Mock()

    def draft(self, *, query=False, submit=True):
        self.voice.connect(query=query)
        rid = self.voice.mobile('prepare', text=test_voice.SECRET)['requestId']
        if submit:
            self.voice.mobile('confirm', requestId=rid)
        return rid

    def test_quit_rollback_and_install_protect_every_role_and_lost_take_response(self):
        v, service = self.voice, self.service
        original = v.cfg.path.read_bytes()
        rid = self.draft()
        deadline = v.mobile('receipt', requestId=rid)['expiresAt']
        self.assertEqual(v.desktop('status')['drafts'][0]['expiresAt'], deadline)
        self.assertEqual(service.status(test_voice.RID)['phoneDraft'], dict(blocked=True, expiresAt=deadline))
        self.assertEqual(service.status(DEFAULT)['phoneDraft'], dict(blocked=True))
        for action in ('quit', 'rollback', 'install'):
            with self.assertRaisesRegex(ValueError, '手机草稿'):
                service.switch(action)
        v.desktop('take', id=rid)
        tab = browser_tab.set('b'*32)
        try:
            self.assertEqual(service.status(test_voice.RID)['phoneDraft'], dict(blocked=True))
            with self.assertRaises(ConfigurationConflict):
                v.desktop('dismiss', id=rid)
            with self.assertRaisesRegex(ValueError, '手机草稿'):
                service.switch('quit')
        finally:
            browser_tab.reset(tab)
        self.assertFalse(service.command)
        self.assertFalse(getattr(v.cfg.journal, 'draining', False))
        service.server.shutdown.assert_not_called()
        self.assertEqual(v.desktop('take', id=rid)['text'], test_voice.SECRET)
        v.desktop('finishTake', id=rid)
        self.assertIsNone(service.phone_draft())
        self.assertTrue(service.switch('quit')['switching'])
        self.assertEqual(v.cfg.path.read_bytes(), original)

    def test_version_read_reveals_deadline_only_to_current_workspace_and_current_role(self):
        v, service = self.voice, self.service
        rid = self.draft()
        handler = workspace_handler(v.cfg, None, v.hub.primary, maintenance=service)
        with WorkspaceServer(('127.0.0.1', 0), handler) as server:
            def get(role, instance=service.instance):
                headers = {'X-Secretary-Role': role, 'X-Secretary-Tab': 'a'*32, 'X-Workspace-Instance': instance}
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=10)) as conn:
                    conn.request('GET', '/api/version', headers=headers)
                    server.handle_request()
                    response = conn.getresponse()
                    result = json.loads(response.read())
                    self.assertEqual(response.status, 200)
                    for value in (test_voice.SECRET, rid, v.device, v.token):
                        self.assertNotIn(value, json.dumps(result, ensure_ascii=False))
                    return result['phoneDraft']
            self.assertIsNone(get(test_voice.RID, 'previous'))
            self.assertEqual(get(DEFAULT), {'blocked': True})
            self.assertEqual(get(test_voice.RID)['expiresAt'], v.desktop('status')['drafts'][0]['expiresAt'])

    def test_earliest_expiry_matches_both_screens_and_releases_guard(self):
        v = self.voice
        rid = self.draft(submit=False)
        device = v.portal.requests[rid].device
        with patch('web.phone.time', wraps=time) as clock:
            clock.monotonic.return_value = device.expires - 60
            # 先在临近配对到期时重新核对，不能确认过期的两分钟预览。
            clock.time.return_value = 1850000000.0
            rid = v.mobile('prepare', text=test_voice.SECRET)['requestId']
            receipt = v.mobile('confirm', requestId=rid)
            self.assertAlmostEqual(receipt['expiresAt'], 1850000060000, delta=1)
            self.assertEqual(v.desktop('status')['drafts'][0]['expiresAt'], receipt['expiresAt'])
            self.assertEqual(self.service.phone_draft(test_voice.RID)['expiresAt'], receipt['expiresAt'])
            clock.monotonic.return_value = device.expires
            self.assertIsNone(self.service.phone_draft())
            self.assertFalse(v.desktop('status')['drafts'])
            with self.assertRaises(PermissionError):
                v.mobile('receipt', requestId=rid)

    def test_withdraw_dismiss_revoke_and_intermediate_permission_loss(self):
        v = self.voice
        rid = self.draft()
        v.mobile('withdraw', requestId=rid)
        self.assertIsNone(self.service.phone_draft())
        rid = self.draft()
        v.desktop('dismiss', id=rid)
        self.assertIsNone(self.service.phone_draft())
        rid = self.draft()
        v.desktop('revoke', id=v.device)
        self.assertIsNone(self.service.phone_draft())
        rid = self.draft(query=True)
        for enabled in (False, True):
            doc = v.cfg.read()
            next(s for s in doc['subscriptions'] if s['id'] == v.query)['enabled'] = enabled
            v.cfg.save(doc)
        with self.assertRaises(ConfigurationConflict):
            v.desktop('take', id=rid)
        self.assertIsNone(self.service.phone_draft())
        self.assertFalse(v.desktop('status')['drafts'])
        with v.session.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)

    def test_transfer_rechecks_revoke_expiry_and_permissions_before_import(self):
        v = self.voice
        for reason in ('revoke', 'expiry', 'permission'):
            with self.subTest(reason=reason):
                rid = self.draft(query=reason == 'permission')
                v.desktop('take', id=rid)
                if reason == 'revoke':
                    other = browser_tab.set('b'*32)
                    try:
                        v.desktop('revoke', id=v.device)
                    finally:
                        browser_tab.reset(other)
                elif reason == 'expiry':
                    v.portal.requests[rid].expires = 0
                else:
                    doc = v.cfg.read()
                    next(s for s in doc['subscriptions'] if s['id'] == v.query)['enabled'] = False
                    v.cfg.save(doc)
                with self.assertRaises(ConfigurationConflict):
                    v.desktop('finishTake', id=rid, awaitImport=True)
                self.assertEqual(v.desktop('maintenanceDrafts'), {'phoneDraft': None})
                self.assertFalse(v.desktop('status')['drafts'])
                self.assertNotIn(rid, v.portal.requests)

    def test_confirmed_transfer_retries_only_on_original_page_and_keeps_guard_until_ack(self):
        v = self.voice
        rid = self.draft()
        with self.assertRaises(ConfigurationConflict):
            v.desktop('finishTake', id=rid, awaitImport=True)
        v.desktop('take', id=rid)
        with self.assertRaises(ConfigurationConflict):
            v.desktop('ackTake', id=rid)
        result = v.desktop('finishTake', id=rid, awaitImport=True)
        self.assertEqual(result, {'id': rid, 'ok': True})
        self.assertEqual(v.mobile('receipt', requestId=rid)['state'], 'taken')
        self.assertEqual(v.desktop('maintenanceDrafts'), {'phoneDraft': self.service.phone_draft(test_voice.RID)})
        for role, tab in ((DEFAULT, 'a'*32), (test_voice.RID, 'b'*32)):
            token = browser_tab.set(tab)
            try:
                self.assertEqual(v.desktop('maintenanceDrafts', role), {'phoneDraft': {'blocked': True}})
                self.assertFalse(v.desktop('status', role)['drafts'])
                for op in ('take', 'finishTake', 'ackTake', 'dismiss'):
                    with self.assertRaises(ConfigurationConflict):
                        v.desktop(op, role, id=rid)
            finally:
                browser_tab.reset(token)
        with self.assertRaisesRegex(ValueError, '手机草稿'):
            self.service.switch('quit')
        self.assertEqual(v.desktop('status')['drafts'][0]['text'], test_voice.SECRET)
        self.assertEqual(v.desktop('take', id=rid)['text'], test_voice.SECRET)
        self.assertEqual(v.desktop('finishTake', id=rid, awaitImport=True), result)
        self.assertTrue(v.desktop('ackTake', id=rid)['ok'])
        self.assertEqual(v.portal.requests[rid].text, '')
        self.assertEqual(v.mobile('receipt', requestId=rid)['state'], 'closed')
        self.assertIsNone(self.service.phone_draft())
        with self.assertRaises(ConfigurationConflict):
            v.desktop('finishTake', id=rid, awaitImport=True)

    def test_mobile_confirmation_and_shutdown_cannot_overtake_each_other(self):
        v, service = self.voice, self.service
        rid = self.draft(submit=False)
        admitted, proceed = Event(), Event()
        real = v.portal._confirm
        def confirm(req):
            admitted.set()
            self.assertTrue(proceed.wait(15))
            real(req)
        with patch.object(v.portal, '_confirm', confirm), ThreadPoolExecutor(1) as pool:
            receipt = pool.submit(v.mobile, 'confirm', requestId=rid)
            try:
                self.assertTrue(admitted.wait(15))
                with self.assertRaisesRegex(ValueError, '正在处理'):
                    service.switch('quit')
            finally:
                proceed.set()
            self.assertEqual(receipt.result()['state'], 'draft')
        with self.assertRaisesRegex(ValueError, '手机草稿'):
            service.switch('quit')
        v.mobile('withdraw', requestId=rid)
        rid = v.mobile('prepare', text=test_voice.SECRET)['requestId']
        self.assertTrue(service.switch('quit')['switching'])
        with self.assertRaisesRegex(ValueError, '正在关闭'):
            v.mobile('confirm', requestId=rid)
        self.assertEqual(v.portal.requests[rid].state, 'pending')


class UpdateResume(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.versions = self.home / 'versions'
        self.versions.mkdir()
        self.data = self.home / 'workspaces' / ('a'*24)
        self.data.mkdir(parents=True)
        self.original = self.data / 'original'
        self.original.write_bytes(b'original')
        state = dict(previous=None, paused=False, result='idle')
        service = self.service = Maintenance(self.home, state, StringIO())
        service.root, service.server = self.data, Mock()
        service.config = SimpleNamespace(journal=SimpleNamespace(lock=RLock()))
        service.chats = SimpleNamespace(roles={}, all_sessions=lambda: ())
        self.idle = self.enterContext(patch('desktop.service.check_idle'))
        self.enterContext(patch('desktop.service.ensure_empty'))
        self.system = 'windows-x64' if os.name == 'nt' else 'macos-arm64'
        self.enterContext(patch.object(releases, 'target', return_value=self.system))
        self.latest = self.enterContext(patch.object(releases, 'latest'))
        self.fetch = self.enterContext(patch.object(releases, 'fetch'))
        self.package()

    def package(self, contents=b'print(1)'):
        stream = BytesIO()
        version = '99.0.0'
        top = releases.prefix(self.system)
        with ZipFile(stream, 'w') as archive:
            archive.writestr(top + 'app/desktop_host.py', contents)
            archive.writestr(top + 'app/示例/文稿.txt', '合成输入')
            archive.writestr(top + releases.interpreter(Path()).as_posix(), b'placeholder')
            meta = dict(version=version, platform=self.system, protocol=releases.PROTOCOL)
            archive.writestr(top + 'bundle.json', json.dumps(meta))
        body = stream.getvalue()
        self.latest.return_value = dict(version=version, file=releases.asset(version, self.system),
                                        sha256=hashlib.sha256(body).hexdigest(), size=len(body))
        self.fetch.side_effect = lambda _: nullcontext([body])

    def act(self, action, **fields):
        return self.service.handle(dict(action=action, **fields), self.service.instance)

    def stage(self, reuse=False):
        info = self.act('check')
        self.assertEqual(info['downloaded'], reuse)
        return self.act('install', ticket=info['ticket'])['ticket']

    def test_new_confirmation_uses_same_download_and_extraction_only_once(self):
        first = self.stage()
        self.assertEqual(self.service.status()['downloaded'], '99.0.0')
        gate = self.stage(reuse=True)
        self.assertNotEqual(gate, first)
        self.assertEqual(self.latest.call_count, 2)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(len(list(self.versions.iterdir())), 1)
        with self.assertRaisesRegex(ValueError, '过期'):
            self.act('activate', ticket=first)
        with self.assertRaises(PermissionError):
            self.service.handle(dict(action='activate', ticket=gate), 'other')
        with self.assertRaisesRegex(ValueError, '请求无效'):
            self.act('activate', ticket=gate, build='build-xxxxxxxx')
        self.assertTrue(self.act('activate', ticket=gate)['switching'])
        self.assertEqual(self.service.command, dict(action='install', build=self.service.staged.build))
        self.assertEqual(self.original.read_bytes(), b'original')

    def test_late_job_and_new_request_each_block_restart_without_losing_build(self):
        self.idle.side_effect = [None, ValueError('模拟新任务')]
        with self.assertRaisesRegex(ValueError, '新任务'):
            self.stage()
        self.assertIsNone(self.service.ticket)
        self.assertIsNone(self.service.command)
        self.idle.side_effect = None
        ticket = self.stage(reuse=True)
        self.service.admit('/api/mobile', {}, self.service.instance)
        try:
            with self.assertRaisesRegex(ValueError, '正在处理'):
                self.act('activate', ticket=ticket)
        finally:
            self.service.leave()
        with self.assertRaisesRegex(ValueError, '过期'):
            self.act('activate', ticket=ticket)
        self.assertTrue(self.act('activate', ticket=self.stage(reuse=True))['switching'])
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(len(list(self.versions.iterdir())), 1)

    def test_expired_ticket_signed_manifest_failure_and_replaced_release(self):
        ticket = self.stage()
        with patch('desktop.service.time.monotonic', return_value=self.service.ticket[2]+1):
            with self.assertRaisesRegex(ValueError, '过期'):
                self.act('activate', ticket=ticket)
        self.latest.side_effect = ValueError('模拟未通过验证')
        with self.assertRaisesRegex(ValueError, '签名'):
            self.act('check')
        with self.assertRaisesRegex(ValueError, '过期'):
            self.act('activate', ticket=ticket)
        self.latest.side_effect = None
        self.package(b'print(2)')
        self.stage()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertIsNone(self.service.command)
        self.service.server.shutdown.assert_not_called()

    def test_changed_missing_or_extra_files_prevent_activation_and_do_not_touch_data(self):
        for change in ('changed', 'missing', 'extra'):
            with self.subTest(change=change):
                ticket = self.stage()
                build = self.versions / self.service.staged.build
                if change == 'changed':
                    (build / 'app/desktop_host.py').write_bytes(b'print(2)')
                elif change == 'missing':
                    releases.interpreter(build).unlink()
                else:
                    (build / 'app/extra.py').touch()
                with self.assertRaisesRegex(ValueError, '未通过复核'):
                    self.act('activate', ticket=ticket)
                self.assertFalse(self.service.staged)
                self.assertIsNone(self.service.command)
                self.service.server.shutdown.assert_not_called()
                self.assertEqual(self.original.read_bytes(), b'original')
                self.assertEqual(list(self.data.iterdir()), [self.original])

    def test_damaged_download_is_rejected_before_confirmation_and_can_be_downloaded_again(self):
        previous = self.stage()
        folder = self.versions / self.service.staged.build
        (folder / 'app/desktop_host.py').write_bytes(b'print(2)')
        with self.assertRaisesRegex(ValueError, '未通过复核.*下载'):
            self.act('check')
        self.assertIsNone(self.service.ticket)
        self.assertIsNone(self.service.status()['downloaded'])
        with self.assertRaisesRegex(ValueError, '过期'):
            self.act('activate', ticket=previous)
        self.assertEqual(self.fetch.call_count, 1)
        self.stage()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertNotEqual(self.service.staged.build, folder.name)
        self.assertEqual(self.original.read_bytes(), b'original')
        self.service.server.shutdown.assert_not_called()

    def test_resume_rejects_busy_or_stale_page_and_accepts_new_requests_during_file_review(self):
        self.stage()
        service = self.service
        with self.assertRaises(PermissionError):
            service.handle({'action': 'check'}, 'other')
        self.idle.side_effect = ValueError('模拟有任务')
        with self.assertRaisesRegex(ValueError, '有任务'):
            self.act('check')
        self.assertIsNone(service.ticket)
        self.assertEqual(self.latest.call_count, 1)
        self.idle.side_effect = None
        with patch.object(service, 'phone_draft', return_value={'blocked': True}):
            with self.assertRaisesRegex(ValueError, '手机草稿'):
                self.act('check')
        self.assertIsNone(service.ticket)
        checking, proceed = Event(), Event()
        verify = releases.verify_staged
        def slow_verify(*args):
            checking.set()
            self.assertTrue(proceed.wait(10))
            verify(*args)
        with patch.object(releases, 'verify_staged', side_effect=slow_verify), ThreadPoolExecutor(2) as pool:
            result = pool.submit(self.act, 'check')
            try:
                self.assertTrue(checking.wait(10))
                pool.submit(service.admit, '/api/mobile', {}, service.instance).result(timeout=5)
                with self.assertRaisesRegex(ValueError, '另一项操作'):
                    self.act('check')
            finally:
                proceed.set()
            with self.assertRaisesRegex(ValueError, '正在处理'):
                result.result(timeout=10)
            service.leave()
        self.assertIsNone(service.ticket)
        self.assertIsNone(service.command)
        self.assertEqual(service.status()['downloaded'], '99.0.0')
        self.stage(reuse=True)
        self.assertEqual(self.fetch.call_count, 1)
        self.service.server.shutdown.assert_not_called()
