"""钉钉实时来源。复用通道，并在换配置时先按旧范围排空收到的事件。"""
import queue
import re
import sqlite3
import sys
import threading
import time

from events.impl.dingtalk import DingTalkAccount, DingTalkSource, MESSAGE_RECEIVED, MESSAGE_REACTION, REACTION_STREAM
from .dingtalk import DingTalkReceiver, DingTalkStream
from .dingtalk_reactions import ReactionReceiver


class DingTalkStreams:
    def __init__(self, replies=None):
        self.receivers = {}
        self.replies = replies
        self.deferred = {}
        self.streams = {}
        self.routes = {}
        self.inbox = queue.Queue(maxsize=2000)
        self.lock = threading.RLock()
        self.source_states = {}
        self.paused = set()
        self.last_events = {}
        self.reconnect_seconds = 5

    def snapshot(self):
        with self.lock:
            return {key: dict(value) for key, value in self.source_states.items()}

    @staticmethod
    def stream_key(profile, event_type, cid):
        # 钉钉的指定群事件必须逐群订阅，普通消息仍复用账号级通道。
        return (profile, event_type, cid) if event_type == REACTION_STREAM else (profile, event_type)

    def refresh_states(self):
        states = {sid: {'state': 'paused', 'error': ''} for sid in self.paused}
        for (sid, cid, kind), receiver in self.receivers.items():
            stream = self.streams[self.stream_key(receiver.account.profile, kind, cid)]
            entry = states.setdefault(sid, {'state': 'connected', 'error': '',
                                           'lastEventAt': self.last_events.get(sid), 'channels': {}})
            channel = entry['channels'].setdefault(kind, 'connected')
            if channel != 'error' and stream.state != 'connected':
                entry['channels'][kind] = stream.state
            if stream.state != 'connected':
                if entry['state'] != 'error':
                    entry['state'] = stream.state
                if stream.error and stream.error not in entry['error']:
                    entry['error'] = (entry['error'] + '\n' + stream.error).strip()
        with self.lock:
            self.source_states = states

    def apply(self, document, bus):
        accounts = {entry['id']: DingTalkAccount(**entry) for entry in document['dingtalk']['accounts']}
        receivers, scopes, routes = {}, {}, {}
        messages = {s['match']['sourceId'] for s in document['subscriptions']
                    if s['enabled'] and s['match'].get('type') == MESSAGE_RECEIVED}
        reactions = {s['match']['sourceId'] for s in document['subscriptions']
                     if s['enabled'] and s['match'].get('type') == MESSAGE_REACTION}
        for entry in document['sources']:
            if entry['kind'] != 'dingtalk':
                continue
            source = DingTalkSource(id=entry['id'], name=entry['name'], config=entry['config'])
            account = accounts[source.config['accountId']]
            for conversation in source.config['conversations']:
                types = [DingTalkReceiver] if source.id in messages else []
                if source.id in reactions and conversation['type']=='group' and not conversation.get('onlyAtMe'):
                    types.append(ReactionReceiver)
                for receiver_type in types:
                    receiver = receiver_type(source, bus, account, document['dingtalk']['global'], conversation)
                    cid, kind = conversation['id'], receiver.stream_type
                    key = (source.id, cid, kind)
                    previous = self.receivers.get(key)
                    if previous and previous.account.profile == account.profile:
                        receiver._seen = previous._seen
                    receivers[key] = receiver
                    scopes.setdefault(self.stream_key(account.profile, kind, cid), set()).add(cid)
                    routes.setdefault((account.profile, kind, cid), []).append(receiver)
        # 先正常退订变更的通道；仅修改名称、发送人、订阅条件时不重建连接。
        retiring = [stream for key, stream in self.streams.items()
                    if key not in scopes or stream.conversation_ids != tuple(sorted(scopes[key]))]
        for stream in retiring:
            stream.stop()
        # 先排空停止前已收到的事件，保持按旧配置处理的边界。
        for stream in retiring:
            deadline = time.monotonic() + 35
            while stream.thread and stream.thread.is_alive():
                try:
                    self.handle(*self.inbox.get(timeout=0.1))
                except queue.Empty:
                    if stream.process and stream.process.poll() is not None:
                        break
                # join 在关闭 stdin 后超时会明确报错，不强杀共享连接。
                if time.monotonic() > deadline:
                    raise RuntimeError('实时通道退订超时，请检查钉钉服务')
            stream.join()
        for _ in range(self.inbox.qsize()):
            self.handle(*self.inbox.get_nowait())
        self.flush_reactions(final=True)
        self.paused = {s['id'] for s in document['sources'] if s['kind'] == 'dingtalk'} - messages - reactions
        self.receivers, self.routes = receivers, routes
        self.streams = {key: self.streams[key] for key in scopes
                        if key in self.streams and self.streams[key] not in retiring}
        for key, ids in scopes.items():
            if key not in self.streams:
                stream = DingTalkStream(key[0], key[1], ids, self.inbox)
                self.streams[key] = stream
                stream.start()
        self.reconnect_seconds = document['dingtalk']['global']['reconnectSeconds']
        self.last_events = {sid: value for sid, value in self.last_events.items()
                            if any(key[0] == sid for key in receivers)}
        self.refresh_states()

    def handle(self, stream, kind, value):
        if self.streams.get(self.stream_key(stream.profile, stream.event_type, stream.conversation_ids[0])) is not stream:
            return
        if kind == 'ready':
            stream.ready = True
            # CLI 就绪和网络连通的通知可能交换顺序，须同时具备两者。
            if stream.transport_connected:
                stream.state = 'connected'
        elif kind == 'transport':
            # DWS 在连接正常且一段时间没有事件时报告 idle，并未断线。
            stream.transport_connected = value.get('state') in ('connected', 'idle')
            stream.state = 'connected' if stream.transport_connected and stream.ready else 'reconnecting'
            if stream.transport_connected:
                stream.error = ''
                stream.failures = 0
        elif kind == 'message':
            payload, received_at = value
            if not stream.ready:
                stream.error = '通道未就绪就收到事件'
                stream.state = 'error'
            else:
                for receiver in self.routes.get((stream.profile, stream.event_type, payload.get('conversation_id')), []):
                    try:
                        if stream.event_type == REACTION_STREAM:
                            event = receiver.reaction(payload, received_at)
                            if event:
                                self.publish_reaction(receiver, event)
                        elif receiver.receive(payload, received_at):
                            self.last_events[receiver.source.id] = received_at
                    except (ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
                        print(f'来源 {receiver.source.id} 事件转换失败：{exc}', file=sys.stderr, flush=True)
                stream.state = 'connected'
        elif kind == 'error':
            stream.error = value
            print(value, file=sys.stderr, flush=True)
        elif kind == 'exit':
            stream.failures += 1
            stream.error = value
            # 明确拒绝不重试；未知创建错误最多再试一次。连接中的断线由 CLI 自行重连。
            terminal = re.search(r'"retryable"\s*:\s*false', value) or any(token in value for token in ('terminal_hold', 'cooldown', 'in_flight'))
            allowed = 2 if re.search(r'"retryable"\s*:\s*true', value) else 1
            if not terminal and stream.failures <= allowed:
                stream.state = 'reconnecting'
                retry_after = re.search(r'"retry_after_seconds"\s*:\s*(\d+)', value)
                delay = max(self.reconnect_seconds * stream.failures, int(retry_after[1]) if retry_after else 0)
                stream.retry_at = time.monotonic() + delay
            else:
                stream.state = 'error'
                stream.retry_at = 0
            print(f'钉钉实时接收退出：{value}', file=sys.stderr, flush=True)
        self.refresh_states()

    def publish_reaction(self, receiver, event, *, deadline=None, final=False):
        # 对方可能在 CLI 等待发送回执时已贴表情。短暂等待本机写入，不阻塞其他通道。
        if event.id in receiver._seen:
            return
        if self.replies and not self.replies.lookup(receiver, event) and not final:
            now = time.monotonic()
            if deadline is None:
                deadline = now + 30
            if now < deadline and len(self.deferred) < 500 and self.replies.sending():
                self.deferred.setdefault(event.id, (now + .5, deadline, receiver, event))
                return
        self.deferred.pop(event.id, None)
        if receiver.publish(event):
            self.last_events[receiver.source.id] = event.receivedAt

    def flush_reactions(self, final=False):
        now = time.monotonic()
        for key, (when, deadline, receiver, event) in list(self.deferred.items()):
            if when > now and not final:
                continue
            self.deferred.pop(key)
            try:
                self.publish_reaction(receiver, event, deadline=deadline, final=final)
            except (ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, OSError) as exc:
                print(f'来源 {receiver.source.id} 表情关联失败：{exc}', file=sys.stderr, flush=True)

    def step(self, timeout):
        if self.deferred:
            self.flush_reactions()
        for stream in self.streams.values():
            if stream.retry_at and time.monotonic() >= stream.retry_at:
                stream.retry_at = 0
                stream.start()
        try:
            self.handle(*self.inbox.get(timeout=timeout))
        except queue.Empty:
            pass

    def close(self):
        for stream in self.streams.values():
            stream.stop()
        deadline = time.monotonic() + 35
        while any(stream.thread and stream.thread.is_alive() for stream in self.streams.values()) and time.monotonic() < deadline:
            try:
                self.handle(*self.inbox.get(timeout=0.1))
            except queue.Empty:
                pass
        for stream in self.streams.values():
            stream.join()
        while not self.inbox.empty():
            self.handle(*self.inbox.get_nowait())
        self.flush_reactions(final=True)
