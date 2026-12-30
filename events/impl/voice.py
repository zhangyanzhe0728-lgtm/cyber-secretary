"""同一工作台的受限查询。用户语音、设备令牌和配对凭据都不进入事件。"""
import json
import re
import unicodedata

from ..registry import Adapter, register_source

KIND = 'voice'
REQUEST = 'voice.requested'
LOCAL = 'voice_status'
TOOL = 'ext_local_' + LOCAL


def phrases(config):
    return [v.strip() for v in config['phrases'].split('|')]


def validate(config):
    items = phrases(config)
    if (not 1 <= len(items) <= 5 or len(set(items)) != len(items)
            or not all(1 <= len(v) <= 80 for v in items)
            or any(unicodedata.category(c).startswith('C') for c in config['phrases'])):
        raise ValueError('请用 | 分隔 1 到 5 条不同的查询短语，每条最多 80 字')
    try:
        labels = json.loads(config['stateLabels'])
    except ValueError:
        raise ValueError('请将原状态与展示名称写成 JSON 对象，没有时填 {}') from None
    if (config['showNumber'] not in ('no', 'yes') or not isinstance(labels, dict)
            or len(labels) > 12 or any(not re.fullmatch(r'[a-zA-Z0-9_-]{1,32}', key)
               or not isinstance(value, str) or not re.fullmatch(r'[\w -]{1,24}', value)
               or not value.strip() for key, value in labels.items())):
        raise ValueError('请核对是否展示数字编号，以及原状态与展示名称的对应关系')


def validate_subscription(sub):
    if sub['match']['type'] == REQUEST:
        if (sub.get('delivery') != 'internal' or set(sub.get('tools', ())) != {TOOL}
                or set(sub) - {'id', 'enabled', 'name', 'match', 'delivery', 'tools', 'autoTools', 'rules'}):
            raise ValueError('语音查询仅可绑定本机的只读状态工具，不能授权其他操作')
    elif TOOL in sub.get('tools', ()):
        raise ValueError('只读语音状态工具只能绑定配对设备的查询事件')


def register():
    register_source(KIND, Adapter(
        '配对设备', dict(subscriptionId=['被查询的订阅 ID', ''], phrases=['允许的完整短语，用 | 分隔', ''],
                     showNumber=['展示原事件的数字编号 number', ['no','yes']],
                     stateLabels=['原事件状态 state 与展示名称的对应关系', '{}']),
        {REQUEST: ('确认查询进度', dict(requestId='本次请求标识', reference='本机核对的原事项标识'))},
        validate, None, immutable=True, restricted_types=(REQUEST,)))
