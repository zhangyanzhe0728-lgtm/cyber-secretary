"""本机合成时钟与临时数据库，覆盖一次性定时来源到实际事件队列的边界。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guide
from configuration import ConfigStore, assess_sample, initial_config, validate_config
from events import adapters
from events.routing import DurableBus


SLOT = datetime(2030, 1, 4, 8, 30, tzinfo=timezone.utc)
FRIDAY = datetime(2030, 1, 4, 7, tzinfo=timezone.utc)  # 上海时间周五 15:00


def scheduled(**options):
    cfg = dict(date='2030-01-04', time='16:30', zone='Asia/Shanghai', missed='latest')
    cfg.update(options)
    source = dict(id='single', kind='timer', name='一次性定时', config=cfg)
    doc = initial_config()
    doc['sources'].append(source)
    doc['subscriptions'].append(dict(id='capture', enabled=True, delivery='internal',
                                     match=dict(sourceId='single', type='timer.tick')))
    return doc


def weekly(**options):
    doc = scheduled(days='5')
    cfg = doc['sources'][-1]['config']
    del cfg['date']
    cfg.update({'time':'15:00', **options})
    return doc


class SlotTests(unittest.TestCase):
    def test_weekly_slot_and_next_tick_share_the_same_boundary(self):
        cfg = weekly()['sources'][-1]['config']
        previous = adapters.feeds.weekly_slot(cfg, FRIDAY - timedelta(seconds=1))
        self.assertEqual(previous, FRIDAY - timedelta(weeks=1))
        self.assertEqual(adapters.feeds.weekly_slot(cfg, FRIDAY), FRIDAY)
        self.assertEqual(adapters.next_tick(cfg, FRIDAY), '2030-01-11T15:00:00+08:00')
        # 纽约夏令时跳过 3 月 10 日的 02:30，前后均要跳过无效时段。
        cfg = dict(cfg, zone='America/New_York', days='7', time='02:30')
        gap = datetime(2030, 3, 11, tzinfo=timezone.utc)
        self.assertEqual(adapters.feeds.weekly_slot(cfg, gap).isoformat(), '2030-03-03T02:30:00-05:00')
        self.assertEqual(adapters.next_tick(cfg, gap), '2030-03-17T02:30:00-04:00')

    def test_timer_has_disjoint_forms_and_unchanged_weekly_behavior(self):
        adapter = adapters.sources['timer']
        self.assertEqual(set(adapter.settings), {'days', 'time', 'zone', 'missed'})
        self.assertEqual(set(adapter.alternate_settings), {'date', 'time', 'zone', 'missed'})
        doc = scheduled(days='5')
        with self.assertRaises(ValueError):
            validate_config(doc)
        source = doc['sources'][-1]
        del source['config']['date']
        validate_config(doc)
        self.assertIsNone(adapters.once_slot(source['config']))
        self.assertEqual(adapters.next_tick(source['config'], SLOT), '2030-01-11T16:30:00+08:00')
        self.assertEqual(len(list(adapters.timer(source, None, SLOT))), 1)
        self.assertFalse(list(adapters.timer(source, None, SLOT + timedelta(minutes=1))))
        self.assertEqual(len(list(adapters.timer(source, SLOT.timestamp(), SLOT + timedelta(days=7)))), 1)
        del source['config']['days']
        with self.assertRaises(ValueError):
            validate_config(doc)

    def test_reject_bad_date_time_timezone_and_dst_gaps_or_repeats(self):
        invalid = [dict(date='2030-02-29'), dict(date='2030-1-04'), dict(date='20300104'),
                   dict(time='24:00'), dict(time='2:30'), dict(time='16:30:00'),
                   dict(zone='unknown/nowhere'), dict(missed='forever'),
                   dict(date='2030-03-10', time='02:30', zone='America/New_York'),
                   dict(date='2030-11-03', time='01:30', zone='America/New_York')]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                validate_config(scheduled(**options))
        cfg = scheduled(date='2032-02-29', time='21:00', zone='Asia/Kathmandu')['sources'][-1]['config']
        self.assertEqual(adapters.once_slot(cfg).isoformat(), '2032-02-29T21:00:00+05:45')

    def test_stable_event_and_exact_trial_sample(self):
        doc = scheduled()
        source = doc['sources'][-1]
        slot = adapters.once_slot(source['config'])
        self.assertEqual(slot, SLOT)
        self.assertEqual(adapters.next_tick(source['config'], SLOT - timedelta(seconds=1)), slot.isoformat())
        self.assertIsNone(adapters.next_tick(source['config'], SLOT))
        event, = adapters.timer(source, None, SLOT)
        self.assertEqual((event.type, event.data['slot'], event.occurredAt),
                         ('timer.tick', slot.isoformat(), slot.isoformat()))
        late, = adapters.timer(source, None, SLOT + timedelta(days=45))
        self.assertEqual((late.id, late.data), (event.id, event.data))
        self.assertNotEqual(late.receivedAt, event.receivedAt)
        self.assertFalse(list(adapters.timer(source, SLOT.timestamp(), SLOT + timedelta(days=80))))
        sample = dict(sourceId=source['id'], type=event.type, data=event.data)
        self.assertEqual(assess_sample(doc, sample)[1], [doc['subscriptions'][-1]])
        for data in ({}, dict(slot='2030-01-11T16:30:00+08:00'), dict(slot='2030-01-04T16:30:00+09:00')):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, '计划'):
                assess_sample(doc, dict(sample, data=data))
        self.assertFalse(assess_sample(doc, dict(sample, sourceId='other'))[1])

    def test_skip_uses_the_scheduled_minute(self):
        source = scheduled(missed='skip')['sources'][-1]
        for delta, expected in [(-1, 0), (0, 1), (59.999, 1), (60, 0), (7 * 86400, 0)]:
            for cursor in (None, SLOT.timestamp()-10):
                with self.subTest(delta=delta, cursor=cursor):
                    self.assertEqual(len(list(adapters.timer(source, cursor, SLOT + timedelta(seconds=delta)))), expected)


class PollTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'config.json'
        self.inbox = []
        self.restart()

    def restart(self):
        self.config = ConfigStore(self.path)
        self.journal = self.config.journal
        self.poller = adapters.Poller(self.config, self.journal)
        self.bus = DurableBus(self.config, self.inbox.append)

    def save(self, doc, instant=None):
        with patch('configuration.datetime') as clock:
            clock.now.return_value = instant or SLOT - timedelta(days=1)
            return self.config.save(doc)

    def poll(self, *instants):
        # 一个 wait 对应一轮扫描。每次均按指定时刻前进，不实际等待。
        timeline = iter(instants)
        with patch.object(adapters, 'datetime') as clock, patch.object(adapters, 'time') as timer:
            def wait(_):
                now = next(timeline, None)
                if now is None:
                    return True
                clock.now.return_value = now
                timer.monotonic.return_value = now.timestamp()
                return False

            self.poller._loop(SimpleNamespace(wait=wait, is_set=lambda: False), self.bus, False)

    def test_cli_check_rejects_expired_new_plan_without_saving(self):
        plan = json.loads((guide.ROOT / 'examples' / 'weekly.json').read_text('utf-8'))
        plan['sources'][0]['config'] = scheduled()['sources'][-1]['config']
        path = self.path.with_name('plan.json')
        path.write_text(json.dumps(plan), 'utf-8')
        with patch('configuration.datetime') as clock, patch.object(guide, 'Local') as local:
            request = local.return_value.request
            request.return_value = self.config.read()
            for port in (None, 19999):
                args = SimpleNamespace(action='check', plan=path, port=port)
                clock.now.return_value = SLOT - timedelta(minutes=1)
                self.assertEqual(len(guide.execute(args)['samples']), 2)
                clock.now.return_value = SLOT
                with self.assertRaisesRegex(ValueError, '时间已到'):
                    guide.execute(args)
            self.assertEqual([c.args for c in request.call_args_list], [('config',), ('config',)])

    def test_weekly_retime_back_does_not_reuse_the_old_active_period(self):
        start = FRIDAY - timedelta(minutes=30)
        doc = self.save(weekly(), start)
        key = adapters.cursor_key(doc['sources'][-1])
        self.assertEqual(self.journal.active_since(key), start.timestamp())
        self.poll(start)
        doc['sources'][-1]['config']['time'] = '16:00'
        doc = self.save(doc, start + timedelta(minutes=5))
        self.assertIsNone(self.journal.active_since(key))
        doc['sources'][-1]['config']['time'] = '15:00'
        resumed = FRIDAY + timedelta(minutes=15)
        doc = self.save(doc, resumed)
        self.assertEqual(self.journal.cursor(key), start.timestamp())
        doc['subscriptions'][-1]['name'] = '仅改名'
        self.save(doc, resumed + timedelta(seconds=20))
        self.restart()
        self.assertEqual(self.journal.active_since(key), resumed.timestamp())
        self.poll(FRIDAY + timedelta(minutes=16))
        self.assertFalse(self.inbox)
        self.poll(FRIDAY + timedelta(weeks=1, minutes=5))
        self.assertEqual([e.data['slot'] for e in self.inbox], ['2030-01-11T15:00:00+08:00'])

    def test_weekly_confirmed_after_tick_never_fires_that_minute(self):
        approved = FRIDAY + timedelta(seconds=20)
        self.save(weekly(), approved)
        self.poll(approved, FRIDAY + timedelta(seconds=59))
        self.assertFalse(self.inbox)

    def test_weekly_first_poll_catches_up_only_after_confirmation(self):
        approved = FRIDAY + timedelta(seconds=20)
        doc = self.save(weekly(time='15:01'), approved)
        self.restart()
        self.poll(FRIDAY + timedelta(minutes=5))
        self.assertEqual([e.data['slot'] for e in self.inbox], ['2030-01-04T15:01:00+08:00'])
        next_week = FRIDAY + timedelta(weeks=1)
        doc['subscriptions'][-1]['enabled'] = False
        doc = self.save(doc, next_week)
        doc['subscriptions'][-1]['enabled'] = True
        self.save(doc, next_week + timedelta(minutes=2))
        self.restart()
        self.poll(next_week + timedelta(minutes=3))
        self.assertEqual(len(self.inbox), 1)

    def test_weekly_first_publish_error_retries_same_tick_after_the_minute(self):
        doc = self.save(weekly(missed='skip'), FRIDAY - timedelta(minutes=5))
        key = adapters.cursor_key(doc['sources'][-1])
        with patch.object(self.bus, 'publish_polled', side_effect=OSError()) as fail:
            self.poll(FRIDAY + timedelta(seconds=55))
            captured = fail.call_args.args[1]
        self.assertEqual(self.poller.states['single']['state'], 'error')
        self.assertIsNone(self.journal.cursor(key))
        self.poll(FRIDAY + timedelta(seconds=75), FRIDAY + timedelta(seconds=90))
        self.assertEqual(self.inbox, [captured])
        self.assertFalse(self.poller.retry)

    def test_weekly_retry_after_a_full_week_keeps_the_new_tick(self):
        self.save(weekly(missed='skip'), FRIDAY - timedelta(minutes=5))
        with patch.object(self.bus, 'publish_polled', side_effect=OSError()):
            self.poll(FRIDAY + timedelta(seconds=55), FRIDAY + timedelta(seconds=75))
        following = FRIDAY + timedelta(weeks=1)
        self.poll(following, following + timedelta(seconds=20))
        self.assertEqual([e.data['slot'] for e in self.inbox],
                         ['2030-01-04T15:00:00+08:00', '2030-01-11T15:00:00+08:00'])
        self.assertFalse(self.poller.retry)

    def test_failed_previous_queue_does_not_block_a_new_tick_in_another_queue(self):
        doc = self.save(weekly(time='16:30', missed='skip'))
        key = adapters.cursor_key(doc['sources'][-1])
        chosen, available = 'A', False
        attempts = []

        def queue_a(event):
            attempts.append(event)
            if not available:
                raise OSError()
            self.inbox.append(event)

        def records():
            with self.journal.db() as db:
                return [tuple(r) for r in db.execute('SELECT target,state,id FROM inbox ORDER BY rowid')]

        self.journal.automatic_target = lambda _: chosen
        self.journal.secretary_targets.update(('A', 'B'))
        self.journal.destinations.update(A=queue_a, B=self.inbox.append)
        self.poll(SLOT)
        first = attempts[0]
        self.assertEqual(records(), [('A', 'failed', first.id)])
        chosen = 'B'
        following = SLOT + timedelta(weeks=1)
        for seconds in (0, 15, 55):
            self.poll(following + timedelta(seconds=seconds))
            self.assertEqual([e.data['slot'] for e in self.inbox], ['2030-01-11T16:30:00+08:00'])
            self.assertEqual(records(), [('A', 'failed', first.id), ('B', 'queued', self.inbox[0].id)])
        second = self.inbox[0]
        self.assertEqual(second.receivedAt, following.isoformat())
        self.assertEqual(self.poller.states['single']['state'], 'error')
        available = True
        self.poll(following + timedelta(seconds=75))
        self.assertEqual(attempts, [first] * 5)
        self.assertEqual(self.inbox, [second, first])
        self.assertEqual(records(), [('A', 'queued', first.id), ('B', 'queued', second.id)])
        self.assertFalse(self.poller.retry)
        self.assertEqual(self.journal.cursor(key), following.timestamp()+75)
        self.assertEqual(self.poller.states['single']['state'], 'connected')

    def test_failed_previous_delivery_does_not_hide_a_skipped_week(self):
        from integrations.setup_schedule import observed
        doc = self.save(weekly(time='16:30', missed='skip'))
        key = adapters.cursor_key(doc['sources'][-1])
        review = dict(sources=doc['sources'][-1:], subscriptions=doc['subscriptions'][-1:])
        self.journal.secretary_targets.update(('A','B'))
        self.journal.automatic_target = lambda _: 'A'
        def offline(_):
            raise OSError()

        with patch.dict(self.journal.destinations, A=offline):
            self.poll(SLOT)
            self.journal.automatic_target = lambda _: 'B'
            self.journal.destinations['B'] = self.inbox.append
            late = SLOT + timedelta(weeks=1, minutes=2)
            self.poll(late)
            self.assertEqual(self.poller.states['single']['state'], 'error')
            self.assertEqual(self.journal.cursor(key), late.timestamp())
            self.assertEqual(observed(self.config, None, review)['stage'], 'skipped')
            self.assertEqual(len(self.poller.retry[key][0]), 1)
        self.journal.destinations.update(A=self.inbox.append, B=self.inbox.append)
        self.poll(late + timedelta(seconds=30), late + timedelta(days=1))
        self.assertEqual([event.data['slot'] for event in self.inbox], ['2030-01-04T16:30:00+08:00'])
        self.assertEqual(observed(self.config, None, review)['stage'], 'skipped')
        self.assertFalse(self.poller.retry)

    def test_restart_with_original_queue_offline_restores_only_received_events(self):
        def offline(_):
            raise OSError()

        for index, plan in enumerate((weekly(time='16:30', missed='skip'), weekly(time='16:30'),
                                      scheduled(missed='skip'), scheduled())):
            with self.subTest(plan=plan['sources'][-1]['config']):
                self.path = self.path.with_name(f'config-{index}.json')
                self.restart()
                self.save(plan)
                self.journal.automatic_target = lambda _: 'A'
                self.journal.secretary_targets.add('A')
                self.journal.destinations['A'] = offline
                self.poll(SLOT)
                self.restart()
                original, other = [], []
                self.journal.secretary_targets.update(('A', 'B'))
                self.journal.destinations.update(A=offline, B=other.append)
                self.journal.automatic_target = lambda _: 'B'
                self.journal.recover(other.append)
                self.poll(SLOT + timedelta(seconds=15))
                self.assertEqual(self.poller.states['single']['state'], 'error')
                self.journal.destinations['A'] = original.append
                self.poll(SLOT + timedelta(minutes=3), SLOT + timedelta(minutes=5))
                self.assertEqual([e.receivedAt for e in original], [SLOT.isoformat()])
                self.assertFalse(other)
                self.assertFalse(self.poller.retry)
                self.journal.recover(other.append)
                self.assertEqual(len(original), 1)

    def test_old_failures_do_not_migrate_to_a_rescheduled_source(self):
        def offline(_):
            raise OSError()

        doc = self.save(weekly(time='16:30', missed='skip'))
        self.bus = DurableBus(self.config, offline)
        self.poll(SLOT)
        doc['sources'][-1]['config']['time'] = '17:00'
        self.save(doc, SLOT + timedelta(minutes=1))
        self.restart()
        self.poll(SLOT + timedelta(minutes=2), SLOT + timedelta(minutes=30))
        self.assertEqual([event.data['slot'] for event in self.inbox], ['2030-01-04T17:00:00+08:00'])

    def test_several_unrecorded_ticks_retry_independently_without_republishing_successes(self):
        self.save(weekly(time='16:30', missed='skip'))
        attempts = []
        publish = self.bus.publish_polled
        blocked = {SLOT.isoformat(), (SLOT + timedelta(weeks=1)).isoformat()}

        def unavailable(source, event):
            attempts.append(event)
            if event.receivedAt in blocked:
                raise OSError()
            return publish(source, event)

        third = SLOT + timedelta(weeks=2)
        with patch.object(self.bus, 'publish_polled', side_effect=unavailable):
            self.poll(SLOT, SLOT + timedelta(weeks=1), third)
            self.assertEqual([e.receivedAt for e in self.inbox], [third.isoformat()])
            blocked.remove(SLOT.isoformat())
            self.poll(third + timedelta(seconds=15), third + timedelta(seconds=55))
            self.assertEqual([e.receivedAt for e in self.inbox], [third.isoformat(), SLOT.isoformat()])
            blocked.clear()
            self.poll(third + timedelta(seconds=75))
        self.assertEqual([e.receivedAt for e in self.inbox],
                         [third.isoformat(), SLOT.isoformat(), (SLOT+timedelta(weeks=1)).isoformat()])
        self.assertEqual([attempts.count(event) for event in self.inbox], [1, 4, 5])
        self.assertEqual(len({e.id for e in self.inbox}), 3)
        self.assertFalse(self.poller.retry)

    def test_non_timer_batch_still_stops_at_first_error_and_preserves_cursor(self):
        source = dict(id='stream', kind='synthetic', config={})
        key = adapters.cursor_key(source)
        self.journal.cursor(key, SLOT.timestamp()-120)
        calls = []

        def unavailable(_, event):
            calls.append(event)
            return {'queue': OSError()}

        adapter = SimpleNamespace(next_run=None, one_shot_at=None, contextual=False,
                                  poll=lambda *_: iter(('first', 'second')))
        with self.assertRaisesRegex(RuntimeError, '入队失败'):
            self.poller._poll(adapter, source, key, SLOT, threading.Event(),
                              SimpleNamespace(publish_polled=unavailable))
        self.assertEqual(calls, ['first'])
        self.assertEqual(self.journal.cursor(key), SLOT.timestamp()-120)
        self.assertFalse(self.poller.retry)

    def test_recover_activation_after_file_replace_before_version_commit(self):
        doc = weekly()
        key = adapters.cursor_key(doc['sources'][-1])
        with patch.object(self.journal, 'remember', side_effect=OSError()), self.assertRaises(OSError):
            self.save(doc, FRIDAY + timedelta(seconds=20))
        written = FRIDAY.timestamp() + 20
        os.utime(self.path, (written, written))
        self.restart()
        self.assertEqual(self.journal.active_since(key), written)
        self.assertEqual(self.journal.revision(2), self.config.read())
        self.poll(FRIDAY + timedelta(seconds=25))
        self.assertFalse(self.inbox)

    def test_weekly_pause_and_resume_while_publishing_invalidates_old_snapshot(self):
        doc = self.save(weekly(), FRIDAY - timedelta(minutes=5))
        key = adapters.cursor_key(doc['sources'][-1])
        original = self.bus.publish_polled

        def pause_then_resume(source, event):
            doc['subscriptions'][-1]['enabled'] = False
            paused = self.save(doc, FRIDAY + timedelta(seconds=1))
            paused['subscriptions'][-1]['enabled'] = True
            self.save(paused, FRIDAY + timedelta(seconds=2))
            return original(source, event)

        with patch.object(self.bus, 'publish_polled', side_effect=pause_then_resume):
            self.poll(FRIDAY)
        self.assertIsNone(self.journal.cursor(key))
        self.assertFalse(self.poller.retry)
        self.poll(FRIDAY + timedelta(seconds=20))
        self.assertFalse(self.inbox)

    def test_changes_check_expiry_without_breaking_restart_or_unrelated_save(self):
        with self.assertRaisesRegex(ValueError, '时间已到'):
            self.save(scheduled(), SLOT)
        doc = self.save(scheduled())
        with patch('configuration.datetime') as clock:
            clock.now.return_value = SLOT + timedelta(days=1)
            self.restart()
        self.assertEqual(self.config.read(), doc)
        doc['subscriptions'][-1]['name'] = '名称可调整'
        doc = self.save(doc, SLOT)
        for change in ('date', 'new-subscription'):
            changed = deepcopy(doc)
            if change == 'date':
                changed['sources'][-1]['config']['date'] = '2030-01-03'
            else:
                changed['subscriptions'].append(dict(changed['subscriptions'][-1], id='extra'))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, '时间已到'):
                self.save(changed, SLOT)
        doc['subscriptions'][-1]['enabled'] = False
        doc = self.save(doc, SLOT)
        doc['subscriptions'][-1]['enabled'] = True
        with self.assertRaisesRegex(ValueError, '时间已到'):
            self.save(doc, SLOT)
        doc['sources'][-1]['config']['date'] = '2030-01-05'
        self.save(doc, SLOT)

    def test_no_early_event_or_idle_cursor_writes_and_no_restart_replay(self):
        source = self.save(scheduled())['sources'][-1]
        key = adapters.cursor_key(source)
        with patch.object(self.journal, 'cursor', wraps=self.journal.cursor) as cursor:
            self.poll(*(SLOT - timedelta(minutes=i) for i in range(15, 0, -1)))
            self.assertFalse(cursor.called)
            self.assertFalse(self.poller.states['single']['finished'])
            self.assertFalse(self.inbox)
            self.poll(SLOT)
            self.assertTrue(self.poller.states['single']['finished'])
            self.assertEqual(self.poller.states['single']['oneShotAt'], '2030-01-04T16:30:00+08:00')
            cursor.reset_mock()
            self.poll(*(SLOT + timedelta(days=i) for i in range(1, 100)))
            self.assertFalse(cursor.called)
        self.assertEqual(self.journal.cursor(key), SLOT.timestamp())
        self.restart()
        self.poll(SLOT + timedelta(days=107))
        self.assertTrue(self.poller.states['single']['finished'])
        self.assertEqual(len(self.inbox), 1)

    def test_initial_launch_after_due_time_uses_saved_policy(self):
        doc = scheduled()
        doc['sources'].append(dict(scheduled(missed='skip')['sources'][-1], id='skip'))
        doc['subscriptions'].append(dict(doc['subscriptions'][-1], id='ignore',
                                         match=dict(sourceId='skip', type='timer.tick')))
        self.save(doc)
        for days in (2, 9):
            self.restart()
            self.poll(SLOT + timedelta(days=days))
            self.assertTrue(all(self.poller.states[s]['finished'] for s in ('single', 'skip')))
        self.assertEqual([e.sourceId for e in self.inbox], ['single'])
        self.assertEqual(self.journal.cursor(adapters.cursor_key(doc['sources'][-1])),
                         (SLOT + timedelta(days=2)).timestamp())

    def test_delivery_failure_at_slot_end_retries_original_event(self):
        source = self.save(scheduled(missed='skip'))['sources'][-1]
        key = adapters.cursor_key(source)
        failed = []

        def unavailable(event):
            failed.append(event)
            raise RuntimeError('synthetic')

        self.bus = DurableBus(self.config, unavailable)
        self.poll(SLOT + timedelta(seconds=59))
        self.assertEqual(self.poller.states['single']['state'], 'error')
        self.assertIsNone(self.journal.cursor(key))
        self.bus = DurableBus(self.config, self.inbox.append)
        self.poll(SLOT + timedelta(seconds=75))
        self.assertEqual(self.inbox, failed)
        self.assertEqual(len(self.inbox), 1)
        self.assertEqual(self.journal.cursor(key), SLOT.timestamp()+75)
        self.assertFalse(self.poller.retry)

    def test_queued_before_cursor_write_is_not_repeated_on_restart(self):
        source = self.save(scheduled())['sources'][-1]
        original = self.journal.cursor

        def crash(key, value=None):
            if value is not None:
                raise OSError()
            return original(key)

        with patch.object(self.journal, 'cursor', side_effect=crash):
            self.poll(SLOT)
        self.assertEqual(len(self.inbox), 1)
        self.assertIsNone(original(adapters.cursor_key(source)))
        self.restart()
        self.poll(SLOT + timedelta(days=1))
        self.assertEqual(len(self.inbox), 1)
        self.assertTrue(self.poller.states['single']['finished'])

    def test_reschedule_then_pause_between_collection_and_publication(self):
        doc = self.save(scheduled())
        original = self.bus.publish_polled

        def change(source, event):
            updated = self.config.read()
            if source['config']['date'] == '2030-01-04':
                updated['sources'][-1]['config']['date'] = '2030-01-05'
            else:
                updated['subscriptions'][-1]['enabled'] = False
            self.save(updated)
            return original(source, event)

        with patch.object(self.bus, 'publish_polled', side_effect=change):
            self.poll(SLOT, SLOT + timedelta(days=1), SLOT + timedelta(days=2))
        self.assertFalse(self.inbox)
        self.assertFalse(self.poller.retry)
        self.assertEqual(self.poller.states['single']['state'], 'paused')
        self.assertIsNone(self.journal.cursor(adapters.cursor_key(doc['sources'][-1])))
        self.assertIsNone(self.journal.cursor(adapters.cursor_key(self.config.read()['sources'][-1])))
        with self.journal.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inbox').fetchone()[0], 0)

    def test_capture_commits_before_config_unlock_and_delivery_does_not_hold_it(self):
        doc = self.save(scheduled())
        observed = []

        def deliver(event):
            with self.journal.db() as db:
                row = db.execute('SELECT state,revision FROM inbox WHERE id=?', (event.id,)).fetchone()
                observed.append(tuple(row))

            def pause():
                updated = self.config.read()
                updated['subscriptions'][-1]['enabled'] = False
                self.save(updated)

            worker = threading.Thread(target=pause)
            worker.start()
            worker.join(3)
            observed.append(worker.is_alive())

        self.bus = DurableBus(self.config, deliver)
        self.poll(SLOT)
        self.assertEqual(observed, [('pending', doc['revision']), False])
        self.assertFalse(self.config.read()['subscriptions'][-1]['enabled'])
        with self.journal.db() as db:
            self.assertEqual(db.execute('SELECT state FROM inbox').fetchone()[0], 'queued')
