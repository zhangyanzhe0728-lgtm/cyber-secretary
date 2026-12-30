"""秘书可选择的工具及其本地实现。工具定义与执行函数一一对应。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from events.catalog import event_definition
from sessions.tool_config import AGENT_CONTROL_DEFINITIONS, REPORT_TOOL_DEFINITION, ORIGIN_TOOL, agent_definition, validate_agent_tools
from sessions.transparency import MCP_STARTUP_SECONDS, MCP_TOOL_SECONDS, BRIDGE_SECONDS

EVENT_INSTRUCTIONS = '''收到的消息是完整的事件 JSON。统一字段如下：
- id：事件唯一标识，同一事件重复采集时保持一致。
- sourceId：事件源配置 ID，不是发送人 ID。
- type：事件类型，决定 data 的结构。
- occurredAt：事件在外部系统发生的时间。
- receivedAt：本系统首次接收的时间。
- data：具体类型的业务数据。
时间使用包含时区的 ISO 8601 格式。
get_event_definition 返回字段结构和适用的处理规则；何时查询由秘书通用指令决定。
工具未启用或查询失败时，不猜测字段语义或业务规则。'''

EVENT_DEFINITION_DESCRIPTION = '根据事件 type 查询字段结构和最新处理规则。收到事件后先调用，再按规则决定是否行动。'

TOOL_DEFINITIONS = [{
    'type': 'function',
    'name': 'get_event_definition',
    'description': EVENT_DEFINITION_DESCRIPTION,
    'inputSchema': {
        'type': 'object',
        'properties': {'type': {'type': 'string', 'description': '事件 JSON 中的 type，例如 dingtalk.message.received'}},
        'required': ['type'],
        'additionalProperties': False,
    },
}, {
    'type': 'function', 'name': 'reply_dingtalk_message',
    'description': '在用户已授权的职责范围内，以已配置钉钉账号向原消息发送普通文本引用回复。'
        '从事件或记录保留原始 conversationId、messageId，不猜测回复位置。'
        'requestKey 标识一次回复，同次重试保持不变；结果未知时不得换 key 重发。'
        '账号按事件源中的会话匹配，多账号歧义时传 sourceId。只根据实际回执说明发送结果。',
    'inputSchema': {'type': 'object', 'properties': {
        'conversationId': {'type': 'string', 'description': '钉钉聊天会话 ID，事件 data.conversation.id'},
        'messageId': {'type': 'string', 'description': '要引用回复的原消息 ID，事件 data.messageId'},
        'content': {'type': 'string', 'description': '要发送的纯文本正文'},
        'requestKey': {'type': 'string', 'description': '本次回复的稳定去重标识；同次重试保持不变'},
        'sourceId': {'type': 'string', 'description': '可选：事件源 ID，多账号匹配同一会话时必填'},
    }, 'required': ['conversationId', 'messageId', 'content', 'requestKey'], 'additionalProperties': False},
}, {
    'type': 'function', 'name': 'download_dingtalk_image',
    'description': '按需查看当前钉钉消息或同会话引用中的一张图片，直接返回图片内容。'
                   '从 [图片消息](mediaId=…) 提取完整标识，多图逐张调用。引用图片用被引用消息 ID。'
                   '支持 PNG、JPEG、WebP、GIF，最大 8 MiB、3200 万像素。读取失败时不猜测图中内容。',
    'inputSchema': {'type': 'object', 'properties': {
        'conversationId': {'type': 'string', 'description': '当前事件 data.conversation.id'},
        'messageId': {'type': 'string', 'description': '正文用 data.messageId，引用用 data.replyToMessageId 或 data.quote.message_id'},
        'mediaId': {'type': 'string', 'description': '图片标识，保留开头的 @，不要传 URL 或本地路径'},
        'sourceId': {'type': 'string', 'description': '事件源 ID，省略时按原事件确定'},
    }, 'required': ['conversationId', 'messageId', 'mediaId'], 'additionalProperties': False},
}]


def validate_tools(definitions):
    if not isinstance(definitions, list):
        raise ValueError('工具必须是列表')
    names = set()
    for item in definitions:
        if not isinstance(item, dict) or set(item) - {'type', 'name', 'description', 'inputSchema', 'deferLoading'}:
            raise ValueError('工具配置字段无效')
        original = next((tool for tool in TOOL_DEFINITIONS if tool['name'] == item.get('name')), None)
        if original is None or item.get('type') != 'function' or item.get('inputSchema') != original['inputSchema']:
            raise ValueError('请选择已实现的工具，参数结构必须与实现一致')
        if item['name'] in names:
            raise ValueError('工具不能重复')
        names.add(item['name'])
        if not isinstance(item.get('description'), str) or not item['description'].strip():
            raise ValueError('工具说明不能为空')
        if 'deferLoading' in item and type(item['deferLoading']) is not bool:
            raise ValueError('延迟加载必须是布尔值')


def lookup_event_definition(arguments, overrides=None):
    if not isinstance(arguments, dict) or set(arguments) != {'type'} or not isinstance(arguments['type'], str):
        raise ValueError('参数必须为仅包含字符串 type 的对象')
    return event_definition(arguments['type'], overrides)


def execute_tool(name, arguments, definitions, env=None):
    if name not in {item['name'] for item in definitions}:
        raise ValueError('工具未启用：' + str(name))
    env = os.environ if env is None else env
    bridge = env.get('CYBER_SECRETARY_AGENT_URL')
    if name == 'get_event_definition' and not bridge:
        return lookup_event_definition(arguments)
    if bridge:
        request = Request(bridge, data=json.dumps({'name': name, 'arguments': arguments}).encode('utf-8'),
                          headers={'Content-Type': 'application/json', 'X-Event-Config': '1',
                                   'Authorization': 'Bearer ' + env.get('CYBER_SECRETARY_AGENT_TOKEN', '')})
        try:
            with urlopen(request, timeout=BRIDGE_SECONDS) as response:
                return json.load(response)
        except HTTPError as exc:
            raise ValueError(json.load(exc).get('error', 'Agent 工具请求失败')) from exc
        except (URLError, TimeoutError) as exc:
            raise ValueError('工具服务连接失败；请使用相同 requestKey 查询或重试，避免重复执行') from exc
    raise ValueError('未实现的工具：' + str(name))


def tool_output(name):
    """工作台内置工具的返回类型。文字协议不提供图片工具。"""
    return 'image' if name == 'download_dingtalk_image' else 'text'


def default_mcp_servers():
    return {'events': {'enabled': True, 'tools': [deepcopy(t) for t in TOOL_DEFINITIONS if t['name'] == 'get_event_definition']}}


def configured_mcp_servers(document, available):
    servers = deepcopy(document.get('secretary', {}).get('mcpServers', default_mcp_servers()))
    events = servers['events']
    events['tools'] = [tool for tool in events['tools'] if tool['name'] in available]
    return servers


def validate_mcp_servers(servers):
    if not isinstance(servers, dict) or set(servers) != {'events'}:
        raise ValueError('请选择已提供的 MCP 服务')
    events = servers['events']
    if not isinstance(events, dict) or set(events) != {'enabled', 'tools'} or type(events['enabled']) is not bool:
        raise ValueError('事件 MCP 配置需要 enabled 和 tools')
    validate_tools(events['tools'])


def mcp_config(servers, agent_tools=(), bridge=None, *, secretary=False):
    events = servers['events']
    definitions = deepcopy(events['tools']) if events['enabled'] else []
    origin = secretary and bridge and events.get('_origin') and any(t['name']=='reply_dingtalk_message' for t in definitions)
    if origin:
        definitions.append(ORIGIN_TOOL)
    if secretary:
        definitions.extend(events.get('_extensions', []))
    elif bridge:
        definitions.extend(events.get('_agentExtensions', []))
    definitions.extend(agent_definition(item) for item in agent_tools if item['enabled'])
    env = {'CYBER_SECRETARY_TOOLS': json.dumps(definitions, ensure_ascii=False)}
    if bridge:
        if not events.get('_subscriptionOnly'):
            definitions.extend(deepcopy(AGENT_CONTROL_DEFINITIONS))
        if bridge.get('canReport'):
            definitions.append(deepcopy(REPORT_TOOL_DEFINITION))
        env['CYBER_SECRETARY_TOOLS'] = json.dumps(definitions, ensure_ascii=False)
        env.update(CYBER_SECRETARY_AGENT_URL=bridge['url'], CYBER_SECRETARY_AGENT_TOKEN=bridge['token'],
                   CYBER_SECRETARY_AGENT_TOOLS=json.dumps(agent_tools, ensure_ascii=False))
    approvals = {'reply_to_origin': {'approval_mode': 'approve'}} if origin else {}
    if secretary and bridge:
        for t in definitions:
            if t.get('local') and t.get('subscriptionOnly') and t.get('allowSubscriptionApproval'):
                if t['name'] in events.get('_autoApproved', []):
                    approvals[t['name']] = {'approval_mode':'approve'}
                elif t.get('readOnlyHint'):
                    # 只读仍可能把项目内容交给模型。显式订阅审批优先于客户端只读默认值。
                    approvals[t['name']] = {'approval_mode':'prompt'}
    if (secretary and bridge and events.get('_groupNotice')
            and any(t['name'] == 'ext_local_group_notice' and t.get('local') and t.get('subscriptionOnly')
                    for t in definitions)):
        approvals['ext_local_group_notice'] = {'approval_mode': 'approve'}
    if (secretary and bridge and events.get('_selfNotice')
            and any(t['name'] == 'ext_local_self_notice' and t.get('local') and t.get('subscriptionOnly')
                    for t in definitions)):
        approvals['ext_local_self_notice'] = {'approval_mode': 'approve'}
    return {'secretary_events': {
        **({'tools': approvals} if approvals else {}),
        'enabled': bool(definitions),
        'command': sys.executable,
        'args': ['-B', str(Path(__file__).resolve())],
        'env': env,
        'required': True,
        'startup_timeout_sec': MCP_STARTUP_SECONDS,
        'tool_timeout_sec': MCP_TOOL_SECONDS,
    }}


def handle_mcp(message, definitions, env=None):
    method, params = message.get('method'), message.get('params', {})
    if method == 'initialize':
        version = params.get('protocolVersion')
        if version not in ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'):
            version = '2025-06-18'
        return {'protocolVersion': version, 'capabilities': {'tools': {}},
                'serverInfo': {'name': 'secretary-events', 'version': '1.0.0'}}
    if method == 'ping':
        return {}
    if method == 'tools/list':
        readonly = {'get_event_definition', 'get_agent_result', 'download_dingtalk_image'}
        readonly.update(t['name'] for t in definitions
                        if t.get('local') and t.get('readOnlyHint') is True)
        return {'tools': [{key: value for key, value in tool.items() if key in ('name', 'description', 'inputSchema')}
                         | {'annotations': {'readOnlyHint': tool['name'] in readonly,
                                            'destructiveHint': not tool.get('ownerOnly') and tool['name'] not in readonly,
                                            'openWorldHint': not tool.get('ownerOnly') and tool['name'] not in ('get_event_definition', 'get_agent_result')}}
                         for tool in definitions]}
    if method == 'tools/call':
        try:
            result = execute_tool(params.get('name'), params.get('arguments', {}), definitions, env)
            if tool_output(params['name']) == 'image':
                return {'content': [result], 'isError': False}
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}], 'isError': False}
        except (ValueError, TypeError, KeyError) as exc:
            return {'content': [{'type': 'text', 'text': str(exc)}], 'isError': True}
    raise ValueError('未知 MCP 方法')


def serve():
    env = os.environ
    ready = None
    if sys.argv[1:2] == ['--turn']:
        # 工具较多时读取单轮交接文件，避免 Windows 环境变量长度限制。
        path = Path(sys.argv[2])
        env = json.loads(path.read_text('utf-8'))
        path.unlink()
        ready = path.with_suffix('.ready')
    definitions = json.loads(env.get('CYBER_SECRETARY_TOOLS', '[]'))
    agents = json.loads(env.get('CYBER_SECRETARY_AGENT_TOOLS', '[]'))
    validate_agent_tools(agents, check_references=False)
    agent_defs = {item['name']: agent_definition(item) for item in agents if item['enabled']}
    agent_defs.update({item['name']: item for item in AGENT_CONTROL_DEFINITIONS})
    agent_defs['report_to_caller'] = REPORT_TOOL_DEFINITION
    agent_defs['reply_to_origin'] = ORIGIN_TOOL
    validate_tools([item for item in definitions if item['name'] not in agent_defs and not item['name'].startswith('ext_') and not item.get('local')])
    for item in definitions:
        if item['name'] in agent_defs and item != agent_defs[item['name']]:
            raise ValueError('Agent 工具定义与配置不一致')
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    for line in sys.stdin:
        message = {}
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError('请求必须是对象')
            if 'id' not in message:
                continue
            response = {'jsonrpc': '2.0', 'id': message['id'], 'result': handle_mcp(message, definitions, env)}
        except (ValueError, TypeError, KeyError) as exc:
            response = {'jsonrpc': '2.0', 'id': message.get('id') if isinstance(message, dict) else None,
                        'error': {'code': -32602, 'message': str(exc)}}
        print(json.dumps(response, ensure_ascii=False), flush=True)
        if (ready is not None and 'result' in response and message.get('method') == 'tools/list'
                and isinstance(response['result'].get('tools'), list)):
            # 仅本轮的私有临时目录。收到工具枚举并写完响应后才允许助手提交首条消息。
            ready.touch(exist_ok=False)
            ready = None


if __name__ == '__main__':
    serve()
