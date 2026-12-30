"""临时双秘书、真实本地投递和信箱。音频设备为替身，不播放或上传任何声音。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from configuration import ConfigStore
from events import Event as Message
from guide import prepare
from inbox import api, speech, threads
from inbox.announcements import prompt, UNAVAILABLE, _binding, _quiet
from inbox.notifications import DesktopNotifications
from sessions.roles import DEFAULT, profiles, target_for

if __package__:
    from .test_architecture import equipment_plan
else:
    from test_architecture import equipment_plan


SECOND = 'r' + '8' * 16
WHEN = '2031-01-01T00:00:00Z'


class AnnouncementTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = ConfigStore(self.root / 'config.json')
        self.addCleanup(self.config.setup.connections.close)
        self.journal = self.config.journal
        self.box = self.config.mailbox
        for role in (DEFAULT, SECOND):
            for provider in ('codex', 'codebuddy', 'api_' + '8' * 24):
                target = target_for(role, provider)
                self.journal.secretary_targets.add(target)
                self.journal.destinations[target] = lambda *_: None
        doc = prepare(self.config.read(), equipment_plan())
        doc['secretary']['enabled'] = True
        self.config.save(doc)
        self.played = []
        self.enterContext(patch('inbox.announcements.local_speaker', return_value=self.play))
        self.attach()

    def attach(self):
        self.box.notifications = DesktopNotifications(self.box, 0, Mock(return_value=''))
        self.addCleanup(self.box.notifications.close)
        self.voice = self.box.notifications.announcements

    def play(self, text, stop, current):
        if current() and not stop.is_set():
            self.played.append(text)

    def hold_playback(self):
        started, release = Event(), Event()

        def speaking(text, stop, current):
            started.set()
            release.wait(20)
            self.play(text, stop, current)

        self.voice.speaker = speaking
        return started, release

    def request(self, action='announcements', **kw):
        return api.handle(self.config, None, dict(action=action, **kw))

    def settings(self, **kw):
        old = self.request()
        return self.request('saveAnnouncements', version=old['version'], prefs={**old['prefs'], **kw})

    def drain(self):
        self.screened()
        self.voice.worker.submit(lambda: None).result(timeout=6)

    def screened(self):
        self.voice.screen.submit(lambda: None).result(timeout=6)

    def route(self, ident):
        event = Message(ident, 'equipment', 'manual.request', WHEN, WHEN, {'text': '借用投影仪'})
        hits, state = self.journal.route(self.config.read(), event, lambda *_: None)
        self.assertEqual((hits, state), (['return-request'], 'queued'))

    def deliver(self, key, *, kind='notice', case=None):
        self.route(key)
        return self.box.send('return-request', key, 'equipment', dict(
            kind=kind, requestKey=key, purpose='test', caseKey=case or key, title='private title',
            body='private body'), update_notice=kind == 'notice')['messageId']

    def assign(self, role=SECOND, *, paused=False, provider='codebuddy'):
        doc = self.config.read()
        doc['team'] = dict(roles=profiles(doc)[:1] + [dict(id=SECOND, name='乙', paused=paused,
                            instructions='', automationProvider=provider)], assignments={'return-request':role})
        self.config.save(doc, team_change=True)

    def test_manual_preview_stops_before_playing_and_accepts_only_preset_keys(self):
        self.assertFalse(self.request()['prefs']['enabled'])
        self.deliver('before')
        self.drain()
        self.assertFalse(self.played)
        self.assertEqual(self.box.listing()['unread'], 1)
        self.request('testAnnouncement', kind='progress', style='standard')
        self.drain()
        self.assertEqual(self.played, [prompt('progress')])
        for bad in ('private', {}, 12):
            with self.assertRaises(ValueError):
                self.request('testAnnouncement', kind='pending', style=bad)
        with self.assertRaises(ValueError):
            self.request('testAnnouncement', kind='pending', style='standard', text='private')
        self.assertFalse(self.request()['prefs']['enabled'])
        self.assertFalse(self.request('notifications')['enabled'])

    def test_no_message_text_at_playback_and_idempotent_receipt(self):
        self.settings(enabled=True, style='brief')
        mid = self.deliver('first')
        self.drain()
        version = self.box.detail(mid)['updated']
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.box.notify(mid, version), range(10)))
        self.deliver('second', kind='action')
        self.drain()
        self.assertEqual(self.played, [prompt('progress', 'brief'), prompt('pending', 'brief')])
        self.assertEqual(self.box.listing()['unread'], 2)
        self.box.notifications.sender.assert_not_called()
        self.assertNotIn('private', repr(self.request()))
        self.box.notifications.close()
        self.attach()
        self.assertTrue(self.request()['prefs']['enabled'])
        self.drain()
        self.assertEqual(len(self.played), 2)

    def test_roles_are_opt_in_and_original_ownership_is_rechecked(self):
        self.settings(enabled=True)
        self.assign()
        self.deliver('unselected')
        self.drain()
        self.assertEqual(self.played, [])
        self.settings(roles=[SECOND])
        for idx, engine in enumerate(('codex', 'codebuddy', 'api_' + '8' * 24)):
            self.assign(provider=engine)
            self.deliver('accepted' + str(idx))
            self.drain()
            self.assertEqual(self.played, [prompt('progress')] * (idx+1))
        self.assign(DEFAULT)
        self.deliver('other')
        self.drain()
        self.assertEqual(len(self.played), 3)
        self.assign()
        gate = Event()
        self.voice.worker.submit(gate.wait, 5)
        try:
            mid = self.deliver('mismatched')
            with self.box.db(True) as db:
                db.execute("UPDATE letter_targets SET target='secretary' WHERE letter=?", (mid,))
        finally:
            gate.set()
        self.drain()
        self.assertEqual(len(self.played), 3)
        self.assertEqual(self.request()['issue'], UNAVAILABLE)

    def test_filtered_letters_do_not_use_playback_slots(self):
        self.assign(DEFAULT)
        for skipped in ('role', 'kind', 'expired'):
            with self.subTest(skipped=skipped):
                self.played.clear()
                expired = []
                if skipped == 'expired':
                    self.settings(enabled=False)
                    for i in range(7):
                        mid = self.deliver(f'expired-{i}', kind='action')
                        expired.append((mid, self.box.detail(mid)['updated']))
                    with self.box.db(True) as db:
                        db.executemany("UPDATE letters SET expires='2001-01-01T00:00:00Z' WHERE id=?",
                                       [(mid,) for mid, _ in expired])
                self.settings(enabled=True, pendingOnly=True, roles=[DEFAULT])
                started, release = self.hold_playback()
                try:
                    self.deliver(skipped + '-first', kind='action')
                    self.assertTrue(started.wait(5))
                    if skipped == 'role':
                        self.assign(SECOND)
                    if expired:
                        for mid, version in expired:
                            self.box.notify(mid, version)
                    else:
                        for i in range(7):
                            self.deliver(f'{skipped}-{i}', kind='notice' if skipped == 'kind' else 'action')
                    self.assign(DEFAULT)
                    self.deliver(skipped + '-last', kind='action')
                    self.screened()
                    self.assertEqual(len(self.voice.waiting), 2)
                finally:
                    release.set()
                self.drain()
                self.assertEqual(self.played, [prompt('pending')] * 2)
                self.assertEqual(self.request()['issue'], '')
        self.assertEqual(self.box.listing()['unread'], 27)

    def test_playback_limit_applies_to_eligible_letters(self):
        self.settings(enabled=True)
        release = Event()
        self.voice.worker.submit(release.wait, 20)
        try:
            for i in range(9):
                self.deliver(f'accepted-{i}')
            self.screened()
            self.assertEqual(len(self.voice.waiting), 8)
        finally:
            release.set()
        self.drain()
        self.assertEqual(self.played, [prompt('progress')] * 8)
        self.assertEqual(self.box.listing()['unread'], 9)

    def test_full_queue_rechecks_versions_read_state_expiration_and_paused_roles(self):
        for scenario in ('replace', 'read', 'expire', 'pause', 'head'):
            with self.subTest(scenario=scenario):
                self.played.clear()
                self.assign(DEFAULT)
                self.settings(enabled=True, roles=[DEFAULT, SECOND])
                started, release = self.hold_playback()
                case = 'same' if scenario == 'replace' else None
                try:
                    ids = [self.deliver(scenario + '-0', case=case)]
                    self.assertTrue(started.wait(5))
                    if scenario == 'pause':
                        self.assign(SECOND)
                    for i in range(1, 8):
                        ids.append(self.deliver(f'{scenario}-{i}', case=case))
                        self.screened()
                    self.assertEqual(len(self.voice.waiting), 8)
                    if scenario == 'pause':
                        self.assign(DEFAULT, paused=True)
                    if scenario in ('pause', 'head', 'read'):
                        for mid in ids if scenario == 'read' else ids[:1]:
                            self.request('open', id=mid)
                    if scenario == 'expire':
                        with self.box.db(True) as db:
                            db.executemany("UPDATE letters SET expires='2001-01-01T00:00:00Z' WHERE id=?",
                                           [(mid,) for mid in ids])
                    latest = self.deliver(scenario + '-8', case=case, kind='notice' if case else 'action')
                    self.screened()
                    self.assertEqual(self.voice.waiting[-1][3:5], (latest, self.box.detail(latest)['updated']))
                    self.assertLessEqual(len(self.voice.waiting), 8)
                finally:
                    release.set()
                self.drain()
                earlier = [prompt('progress')] * 7 if scenario == 'head' else []
                self.assertEqual(self.played, earlier + [prompt('progress' if case else 'pending')])
                self.assertEqual(self.request()['issue'], '')

    def test_changed_authorization_releases_slots_while_speaker_is_stopping(self):
        self.assign(DEFAULT)
        self.settings(enabled=True, roles=[DEFAULT])
        started, release = self.hold_playback()
        try:
            for i in range(8):
                self.deliver(f'old-{i}')
            self.screened()
            self.assertTrue(started.wait(5))
            self.settings(roles=[SECOND])
            self.assign(SECOND)
            self.deliver('new', kind='action')
            self.screened()
        finally:
            release.set()
        self.drain()
        self.assertEqual(self.played, [prompt('pending')])
        self.assertEqual(self.box.listing()['unread'], 9)

    def test_slow_screening_does_not_block_delivery_or_survive_permission_change_or_deadline(self):
        self.assign(DEFAULT)
        self.settings(enabled=True)
        eligible = self.voice._eligible
        for action in ('revoke', 'timeout'):
            started, release = Event(), Event()

            def slow(*args):
                result = eligible(*args)
                started.set()
                release.wait(10)
                return result

            with patch.object(self.voice, '_eligible', side_effect=slow), patch('inbox.announcements.time') as clock:
                clock.monotonic.return_value = 100
                try:
                    self.deliver(action)
                    self.assertTrue(started.wait(5))
                    self.assertFalse(self.voice.waiting)
                    if action == 'revoke':
                        self.settings(roles=[SECOND])
                        self.settings(roles=[DEFAULT])
                    else:
                        clock.monotonic.return_value = 131
                finally:
                    release.set()
                self.drain()
                self.assertFalse(self.played)
        self.deliver('new')
        self.drain()
        self.assertEqual(self.played, [prompt('progress')])
        self.assertEqual(self.box.listing()['unread'], 3)

    def test_revocation_pause_read_or_replacement_after_synthesis(self):
        self.assign()
        self.settings(enabled=True, roles=[SECOND])
        for action in ('revoke', 'pause', 'read', 'expire', 'replace', 'stop', 'mute'):
            self.assign()
            self.settings(muted=False, roles=[SECOND])
            entered, release = Event(), Event()

            def ready(text, stop, current):
                entered.set()
                release.wait(4)
                self.play(text, stop, current)

            self.voice.speaker = ready
            mid = self.deliver(action)
            try:
                self.assertTrue(entered.wait(3))
                if action == 'revoke':
                    self.settings(roles=[DEFAULT])
                if action == 'pause':
                    self.assign(paused=True)
                if action == 'read':
                    self.request('open', id=mid)
                if action == 'expire':
                    with self.box.db(True) as db:
                        db.execute("UPDATE letters SET expires='2001-01-01T00:00:00Z' WHERE id=?", (mid,))
                if action == 'replace':
                    self.deliver('update', case=action)
                if action == 'stop':
                    self.request('stopAnnouncements')
                if action == 'mute':
                    self.settings(muted=True)
            finally:
                release.set()
            self.drain()
            self.assertEqual(len(self.played), int(action in ('replace', 'stop', 'mute')), action)
            self.assertEqual(bool(self.box.detail(mid)['unread']), action != 'read')
        self.assertEqual(self.played, [prompt('progress')])

    def test_thread_confirmation_filter_and_no_replay_on_unmute(self):
        self.settings(enabled=True, pendingOnly=True)
        self.deliver('message')
        self.route('draft')
        threads.write(self.box, 'return-request', 'draft', 'equipment', purpose='draft', case_key='item',
                      request_key='request', title='private title', state='attention', expected='',
                      body='private body', resource_version='1', confirm_label='private action')
        self.drain()
        self.assertEqual(self.played, [prompt('pending')])
        self.settings(muted=True)
        self.deliver('muted', kind='action')
        with self.assertRaises(ValueError):
            self.request('testAnnouncement', style='standard', kind='pending')
        self.settings(muted=False)
        self.drain()
        self.assertEqual(self.played, [prompt('pending')])

    def test_shutdown_cancels_active_and_drops_waiting_playback(self):
        self.settings(enabled=True)
        active, silent = Event(), Event()

        def speaker(text, stop, current):
            active.set()
            if stop.wait(4):
                silent.set()

        self.voice.speaker = Mock(side_effect=speaker)
        self.deliver('active')
        self.assertTrue(active.wait(3))
        self.deliver('queued')
        self.box.notifications.close()
        self.assertTrue(silent.is_set())
        self.voice.speaker.assert_called_once()
        self.assertEqual(self.box.listing()['unread'], 2)

    def test_capture_stops_sound_before_return_and_expires(self):
        self.settings(enabled=True)
        started, silent = Event(), Event()

        def speaking(text, stop, current):
            started.set()
            if stop.wait(4):
                silent.set()

        self.voice.speaker = speaking
        mid = self.deliver('active')
        self.assertTrue(started.wait(3))
        self.deliver('queued')
        capture = self.request('announcementCapture', phase='begin')
        self.assertTrue(silent.is_set())
        self.assertTrue(self.request()['recording'])
        with self.assertRaises(ValueError):
            self.request('announcementCapture', phase='begin')
        with self.assertRaises(ValueError):
            self.request('announcementCapture', phase='end', token='other')
        self.request('announcementCapture', phase='renew', **capture)
        self.voice.speaker = self.play
        self.deliver('recording')
        self.request('announcementCapture', phase='end', **capture)
        self.drain()
        self.assertFalse(self.played)
        self.assertTrue(self.box.detail(mid)['unread'])
        self.request('announcementCapture', phase='begin')
        self.voice.expires = 0
        self.deliver('after')
        self.drain()
        self.assertEqual(self.played, [prompt('progress')])

    def test_speaker_failure_keeps_letter_and_stop_does_not_cancel_tasks(self):
        self.settings(enabled=True)
        self.voice.speaker = Mock(side_effect=OSError('private'))
        mid = self.deliver('failure', kind='action')
        self.drain()
        self.assertEqual(self.request()['issue'], UNAVAILABLE)
        self.assertNotIn('private', repr(self.request()))
        self.request('stopAnnouncements')
        self.assertEqual(self.box.detail(mid)['state'], 'pending')
        self.assertEqual(self.box.listing()['unread'], 1)
        self.assertEqual(self.journal.target_for('failure'), 'secretary')

    def test_quiet_hours_include_start_and_exclude_end_even_at_midnight(self):
        with patch('inbox.announcements.datetime') as clock:
            for window, now, expected in [
                (['22:00', '08:00'], '22:00', True), (['22:00', '08:00'], '00:01', True),
                (['22:00', '08:00'], '08:00', False), (['08:00', '16:30'], '12:00', True),
                (['08:00', '16:30'], '16:30', False)]:
                clock.now.return_value = datetime.fromisoformat('2030-11-03T' + now)
                self.assertEqual(_quiet(dict(quiet=window)), expected)
            self.settings(enabled=True, quiet=['16:30', '18:00'])
            self.deliver('quiet')
            self.drain()
            self.assertFalse(self.played)

    def test_installed_upgrade_stays_in_same_install_and_import_resets(self):
        def installed(home, ident):
            folder = self.root / home / 'workspaces' / ident
            folder.mkdir(parents=True)
            (folder / '.managed').touch()
            return _binding(Mock(path=folder / self.box.path.name))

        before = installed('one', '1' * 24)
        self.assertEqual(before, installed('one', '2' * 24))
        self.assertNotEqual(before, installed('two', '1' * 24))
        self.assertNotEqual(before, _binding(self.box))

    def test_device_identity_failure_disables_stored_playback(self):
        self.settings(enabled=True)
        self.box.notifications.close()
        with patch('inbox.announcements._binding', side_effect=OSError('private')):
            self.attach()
        self.assertFalse(self.request()['prefs']['enabled'])
        self.assertNotIn('private', repr(self.request()))
        self.deliver('unknown')
        self.drain()
        self.assertFalse(self.played)

    def test_stale_edit_invalid_setting_and_copy_not_reenabled(self):
        old = self.request()
        self.settings(enabled=True, style='brief')
        with self.assertRaises(ValueError):
            self.request('saveAnnouncements', version=old['version'], prefs=old['prefs'])
        for prefs in (dict(quiet=['22:00', '25:00']), dict(quiet=['01:10', '01:10']),
                      dict(style='other'), dict(enabled='true'), dict(roles=[]), dict(roles=[SECOND]),
                      dict(body='private'), dict(roles=[DEFAULT,DEFAULT])):
            with self.assertRaises(ValueError):
                self.settings(**prefs)
        self.box.notifications.close()
        dest = self.root / 'new'
        dest.mkdir()
        shutil.copyfile(self.box.path, dest / self.box.path.name)
        copied = ConfigStore(dest / 'config.json')
        self.addCleanup(copied.setup.connections.close)
        moved = DesktopNotifications(copied.mailbox, 0, Mock())
        self.addCleanup(moved.close)
        state = moved.announcements.handle({'action':'announcements'})
        self.assertFalse(state['prefs']['enabled'])
        self.assertEqual(state['prefs']['style'], 'brief')


class PlaybackTests(TestCase):
    @patch('inbox.speech.subprocess.CREATE_NO_WINDOW', 0x08000000, create=True)
    @patch.dict('inbox.speech.os.environ', {'SystemRoot': 'C:/Windows'})
    @patch('inbox.speech.subprocess.Popen')
    def test_windows_stops_at_gate_or_reaps_player(self, popen):
        for permit in (False, True):
            proc = Mock()
            popen.return_value.__enter__.return_value = proc
            proc.poll.return_value = proc.returncode = None
            proc.stdout.readline.return_value = b'ready\n'
            stop = Event()

            def write(data):
                if data == b'play\n':
                    stop.set()

            proc.stdin.write.side_effect = write
            speech._windows(prompt('progress'), stop, lambda: permit)
            self.assertEqual(stop.is_set(), permit)
            self.assertEqual(proc.stdin.write.call_count, 1 + int(permit))
            self.assertNotIn(prompt('progress'), repr(popen.call_args))
            self.assertEqual(popen.call_args.kwargs['creationflags'], 0x08000000)
            proc.kill.assert_called_once()

    @patch('inbox.speech.subprocess.Popen')
    @patch('inbox.speech.subprocess.run')
    def test_mac_requires_installed_chinese_and_current_authorization(self, voices, popen):
        voices.return_value = subprocess.CompletedProcess([], 0, b'Alex             en_US    # ...')
        with self.assertRaises(OSError):
            speech._macos(prompt('progress'), Event(), lambda: True)
        voices.return_value.stdout += b'\nMy Chinese Voice  zh_CN    # ...'
        speech._macos(prompt('progress'), Event(), lambda: False)
        popen.assert_not_called()
        proc = popen.return_value.__enter__.return_value
        proc.poll.return_value = 0
        proc.returncode = 0
        speech._macos(prompt('progress'), Event(), lambda: True)
        self.assertEqual(popen.call_args.args[0], ['/usr/bin/say', '-v', 'My Chinese Voice'])
        proc.stdin.write.assert_called_once_with(prompt('progress').encode())
        self.assertNotIn('shell', popen.call_args.kwargs)
