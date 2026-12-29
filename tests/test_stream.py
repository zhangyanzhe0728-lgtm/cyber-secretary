import json
import sqlite3
from pathlib import Path
from queue import Queue
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import ConfigStore
from events import EventBus
from events.impl.dingtalk import DingTalkAccount, DingTalkSource
from integrations.dingtalk import DingTalkReceiver, DingTalkStream
from events.runtime import EventRuntime
from integrations.dingtalk_streams import DingTalkStreams
from sessions.codex import defaults as secretary_defaults


def document():
    return {'revision': 1, 'dingtalk': {'global': {'reconnectSeconds': 5},
            'accounts': [{'id': 'account', 'name': 'Account', 'profile': 'corp:user'}]},
            'sources': [{'id': 'source', 'name': 'Source', 'kind': 'dingtalk',
                         'config': {'accountId': 'account', 'conversations': [
                             {'id': 'chat', 'name': 'Chat', 'type': 'group'}]}}],
            'subscriptions': [{'id': 'messages', 'enabled': True,
                               'match': {'sourceId': 'source', 'type': 'dingtalk.message.received'}}],
            'secretary': secretary_defaults()}


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.document = document()
        self.seen = []
        self.bus = EventBus()
        self.bus.subscribe('test', {}, self.seen.append)
        entry = self.document['sources'][0]
        self.receiver = DingTalkReceiver(
            DingTalkSource(id=entry['id'], name=entry['name'], config=entry['config']),
            self.bus, DingTalkAccount(**self.document['dingtalk']['accounts'][0]),
            self.document['dingtalk']['global'], entry['config']['conversations'][0])
        self.payload = {'type': self.receiver.stream_type, 'conversation_id': 'chat',
                        'message_id': 'message', 'create_time': '2026-12-07 17:00:00',
                        'sender': 'Sender', 'sender_open_dingtalk_id': 'person', 'content': 'hello'}

    def test_mapping_and_dedup(self):
        self.assertTrue(self.receiver.receive(self.payload, '2026-12-07T09:00:00.123+00:00'))
        event = self.seen[0]
        self.assertEqual(event.data['content'], [{'type': 'text', 'text': 'hello'}])
        self.assertEqual(event.receivedAt, '2026-12-07T09:00:00.123+00:00')
        self.assertEqual(event.occurredAt, '2026-12-07T09:00:00+00:00')
        self.assertFalse(self.receiver.receive(self.payload, 'later'))
        self.assertFalse(self.receiver.receive({**self.payload, 'conversation_id': 'other'}, 'later'))

    def test_sender_and_mention_are_both_required(self):
        self.receiver.conversation.update(senders=[{'id': 'person', 'name': 'Sender'}], onlyAtMe=True)
        self.assertFalse(self.receiver.receive(self.payload, 'now'))
        payload = {**self.payload, 'type': self.receiver.stream_type,
                   'quoted_message': {'message_id': 'original'}}
        self.assertFalse(self.receiver.receive({**payload, 'sender_open_dingtalk_id': 'other'}, 'now'))
        self.assertTrue(self.receiver.receive(payload, 'now'))
        self.assertEqual(self.seen[0].data['replyToMessageId'], 'original')

    def test_stream_preserves_millisecond_message_time(self):
        payload = {**self.payload, 'event_time': 1796636588776}
        self.receiver.receive(payload, '2026-12-07T09:43:11.549688+00:00')
        self.assertEqual(self.seen[0].occurredAt, '2026-12-07T09:43:08.776000+00:00')

    def test_many_conversations_share_stream_and_routes(self):
        chats = self.document['sources'][0]['config']['conversations']
        chats.extend({'id': str(i), 'name': str(i), 'type': 'group'} for i in range(100))
        second = json.loads(json.dumps(self.document['sources'][0]))
        second['id'] = 'second'
        self.document['sources'].append(second)
        self.document['subscriptions'].append({'id': 'also', 'enabled': True,
            'match': {'sourceId': 'second', 'type': 'dingtalk.message.received'}})
        stream_source = DingTalkStreams()
        runtime = EventRuntime(SimpleNamespace(read=lambda: self.document), streams=[stream_source])
        with patch.object(DingTalkStream, 'start') as start:
            runtime.apply(self.document)
            self.assertEqual(start.call_count, 1)
            stream = next(iter(stream_source.streams.values()))
            scope = json.loads(stream.command()[stream.command().index('--filter-json') + 1])
            self.assertEqual(len(scope['value']), 101)
            self.assertEqual(scope['field'], 'conversation_id')
            self.assertEqual(len(stream_source.routes[('corp:user', stream.event_type, 'chat')]), 2)
            runtime.apply(self.document)
            self.assertEqual(start.call_count, 1)
            stream_source.handle(stream, 'ready', None)
            stream_source.handle(stream, 'transport', {'state': 'connected'})
            self.assertEqual(runtime.snapshot()['sources']['source']['state'], 'connected')
            stream_source.handle(stream, 'transport', {'state': 'connecting'})
            self.assertEqual(runtime.snapshot()['sources']['source']['state'], 'reconnecting')
            stream_source.handle(stream, 'exit', '{"retryable": false}')
            self.assertEqual(stream.state, 'error')
            self.assertEqual(stream.retry_at, 0)

    def test_transport_can_connect_before_ready(self):
        streams = DingTalkStreams()
        runtime = EventRuntime(SimpleNamespace(read=lambda: self.document), streams=[streams])
        with patch.object(DingTalkStream, 'start'):
            runtime.apply(self.document)
        stream = next(iter(streams.streams.values()))
        streams.handle(stream, 'transport', {'state':'connected'})
        self.assertNotEqual('connected', stream.state)
        streams.handle(stream, 'ready', None)
        self.assertEqual('connected', runtime.snapshot()['sources']['source']['state'])
        streams.handle(stream, 'transport', {'state':'connecting'})
        streams.handle(stream, 'ready', None)
        self.assertEqual('reconnecting', stream.state)

    def test_modes_are_scoped_and_bounded_per_profile(self):
        chats = self.document['sources'][0]['config']['conversations']
        chats.extend([{'id': 'direct', 'name': 'Direct', 'type': 'direct'},
                      {'id': 'mentions', 'name': 'Mentions', 'type': 'group', 'onlyAtMe': True}])
        stream_source = DingTalkStreams()
        runtime = EventRuntime(SimpleNamespace(read=lambda: self.document), streams=[stream_source])
        with patch.object(DingTalkStream, 'start'):
            runtime.apply(self.document)
        self.assertEqual(len(stream_source.streams), 3)
        for stream in stream_source.streams.values():
            self.assertEqual(len(stream.conversation_ids), 1)
            self.assertIn('--filter-json', stream.command())

    def test_stale_stream_cannot_publish_after_reconfiguration(self):
        stream_source = DingTalkStreams()
        runtime = EventRuntime(SimpleNamespace(read=lambda: self.document), streams=[stream_source])
        with patch.object(DingTalkStream, 'start'):
            runtime.apply(self.document)
            old = next(iter(stream_source.streams.values()))
            self.document['sources'][0]['config']['conversations'][0]['id'] = 'new'
            runtime.apply(self.document)
        stream_source.handle(old, 'message', (self.payload, 'now'))
        self.assertFalse(stream_source.last_events)

    def test_builtin_source_requires_no_connection_and_cannot_be_removed(self):
        with TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / 'config.json')
            document = store.read()
            self.assertEqual([s['match']['type'] for s in document['subscriptions']], ['owner.message'])
            stream_source = DingTalkStreams()
            runtime = EventRuntime(store, streams=[stream_source])
            runtime.apply(document)
            self.assertEqual(stream_source.streams, {})
            with self.assertRaises(ValueError):
                store.save({**document, 'sources': []})
            with self.assertRaises(ValueError):
                store.save({**document, 'subscriptions': [{'id': 'bad', 'enabled': True,
                    'match': {'sourceId': store.agent_source_id, 'type': 'dingtalk.message.received'}}]})

    def test_switch_drains_received_messages_before_restart(self):
        from desktop.storage import check_idle
        with TemporaryDirectory() as directory, patch.object(DingTalkStream, 'start'):
            store = ConfigStore(Path(directory) / 'config.json')
            sources = DingTalkStreams()
            runtime = EventRuntime(store, self.seen.append, streams=[sources])
            runtime.apply(self.document)
            stream = next(iter(sources.streams.values()))
            sources.inbox.put((stream, 'ready', None))
            for _ in range(2):
                sources.inbox.put((stream, 'message', (self.payload, '2026-12-07T09:00:00+00:00')))
            store.journal.draining = True
            route = store.journal.route
            def blocked_once(*args, **kwargs):
                if attempts.call_count == 1:
                    raise sqlite3.OperationalError('database is locked')
                return route(*args, **kwargs)
            with patch.object(store.journal, 'route', side_effect=blocked_once) as attempts:
                sources.close()
                self.assertEqual(attempts.call_count, 2)
            self.assertTrue(sources.inbox.empty())
            with self.assertRaisesRegex(ValueError, '正在投递'):
                check_idle(Path(directory))
            store.journal.recover(self.seen.append)
            self.assertEqual([], self.seen)
            reopened = ConfigStore(store.path)
            for _ in range(2):
                reopened.journal.recover(self.seen.append)
            self.assertEqual(len(self.seen), 1)
            self.assertEqual(self.seen[0].sourceId, 'source')

    def test_shutdown_reports_a_failed_write_instead_of_accepting_the_update(self):
        from events.routing import DurableBus
        with TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / 'config.json')
            self.receiver.receive(self.payload, '2026-12-07T09:00:00+00:00')
            store.journal.draining = True
            with patch.object(store.journal, 'route', side_effect=sqlite3.OperationalError('disk full')) as route:
                with self.assertRaises(sqlite3.OperationalError):
                    DurableBus(store, self.seen.append).publish(self.seen[0])
                self.assertEqual(3, route.call_count)
            self.assertTrue(store.journal.drain_failed)

    def test_stream_pipe_is_read_immediately_and_stops_on_stdin_eof(self):
        inbox = Queue()
        stream = DingTalkStream('corp:user', self.receiver.stream_type, ['chat'], inbox)
        script = ('import sys,json; print("[event] ready",flush=True);'
                  'print(json.dumps(' + repr(self.payload) + '),flush=True);sys.stdin.read()')
        with patch.object(stream, 'command', return_value=[sys.executable, '-u', '-c', script]):
            stream.start()
            try:
                self.assertEqual(inbox.get(timeout=5)[1], 'ready')
                message = inbox.get(timeout=5)
                self.assertEqual(message[1], 'message')
                self.assertEqual(message[2][0], self.payload)
            finally:
                stream.stop()
                stream.join()
        self.assertEqual(stream.process.returncode, 0)


if __name__ == '__main__':
    unittest.main()
