"""事件来源与可调用工具的注册信息。事件类型唯一，避免来源间覆盖定义。"""
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .models import Event
from .impl.builtins import BUILTIN_EVENTS, BUILTIN_KINDS


ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,100}')


@dataclass(frozen=True)
class Adapter:
    label: str
    settings: dict
    types: dict
    validate: object
    poll: object
    interval: int | Callable[[dict], int] = 30
    contextual: bool = False
    next_run: object = None
    resource: object = None
    type_filters: dict | None = None
    immutable: bool = False
    origin_field: str | None = None
    isolated: bool = False
    # 指定类型时，辅助状态订阅不能单独启动主业务的采集。
    subscription_required: bool | str = False
    restricted_types: tuple[str, ...] = ()
    validate_sample: Callable | None = None


sources = {}
tools = {}


def register_source(kind, adapter):
    if kind in sources or kind in BUILTIN_KINDS:
        raise ValueError('事件源类型重复')
    known = set(BUILTIN_EVENTS).union(*(a.types for a in sources.values()))
    if not adapter.types or known.intersection(adapter.types):
        raise ValueError('事件源需要提供唯一的事件类型')
    if (set(adapter.restricted_types) - adapter.types.keys() or
            isinstance(adapter.subscription_required, str) and adapter.subscription_required not in adapter.types):
        raise ValueError('限定的事件类型需要由该来源提供')
    sources[kind] = adapter


def event_properties(event_type):
    """事件重试和溯源只认注册时的声明，不读取外部提供的处理策略。"""
    if event_type in BUILTIN_EVENTS:
        return BUILTIN_EVENTS[event_type]
    for adapter in sources.values():
        if event_type in adapter.types:
            return {'immutable': adapter.immutable, 'origin': adapter.origin_field,
                    'restricted': event_type in adapter.restricted_types, 'validate_sample': adapter.validate_sample}
    return {}


def validate_hit_sample(document, event):
    """只对实际命中的样本校验来源范围，反例仍可使用其他来源。"""
    check = event_properties(event['type']).get('validate_sample')
    if check:
        source = next(s for s in document['sources'] if s['id'] == event['sourceId'])
        check(source, event)


def register_tool(definition, handler, *, contextual=False, scoped=False, public_name=None):
    name = definition['name']
    if name in tools or not callable(handler):
        raise ValueError('工具重复或缺少处理函数')
    public = public_name or 'ext_local_' + name
    if any(d['publicName'] == public for d, _ in tools.values()):
        raise ValueError('工具调用名称重复')
    tools[name] = (dict(definition, publicName=public, local=True, contextual=contextual,
                        subscriptionOnly=scoped), handler)


def make_event(source, kind, key, stamp, now, data):
    ident = sha256(json.dumps([source['id'], kind, key]).encode()).hexdigest()
    return Event(ident, source['id'], kind, stamp, now.isoformat(), data)
