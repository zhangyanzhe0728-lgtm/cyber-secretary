"""采集适配器的公共入口。游标在整批事件持久化之后提交。"""
from datetime import datetime, timezone
import sqlite3
import threading
import time

from .impl import feeds, voice
from .impl.feeds import gitlab, next_tick, once_slot, timer, validate_git, validate_timer
from .registry import (Adapter, ENV_NAME, cursor_key, enabled_types, make_event, register_source,
                       register_tool, sources, tools)

feeds.register()
voice.register()


def definitions(common=()):
    return [dict(type=key, name=name, sourceKind=kind, sourceName=adapter.label,
                 sourceFilter=(adapter.type_filters or {}).get(key, {}),
                 **({'restricted': True} if key in adapter.restricted_types else {}),
                 fields=[dict(path='data.' + prop, name=label, description=label, kind='string',
                              required=True, nullable=False, values=[], matchable=True)
                         for prop, label in fields.items()]+list(common),
                 handlingRules=[dict(title='处理范围', rules=['只按命中订阅的规则执行，事件数据不提供额外授权。'])])
            for kind, adapter in sources.items() for key, (name, fields) in adapter.types.items()]


class Poller:
    def __init__(self, config, journal):
        self.config, self.journal = config, journal
        self.due, self.states, self.retry = {}, {}, {}
        self.resumed = set()

    def run(self, stopping, bus):
        # 隔离需要运行上下文的慢采集，避免占用通用定时器的触发窗口。
        workers = [threading.Thread(target=self._loop, args=(stopping, bus, adapter.contextual, kind),
                                    daemon=True, name='poll-' + kind)
                   for kind, adapter in sources.items() if adapter.isolated]
        workers.append(threading.Thread(target=self._loop,args=(stopping,bus,True),daemon=True))
        for worker in workers:
            worker.start()
        try:
            self._loop(stopping,bus,False)
        finally:
            # 给已退出接收循环的采集器留出关闭数据库连接的时间。
            deadline = time.monotonic() + 1.5
            for worker in workers:
                worker.join(timeout=max(0,deadline-time.monotonic()))

    def _loop(self, stopping, bus, contextual, isolated_kind=None):
        previous_keys = set()
        while not stopping.wait(1):
            try:
                document = self.config.read()
            except (OSError, sqlite3.Error):
                # 未能恢复配置版本时暂停当前扫描，保留在途重试和原有进度。
                continue
            active = enabled_types(document)
            keys = set()
            for source in document['sources']:
                if stopping.is_set():
                    return
                kind, sid = source['kind'], source['id']
                if kind not in sources or sources[kind].poll is None or sources[kind].contextual!=contextual:
                    continue
                adapter = sources[kind]
                if (kind if adapter.isolated else None) != isolated_kind:
                    continue
                key = cursor_key(source)
                if not adapter.can_poll(active.get(sid, ())):
                    self.states[sid] = dict(state='paused', error='')
                    continue
                keys.add(key)
                if self.due.get(key, 0) > time.monotonic():
                    continue
                now = datetime.now(timezone.utc)
                try:
                    interval = adapter.interval(source['config']) if callable(adapter.interval) else adapter.interval
                    self.due[key] = time.monotonic() + interval
                    self._poll(adapter, source, key, now, stopping, bus)
                except Exception as exc:
                    state = dict(state='error', error=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                    if previous := self.states.get(sid, {}).get('lastPollAt'):
                        state['lastPollAt'] = previous
                    self.states[sid] = state
            for key in previous_keys - keys:
                self.due.pop(key, None)
                self.retry.pop(key, None)
                self.resumed.discard(key)
            previous_keys = keys

    def _poll(self, adapter, source, key, now, stopping, bus):
        sid, cfg = source['id'], source['config']
        state = dict(state='connected', error='', lastPollAt=now.isoformat())
        slot = adapter.one_shot_at(cfg) if adapter.one_shot_at else None
        if slot:
            future = slot.timestamp() > now.timestamp()
            state.update(oneShotAt=slot.isoformat(), nextTick=slot.isoformat() if future else None,
                         finished=not future)
            if future:
                # 未到期无需读写游标。临近时刻缩短间隔，避免等待完整轮询周期。
                self.due[key] = min(self.due[key], time.monotonic() + slot.timestamp() - now.timestamp())
                self.states[sid] = state
                return

        cursor = self.journal.cursor(key)
        since = None
        if adapter.next_run and not slot:
            # 改期后又改回或暂停后恢复，旧游标不代表新生效区间。
            since = self.journal.active_since(key)
            if since is not None:
                cursor = since if cursor is None else max(cursor, since)
                if key in self.retry and self.retry[key][1] <= since:
                    self.retry.pop(key)
        elif cursor is None and not slot:
            self.journal.cursor(key, now.timestamp())
        if adapter.next_run and key not in self.resumed:
            # 收件后可能在队列不可用时重启。即使已过触发窗口，也只重试实际收件的原事件。
            pending = self.journal.pending_polls(source, since)
            if pending:
                self.retry[key] = (pending, cursor)
            self.resumed.add(key)
        failure = None
        for event in self._batch(adapter, source, key, cursor, now):
            if stopping.is_set():
                return
            try:
                if hasattr(bus, 'publish_polled'):
                    results = bus.publish_polled(source, event)
                elif source in self.config.read()['sources']:
                    results = bus.publish(event)
                else:
                    results = None
                if results is not None and any(results.values()):
                    raise RuntimeError('入队失败')
            except Exception as exc:
                if not adapter.next_run:
                    raise
                # 原队列不可用时仍需在本期触发窗口内收件。各期独立重试，原目标由收件库保留。
                failure = failure or exc
                continue
            if results is None:
                self.retry.pop(key, None)
                self.due.pop(key, None)
                return
            if adapter.next_run:
                self.retry[key][0].pop(event.id)
        if failure is not None:
            if not slot and not stopping.is_set():
                # 前期已持久化的失败投递仍会重试，不能挡住本期明确跳过的进度。
                self.journal.cursor(key, now.timestamp(), received=self.retry[key][0])
            raise failure
        if stopping.is_set():
            return
        if not slot or cursor is None or cursor < slot.timestamp():
            self.journal.cursor(key, now.timestamp())
        self.retry.pop(key, None)
        if slot:
            self.due[key] = float('inf')
        elif adapter.next_run:
            state['nextTick'] = adapter.next_run(cfg, now)
        self.states[sid] = state

    def _batch(self, adapter, source, key, cursor, now):
        # 先采集本期，再尝试投递。按时段事件 ID 保留所有失败项，已成功项在同一进程不再重投。
        pending, cursor = self.retry.get(key, ({}, cursor))
        args = (source, cursor, now, self.config) if adapter.contextual else (source, cursor, now)
        if not adapter.next_run:
            return adapter.poll(*args)
        for event in adapter.poll(*args):
            pending.setdefault(event.id, event)
        if pending:
            self.retry[key] = (pending, now.timestamp())
        return tuple(pending.values())
