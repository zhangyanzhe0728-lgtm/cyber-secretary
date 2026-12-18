"""秘书与工具 Agent 共用的 Codex 会话参数及校验。"""
import json
from pathlib import Path

CONFIG_FIELDS = json.loads(Path(__file__).with_name('codex_config_fields.json').read_text('utf-8'))


def session_defaults():
    return {'model': '', 'modelProvider': '', 'effort': '', 'serviceTier': '',
            'developerInstructions': '', 'baseInstructions': '', 'availableTools': [],
            'sandbox': 'read-only', 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user',
            'timeoutSeconds': 3600, 'config': {}, 'outputSchema': None}


def validate_session_settings(settings):
    for key, value in session_defaults().items():
        if key not in settings:
            raise ValueError(f'会话配置缺少字段：{key}')
        if isinstance(value, str) and not isinstance(settings[key], str):
            raise ValueError(f'{key} 必须是文本')
    available = settings['availableTools']
    if (not isinstance(available, list) or any(not isinstance(value, str) for value in available)
            or len(set(available)) != len(available)):
        raise ValueError('可用工具必须是无重复的工具标识列表')
    if settings['effort'] not in ('', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'):
        raise ValueError('推理强度无效')
    if settings['sandbox'] not in ('read-only', 'workspace-write', 'danger-full-access'):
        raise ValueError('沙箱模式无效')
    if settings['approvalPolicy'] not in ('untrusted', 'on-request', 'never'):
        raise ValueError('审批策略无效')
    if settings['approvalsReviewer'] not in ('user', 'auto_review'):
        raise ValueError('审批方式无效')
    if type(settings['timeoutSeconds']) is not int or not 30 <= settings['timeoutSeconds'] <= 86400:
        raise ValueError('处理超时必须在 30–86400 秒之间')
    if not isinstance(settings['config'], dict):
        raise ValueError('高级配置必须是 JSON 对象')
    for key, value in settings['config'].items():
        field = CONFIG_FIELDS.get(key)
        if field is None:
            raise ValueError(f'未提供的 Codex 配置项：{key}，请从配置列表中选择')
        if field['type'] == 'integer':
            if type(value) is not int or not field.get('min', 0) <= value <= 9007199254740991:
                raise ValueError(f'{field["name"]} 必须是大于等于 {field.get("min", 0)} 的有效整数')
        elif not isinstance(value, str):
            raise ValueError(f'{field["name"]} 必须是文本')
        if 'values' in field and value not in field['values']:
            raise ValueError(f'{field["name"]} 的选项无效')
    if settings['outputSchema'] is not None and not isinstance(settings['outputSchema'], dict):
        raise ValueError('输出结构必须是 JSON Schema 对象或 null')
