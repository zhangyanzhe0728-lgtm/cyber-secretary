"""进程内的同步事件分发，不包含事件采集、持久化或重试。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, fields
import math
import regex as re
from typing import Any

from .models import Event


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def compile_content_filter(condition):
    mode = condition.get('op')
    if mode in ('contains_any', 'contains_all'):
        keywords = condition.get('keywords')
        if (set(condition) != {'op', 'keywords'} or not isinstance(keywords, list)
                or not 1 <= len(keywords) <= 50 or any(
                    not isinstance(word, str) or not word.strip() or len(word) > 200
                    for word in keywords)):
            raise ValueError('请填写 1–50 个非空关键字，每个不超过 200 字符')
        words = tuple(word.strip().casefold() for word in keywords)
        combine = any if mode == 'contains_any' else all
        return lambda texts: combine(any(word in text for text in texts) for word in words)
    if mode == 'regex':
        pattern = condition.get('pattern')
        if set(condition) != {'op', 'pattern'} or not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 256:
            raise ValueError('请填写非空正则表达式，最多 256 字符')
        try:
            regex = re.compile(pattern)
        except (re.error, OverflowError) as exc:
            raise ValueError(f'正则表达式无效：{exc}') from exc
        def search(texts):
            try:
                return any(regex.search(text, timeout=.025) for text in texts)
            except TimeoutError:
                return False
        return search
    raise ValueError('未知的消息内容匹配方式')


@dataclass
class Subscription:
    """关注什么事件，以及匹配后调用哪个同步处理函数。

    match 使用点分隔的字段路径，例如 data.conversation.id。
    所有条件同时满足才匹配；空条件表示接收所有事件。
    """

    id: str
    match: dict[str, Any]
    handler: Callable[[Event], None]

    def __post_init__(self):
        self.groups = []
        self.filters = {}
        groups = self.match.get('$groups', [])
        if not isinstance(groups, list) or len(groups) > 16:
            raise ValueError('最多 16 个条件组')
        for group in groups:
            if (not isinstance(group, dict) or set(group) != {'mode', 'rows'}
                    or group['mode'] not in ('any', 'all') or not isinstance(group['rows'], list)
                    or not 1 <= len(group['rows']) <= 32):
                raise ValueError('每组需要 1–32 个条件')
            rows = []
            for row in group['rows']:
                if (not isinstance(row, dict) or set(row) != {'path', 'value'}
                        or not isinstance(row['path'], str) or not row['path'].startswith('data.')):
                    raise ValueError('请选择有效的事件字段')
                rows.append((row['path'], row['value']))
            self.groups.append((group['mode'], rows))
        flat = [(k, v) for k, v in self.match.items() if k != '$groups']
        self.groups.insert(0, ('all', flat))
        for _, rows in self.groups:
            for path, value in rows:
                if path == 'data.content' and isinstance(value, dict) and 'op' in value:
                    self.filters[id(value)] = compile_content_filter(value)
                elif isinstance(value, dict) and value.get('op') == 'between':
                    if (set(value) != {'op', 'min', 'max'} or not _number(value['min'])
                            or not _number(value['max']) or value['min'] > value['max']):
                        raise ValueError('数值区间需要有效的上下限，最小值不能大于最大值')
                    self.filters[id(value)] = lambda actual, limits=value: (
                        _number(actual) and limits['min'] <= actual <= limits['max'])

    def check(self, values, path, expected):
        actual = values
        for part in path.split('.'):
            if not isinstance(actual, dict) or part not in actual:
                return False
            actual = actual[part]
        predicate = self.filters.get(id(expected))
        if predicate and path == 'data.content':
            if not isinstance(actual, list):
                return False
            texts = [item['text'] for item in actual if isinstance(item, dict)
                     and item.get('type') == 'text' and isinstance(item.get('text'), str)]
            return predicate(texts if expected['op'] == 'regex' else [s.casefold() for s in texts])
        if predicate:
            return predicate(actual)
        return actual == expected

    def explain(self, event):
        values = event if isinstance(event, dict) else vars(event) | {'type': event.type}
        result = []
        for mode, rows in self.groups:
            checks = [{'path': path, 'hit': self.check(values, path, val)} for path, val in rows]
            hit = (all if mode == 'all' else any)(r['hit'] for r in checks)
            result.append({'mode': mode, 'hit': hit, 'checks': checks})
        return result

    def matches(self, event: Event) -> bool:
        return all(g['hit'] for g in self.explain(event))


class EventBus:
    """维护订阅，并将外部发布的事件交给匹配的处理函数。

    在同一线程中使用。处理函数按注册顺序同步执行，应将事件视为只读。
    订阅仅保存在内存中，重启后需重新注册。
    """

    def __init__(self):
        self._subscriptions: dict[str, Subscription] = {}

    @classmethod
    def from_subscriptions(cls, subscriptions, handler):
        bus = cls()
        for subscription in subscriptions:
            if subscription['enabled']:
                bus.subscribe(subscription['id'], subscription['match'], handler)
        return bus

    def subscribe(
        self,
        id: str,
        match: dict[str, Any],
        handler: Callable[[Event], None],
    ) -> None:
        """注册订阅。ID 不可重复；修改订阅时先取消再注册。"""
        if not isinstance(id, str) or not id.strip():
            raise ValueError('订阅 ID 不能为空')
        if id in self._subscriptions:
            raise ValueError(f'订阅 ID 已存在：{id}')
        if not isinstance(match, dict) or any(
            not isinstance(path, str) or any(not part for part in path.split('.'))
            for path in match
        ):
            raise ValueError('匹配条件必须是以有效字段路径为键的字典')
        if not callable(handler):
            raise TypeError('订阅处理函数必须可调用')
        # 固定注册时的条件，避免调用方修改原字典后悄悄改变订阅。
        self._subscriptions[id] = Subscription(id, deepcopy(match), handler)

    def unsubscribe(self, id: str) -> bool:
        """取消订阅；存在并成功移除时返回 True。"""
        return self._subscriptions.pop(id, None) is not None

    def publish(self, event: Event) -> dict[str, Exception | None]:
        """发布事件，等待所有匹配的处理函数执行结束。

        返回每个匹配订阅的结果：None 表示成功，异常对象表示失败。
        一个处理函数失败不影响其他订阅；没有匹配时返回空字典。
        使用本次发布开始时的订阅快照，执行中增删订阅对下次发布生效。
        """
        matched = [s for s in self._subscriptions.values() if s.matches(event)]
        results: dict[str, Exception | None] = {}
        for subscription in matched:
            try:
                subscription.handler(event)
            except Exception as exc:
                results[subscription.id] = exc
            else:
                results[subscription.id] = None
        return results
