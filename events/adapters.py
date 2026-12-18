"""采集适配器的公共入口。游标在整批事件持久化之后提交。"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import threading
import time

from .impl import feeds
from .impl.feeds import gitlab, next_tick, timer, validate_git, validate_timer
from .registry import Adapter, ENV_NAME, make_event, register_source, register_tool, sources, tools

feeds.register()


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
        self.due, self.states = {}, {}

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
        while not stopping.wait(1):
            document = self.config.read()
            for source in document['sources']:
                if stopping.is_set():
                    return
                kind, sid = source['kind'], source['id']
                if kind not in sources or sources[kind].poll is None or sources[kind].contextual!=contextual:
                    continue
                adapter = sources[kind]
                if (kind if adapter.isolated else None) != isolated_kind:
                    continue
                key = sha256(json.dumps([sid, kind, source['config']], sort_keys=True).encode()).hexdigest()
                required = adapter.subscription_required
                if required and not any(
                        s['enabled'] and s['match']['sourceId'] == sid
                        and (required is True or s['match']['type'] == required) for s in document['subscriptions']):
                    self.states[sid] = dict(state='paused', error='')
                    self.due.pop(key, None)
                    continue
                if self.due.get(key, 0) > time.monotonic():
                    continue
                now = datetime.now(timezone.utc)
                try:
                    interval = adapter.interval(source['config']) if callable(adapter.interval) else adapter.interval
                    self.due[key] = time.monotonic() + interval
                    cursor = self.journal.cursor(key)
                    if cursor is None:
                        self.journal.cursor(key, now.timestamp())
                    args = (source,cursor,now,self.config) if adapter.contextual else (source,cursor,now)
                    for event in adapter.poll(*args):
                        if stopping.is_set():
                            return
                        if source not in self.config.read()['sources']:
                            break
                        results = bus.publish(event)
                        if any(results.values()):
                            raise RuntimeError('入队失败')
                    if stopping.is_set():
                        return
                    self.journal.cursor(key, now.timestamp())
                    self.states[sid] = dict(state='connected', error='', lastPollAt=now.isoformat())
                    if adapter.next_run:
                        self.states[sid]['nextTick'] = adapter.next_run(source['config'], now)
                except Exception as exc:
                    state = dict(state='error', error=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                    if previous := self.states.get(sid, {}).get('lastPollAt'):
                        state['lastPollAt'] = previous
                    self.states[sid] = state
