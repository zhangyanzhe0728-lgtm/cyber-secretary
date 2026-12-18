"""本地注册工具和只读 MCP 工具。凭证不进入配置及模型上下文。"""
import asyncio
import os
import re
from urllib.parse import urlsplit

from events.adapters import tools, ENV_NAME
from events.impl.chat import CHAT_SUBSCRIPTION
from sessions.transparency import EXTERNAL_MCP_SECONDS
from . import builtins

builtins.register()


def is_extension(name):
    return name.startswith('ext_') or any(name == d['publicName'] for d,_ in tools.values())


def validate_provider(p):
    if (not isinstance(p, dict) or set(p) != {'name','urlEnv','tokenEnv','enabled','tools'}
            or not isinstance(p['name'], str) or not re.fullmatch('[A-Za-z][A-Za-z0-9]{0,11}', p['name'])
            or not ENV_NAME.fullmatch(p['urlEnv']) or (p['tokenEnv'] and not ENV_NAME.fullmatch(p['tokenEnv']))
            or p['name']=='local' or type(p['enabled']) != bool or not isinstance(p['tools'], list)
            or any(not isinstance(t,dict) or set(t) != {'name','description','inputSchema'}
                   or not re.fullmatch(r'[\w-]{1,44}', t['name'], re.ASCII)
                   or not isinstance(t['description'],str) or not isinstance(t['inputSchema'],dict)
                   for t in p['tools'])):
        raise ValueError('请检查 MCP 服务名称、环境变量和授权列表')


def validate_extensions(ext):
    if not isinstance(ext, dict) or set(ext) - {'mcp','local'}:
        raise ValueError('扩展配置无效')
    names = set()
    for p in ext.get('mcp', []):
        validate_provider(p)
        if p['name'] in names:
            raise ValueError('服务标识重复')
        names.add(p['name'])
    optional = {name for name, (desc, _) in tools.items() if not desc.get('ownerOnly')}
    if not isinstance(ext.get('local',[]),list) or set(ext.get('local',[])) - optional:
        raise ValueError('未注册的工具')


async def remote(provider, tool, args):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    url = os.getenv(provider['urlEnv'],'')
    parts = urlsplit(url)
    if (not parts.hostname or parts.username or parts.query or parts.fragment or
            (parts.scheme != 'https' and not (parts.scheme == 'http' and parts.hostname in ('127.0.0.1','localhost','::1')))):
        raise ValueError('服务环境变量须指向 HTTPS 或本机 HTTP MCP 地址')
    headers = {}
    if provider['tokenEnv']:
        token = os.environ.get(provider['tokenEnv'])
        if not token:
            raise ValueError('令牌环境变量未设置')
        headers['Authorization'] = 'Bearer ' + token
    # 初始化、就绪通知、只读工具发现与调用共用总时限，预留本机工具桥的返回时间。
    async with asyncio.timeout(EXTERNAL_MCP_SECONDS), httpx.AsyncClient(headers=headers, follow_redirects=False, timeout=12,
            trust_env=parts.hostname not in ('127.0.0.1','localhost','::1')) as client:
        async with streamable_http_client(url, http_client=client) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                available = []
                cursor = None
                for _ in range(10):
                    page = await session.list_tools(cursor=cursor)
                    for t in page.tools:
                        a = t.annotations
                        if a and a.readOnlyHint is True and re.fullmatch(r'[\w-]{1,44}', t.name, re.ASCII):
                            available.append(dict(name=t.name, description=(t.description or t.name)[:1000],
                                                  inputSchema=t.inputSchema))
                    cursor = page.nextCursor
                    if not cursor:
                        break
                if tool is None:
                    return available
                if tool not in available:
                    raise PermissionError('工具已变化，请重新授权')
                result = await session.call_tool(tool['name'], args)
                if result.isError:
                    raise ValueError('MCP 工具返回失败')
                return {'content':[b.text[:32000] for b in result.content if b.type == 'text']}


def invoke(provider, tool=None, args=None):
    validate_provider(provider)
    try:
        return asyncio.run(remote(provider, tool, args))
    except ValueError:
        raise
    except Exception:
        raise ValueError('MCP 连接或调用失败，请检查服务、只读声明和授权') from None


def local_agent_names():
    return {tool['publicName'] for tool,_ in tools.values()
            if not tool.get('ownerOnly') and tool.get('readOnlyHint') is True and (not tool.get('subscriptionOnly') or tool.get('delegable'))}


def agent_extensions(document, tool_id, allowed):
    # 旧任务只能继续使用创建时已授权、当前模板仍允许且总开关开启的本地只读工具。
    template = next((t for t in document.get('agentTools', []) if t['id'] == tool_id and t['enabled']), None)
    if template:
        names = local_agent_names().intersection(allowed, template['availableTools'])
        for definition, fn in exposed(document):
            if (definition['name'] in names and definition.get('readOnlyHint') is True
                    and (not definition.get('subscriptionOnly') or
                         (template.get('subscriptionOnly') and template.get('sandbox') == 'read-only'))):
                yield definition, fn


def exposed(document):
    ext = document.get('extensions', {})
    for desc, handler in tools.values():
        if desc.get('ownerOnly') and CHAT_SUBSCRIPTION in document.get('subscriptions', []):
            yield {**desc, 'name':desc['publicName']}, handler
    for name in ext.get('local', []):
        definition, fn = tools[name]
        yield {**definition, 'name':definition['publicName']}, fn
    for provider in ext.get('mcp', []):
        if provider['enabled']:
            for t in provider['tools']:
                name = 'ext_' + provider['name'] + '_' + t['name']
                yield {**t, 'type':'function', 'name':name}, lambda args,p=provider,t=t: invoke(p, t, args)
