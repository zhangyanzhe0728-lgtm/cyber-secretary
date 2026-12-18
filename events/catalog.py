"""从来源对应的事件模型生成可查询的字段、含义与规则。"""

from types import UnionType
from typing import Literal, NotRequired, Union, get_args, get_origin, get_type_hints, is_typeddict

from .adapters import definitions
from .registry import event_properties
from .models import Event
from .impl.builtins import BUILTIN_EVENTS, EVENT_TYPES, event_type as _event_type

COMMON_FIELDS = {
    'id': ('事件 ID', '事件唯一标识，同一事件重复采集时保持一致。'),
    'sourceId': ('事件源 ID', '引用事件源配置的 ID，不是发送人 ID。'),
    'type': ('事件类型', '事件类型，决定 data 的结构。'),
    'occurredAt': ('发生时间', '事件在来源中发生的时间，包含时区的 ISO 8601 字符串。'),
    'receivedAt': ('接收时间', '本系统首次接收时间，包含时区的 ISO 8601 字符串。'),
    'data': ('事件数据', '该事件类型的业务数据。'),
}


def _fields(model, labels=COMMON_FIELDS, prefix='', required=True, matchable=True):
    result = []
    for key, annotation in get_type_hints(model, include_extras=True).items():
        path = prefix + key
        optional = get_origin(annotation) is NotRequired
        if optional:
            annotation = get_args(annotation)[0]
        nullable = type(None) in get_args(annotation)
        if get_origin(annotation) in (Union, UnionType) and nullable:
            annotation = next(item for item in get_args(annotation) if item is not type(None))
        origin = get_origin(annotation)
        values = list(get_args(annotation)) if origin is Literal else []
        kind = ('object' if is_typeddict(annotation) or origin is dict else
                'array' if origin is list else
                'string' if annotation is str or (values and isinstance(values[0], str)) else
                'boolean' if annotation is bool else 'number')
        label, description = labels.get(path, (key, ''))
        result.append({'path': path, 'name': label, 'kind': kind, 'description': description,
                       'required': required and not optional, 'nullable': nullable, 'values': values,
                       **({'openObject': True} if origin is dict else {}),
                       'matchable': matchable and path not in ('sourceId', 'type', 'data')})
        if is_typeddict(annotation):
            result.extend(_fields(annotation, labels, path + '.', required and not optional, matchable))
        elif origin is list and is_typeddict(get_args(annotation)[0]):
            # 总线只能遍历字典，数组元素仅展示结构，不作为匹配路径。
            result.extend(_fields(get_args(annotation)[0], labels, path + '[].', required and not optional, False))
    return result


def _definition(entry, overrides):
    event_type = _event_type(entry)
    handling = overrides.get(event_type, [{'title': title, 'rules': list(rules)}
                                           for title, rules in entry['handling']])
    return {'type': event_type,
            'name': entry['name'], 'sourceKind': entry['sourceKind'],
            'sourceName': entry['sourceName'], 'fields': _fields(entry['model'], COMMON_FIELDS | entry['fields']),
            'handlingRules': handling, **{k:entry[k] for k in ('restricted','conversationScope') if k in entry}}


def restricted(event_type):
    return event_properties(event_type).get('restricted', False)


def extension_types():
    common = _fields(Event)
    next(f for f in common if f['path'] == 'data')['kind'] = 'object'
    return definitions(common)


def event_types():
    return [_definition(entry, {}) for entry in EVENT_TYPES] + extension_types()


def event_definition(event_type, overrides=None):
    if event_type in BUILTIN_EVENTS:
        return _definition(BUILTIN_EVENTS[event_type], overrides or {})
    for item in extension_types():
        if item['type'] == event_type:
            item['handlingRules'] = (overrides or {}).get(event_type, item['handlingRules'])
            return item
    raise ValueError(f'未定义的事件类型：{event_type}')


def validate_conditions(match, definition):
    """所有配置入口都要按已注册的事件字段、类型和可用操作符校验。"""
    fields = {f['path']:f for f in definition['fields'] if f['matchable']}
    conditions = [(k,v) for k,v in match.items() if k not in ('sourceId','type','$groups')]
    conditions.extend((r['path'],r['value']) for g in match.get('$groups', []) for r in g['rows'])
    for key, value in conditions:
        if key not in fields:
            # 接入可显式声明开放字典（如 raw）。旧规则对字典子键的精确匹配仍然有效。
            if (not (isinstance(value, dict) and 'op' in value) and all(key.split('.'))
                    and any(f.get('openObject') and key.startswith(path + '.') for path, f in fields.items())):
                continue
            raise ValueError(f'事件没有可匹配字段 {key}，请查看事件字段')
        field = fields[key]
        if value is None and field['nullable']:
            continue
        if isinstance(value, dict) and 'op' in value:
            if value['op']=='between' and field['kind']=='number':
                continue
            if key=='data.content' and field['kind']=='array' and value['op'] in ('contains_any','contains_all','regex'):
                continue
            raise ValueError('仅数值支持区间，仅 data.content 文本片段数组支持关键字和正则筛选')
        kinds={'string':(str,), 'boolean':(bool,), 'number':(int,float), 'object':(dict,), 'array':(list,)}
        if type(value) not in kinds[field['kind']] or (field['values'] and value not in field['values']):
            raise ValueError(f"{key} 条件必须符合事件字段类型 {field['kind']} 和枚举范围 {field['values']}")


def validate_event_handling(overrides):
    supported = {entry['type'] for entry in event_types()}
    if not isinstance(overrides, dict) or not overrides.keys() <= supported:
        raise ValueError('事件处理规则必须按已知事件类型配置')
    for sections in overrides.values():
        if not isinstance(sections, list) or len(sections) > 20:
            raise ValueError('每种事件最多配置 20 组处理规则')
        for section in sections:
            if not isinstance(section, dict) or set(section) != {'title', 'rules'}:
                raise ValueError('规则组需要标题和规则列表')
            title, rules = section['title'], section['rules']
            if not isinstance(title, str) or not title.strip() or len(title) > 100:
                raise ValueError('规则组标题需为 1–100 字符')
            if not isinstance(rules, list) or not 1 <= len(rules) <= 20 or any(
                not isinstance(rule, str) or not rule.strip() or len(rule) > 1500 or '\n' in rule or '\r' in rule
                for rule in rules
            ):
                raise ValueError('每组需包含 1–20 条规则，每条为不超过 1500 字符的单行文本')
        if sum(len(rule) for section in sections for rule in section['rules']) > 12000:
            raise ValueError('同一事件的规则正文总计不能超过 12000 字符')
