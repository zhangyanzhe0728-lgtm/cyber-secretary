"""页面和执行层共用的运行规则及脱敏展示。"""
from copy import deepcopy
import hashlib
import json

MCP_STARTUP_SECONDS = 15
MCP_TOOL_SECONDS = 45
BRIDGE_SECONDS = 40
EXTERNAL_MCP_SECONDS = 35
DINGTALK_SECONDS = 35
DINGTALK_RATE_LIMIT_SECONDS = 60

RUNTIME_RULES = {
    '钉钉限流': f'钉钉明确拒绝发送（430104）时不自动重发。核对原会话后，至少等待 {DINGTALK_RATE_LIMIT_SECONDS} 秒才能用原目标、原文和同一 requestKey 重试。',
    '配置生效': '秘书配置在空闲时应用到原会话，不中断当前轮次。已有工具 Agent 保留创建时的模型、指令、权限和工具授权；工具说明与总开关使用当前全局配置。修改 Agent 模板只影响新任务。',
    '工具范围': '内置工具及 Agent 模板需全局启用并授权给会话。启用的扩展会提供给秘书，限定订阅的工具还需本轮授权。结果查询、继续对话和确认事项完成由调用方身份约束；有发起方身份的工具 Agent 才提供回报工具。可用工具列表指本应用提供的工具，不代表 Codex 自带工具。',
    '事项与会话': '子任务单轮完成或空闲不会释放原生写锁。未确认的事项重启后恢复原会话。本人或有权的直接发起方明确确认整项完成后，才停止维护并释放连接。服务停止或异常断线期间不持锁。',
    '处理超时': '从轮次开始后计时，包含等待审批和业务确认的时间；超时请求中断，结果需核对。',
    '固定超时（秒）': {'MCP启动': MCP_STARTUP_SECONDS, 'MCP工具调用': MCP_TOOL_SECONDS, '工具服务请求': BRIDGE_SECONDS, '外部MCP': EXTERNAL_MCP_SECONDS, '钉钉发送': DINGTALK_SECONDS, '钉钉图片下载': DINGTALK_SECONDS},
    '异常恢复': '同一会话串行处理。结果未知会暂停后续队列，不自动重发；核对原会话后处理。钉钉发送结果未知时，同一 requestKey 只返回已有回执，不重新发送。',
    '身份与回报': '会话 ID 和任务 ID 在创建后固定，并入 developerInstructions。恢复时沿用，重建时重新绑定。工具参数由 Agent 显式填写并由服务校验。调用 report_to_caller 发布“回复调用方”事件，命中已启用的订阅后仅投递给直接发起方。发起会话已归档或重建时拒绝投递，无自动补投。',
    '默认值': '请求中的 null 表示交给 Codex 决定；本应用未读取默认基础指令原文，也未展开 Codex 自带工具、技能和项目指令。',
}

LOCAL_RULES = {
    '配置生效': '每轮加载指令、超时和工作台工具。CLI 使用本机账号和模型，直连助手使用已验证的 API 连接。受托任务保留创建时的模板。',
    '工具范围': '仅提供本轮授权的工作台工具，没有内置终端和文件工具。需要审批的请求只允许按次确认，不能跨参数或跨轮沿用。',
    '上下文': '本机保留逻辑会话。本人消息只带同一助手最近已完成的本人对话，自动任务不附带本人聊天记录。受托任务只带自身历史。',
    '事项与会话': '工作台持有未确认事项的本机写锁，单轮结束保持占用，确认整项完成后释放。重启时恢复未确认事项。',
    '处理超时': '包含连接、模型响应和等待审批的时间。超时后已提交的任务需要本人核对结果。',
    '身份与回报': RUNTIME_RULES['身份与回报'],
    '异常恢复': RUNTIME_RULES['异常恢复'],
    '钉钉限流': RUNTIME_RULES['钉钉限流'],
    '固定超时（秒）': {k:v for k,v in RUNTIME_RULES['固定超时（秒）'].items() if not k.startswith('MCP')},
}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def public_request(params):
    """环境值一律遮蔽；工具定义单独展示，绝不输出桥接凭证。"""
    result = deepcopy(params)
    for server in result.get('config', {}).get('mcp_servers', {}).values():
        if 'env' in server:
            server['env'] = {key: '[已配置，值已隐藏]' for key in server['env']}
    return result
