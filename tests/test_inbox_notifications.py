"""临时收件箱 + 模拟系统接口。测试不向用户桌面投递。"""
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from inbox.api import handle
from inbox.notifications import BLOCKED, DesktopNotifications, UNAVAILABLE, show_windows
from inbox.service import Mailbox


class NotificationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = SimpleNamespace(path=Path(directory.name) / 'config.json')
        self.box = self.config.mailbox = Mailbox(self.config)
        self.sender = Mock(return_value='')
        self.attach()
        self.assertFalse(self.request()['enabled'])
        self.request(enabled=True)

    def attach(self):
        self.desktop = self.box.notifications = DesktopNotifications(self.box, 9876, self.sender)
        self.addCleanup(self.desktop.close)

    def drain(self):
        self.desktop.worker.submit(lambda: None).result(timeout=5)

    def send(self, key, case='case', kind='notice', origin='event'):
        return self.box.send('sub', origin, 'source',
                             dict(kind=kind, requestKey=key, purpose='test', caseKey=case,
                                  title='private title', body='private body'), update_notice=True)

    def request(self, action='notifications', **kw):
        return handle(self.config, None, dict(action=action, **kw))

    def test_committed_unread_inbound_content_only(self):
        msg = self.send('a')['messageId']
        self.drain()
        self.sender.assert_called_once_with(9876, msg, '站内信有新消息')
        self.assertEqual(self.send('a')['status'], 'existing')
        self.assertEqual(self.send('b')['status'], 'existing')
        self.assertEqual(self.send('c', origin='next')['status'], 'updated')
        self.assertEqual(self.send('d', origin='next')['status'], 'existing')
        self.drain()
        self.assertEqual(self.sender.call_count, 2)
        self.request('open', id=msg)
        self.request('acknowledge', id=msg)
        self.desktop.close()
        self.attach()
        self.drain()
        self.assertEqual(self.sender.call_count, 2)

    def test_disabled_persists_and_test_does_not_add_mail(self):
        with self.assertRaises(ValueError):
            self.request(enabled='true')
        self.request(enabled=False)
        self.desktop.close()
        self.attach()
        self.assertFalse(self.request()['enabled'])
        with self.assertRaises(ValueError):
            self.request('testNotification')
        self.send('a')
        self.request(enabled=True)
        self.drain()
        self.sender.assert_not_called()
        before = self.box.listing()
        self.request('testNotification')
        self.sender.assert_called_once_with(9876, '', '站内信测试通知')
        self.assertEqual(before, self.box.listing())
        self.box.notifications = None
        self.assertFalse(self.request()['available'])
        with self.assertRaises(ValueError):
            self.request('testNotification')

    def test_background_skips_already_read_and_obsolete_notifications(self):
        release = Event()
        self.desktop.worker.submit(release.wait, 5)
        try:
            self.request('open', id=self.send('a')['messageId'])
            self.send('b', 'other')
            newest = self.send('c', 'other', origin='newer')
            self.sender.assert_not_called()
        finally:
            release.set()
        self.drain()
        self.sender.assert_called_once_with(9876, newest['messageId'], '站内信有新消息')

    def test_system_failure_preserves_letter_and_deduplication(self):
        self.sender.side_effect = OSError('sensitive error')
        self.assertEqual(self.send('a', kind='action')['status'], 'sent')
        self.drain()
        self.assertEqual(self.request()['issue'], UNAVAILABLE)
        self.assertEqual(self.box.listing()['unread'], 1)
        self.assertEqual(self.send('a', kind='action')['status'], 'existing')
        self.assertEqual(self.sender.call_count, 1)
        self.sender.side_effect = None
        self.sender.return_value = BLOCKED
        with self.assertRaisesRegex(ValueError, BLOCKED):
            self.request('testNotification')

    @patch.dict('os.environ', {'SystemRoot': 'Windows'})
    @patch('inbox.notifications.subprocess.run')
    def test_fixed_local_target_and_no_private_content(self, run):
        self.desktop.sender = show_windows
        run.return_value = subprocess.CompletedProcess([], 0)
        ident = self.send('a', kind='action')['messageId']
        self.drain()
        payload = json.loads(run.call_args.kwargs['input'])
        self.assertEqual(payload['url'], f'http://127.0.0.1:9876/#inbox/{ident}')
        self.assertEqual(payload['tag'], ident[:16])
        self.assertNotIn('private', str(payload))
        self.assertIn('待办', payload['heading'])
        self.request('testNotification')
        self.assertEqual(json.loads(run.call_args.kwargs['input'])['url'], 'http://127.0.0.1:9876/#inbox')
        with self.assertRaises(ValueError):
            show_windows(9876, 'https://example.invalid', 'test')
        self.assertEqual(run.call_count, 2)
        run.return_value = subprocess.CompletedProcess([], 2)
        self.assertEqual(show_windows(9876, '', 'test'), BLOCKED)
