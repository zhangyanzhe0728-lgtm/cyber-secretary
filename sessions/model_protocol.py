"""OpenAI 兼容的 Chat Completions。只翻译本轮消息，不在协议层派发业务。"""
import asyncio
import json
import re
import secrets
import time

import httpx

from events.registry import ToolRefused
from .agent_cli import Cancelled, ConnectionIssue, RejectedRequest
from .tool_turn import encoded


MAX_REQUESTS = 12
MAX_CALLS = 24
MAX_BYTES = 2 * 1024 * 1024


class UnsupportedTools(RejectedRequest):
    def __init__(self):
        super().__init__('modelRequest')


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _decode(value):
    result = json.loads(value, object_pairs_hook=_object)
    # 同时拒绝非有限数值和损坏的 Unicode。
    encoded(result).encode('utf-8')
    if not isinstance(result, dict):
        raise ValueError
    return result


def _reply(raw, secret):
    """只接受完整的单一终态。不执行正文里的命令，也不猜测截断参数。"""
    try:
        body = _decode(raw)
        if 'error' in body or secret in encoded(body):
            raise ValueError
        choice, = body['choices']
        message = choice['message']
        if message['role'] != 'assistant' or message.get('refusal') or message.get('function_call'):
            raise ValueError
        content = message.get('content')
        if content is not None and not isinstance(content, str):
            raise ValueError
        calls = message.get('tool_calls') or []
        if choice['finish_reason'] == 'stop' and not calls and content and content.strip():
            return dict(role='assistant', content=content), []
        if (choice['finish_reason'] != 'tool_calls' or not isinstance(calls, list) or
                not 1 <= len(calls) <= MAX_CALLS):
            raise ValueError
        reply = dict(role='assistant', content=content, tool_calls=[])
        thought = message.get('reasoning_content')
        if isinstance(thought, str):
            reply['reasoning_content'] = thought  # 仅用于同一轮的兼容接口续接。
        parsed = []
        for call in calls:
            ident, fn = call['id'], call['function']
            name, args = fn['name'], fn['arguments']
            if (call['type'] != 'function' or not isinstance(ident, str) or
                    not re.fullmatch(r'[!-~]{1,256}', ident) or not isinstance(name, str) or
                    not isinstance(args, str) or len(args) > 262144):
                raise ValueError
            obj = _decode(args)
            if secret in encoded(obj):
                raise ValueError
            parsed.append((ident, name, obj))
            reply['tool_calls'].append(dict(id=ident, type='function', function=dict(name=name, arguments=args)))
        return reply, parsed
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError, RecursionError):
        raise ConnectionIssue('modelReply') from None


def functions(definitions):
    return [dict(type='function', function=dict(name=item['name'], description=item['description'],
                                                parameters=item['inputSchema'])) for item in definitions]


class Completion:
    def __init__(self, endpoint, secret, cancel, deadline, reserve, before_send=None):
        self.endpoint, self._secret = endpoint, secret
        self.cancel, self.deadline = cancel, deadline
        self.reserve, self.before_send = reserve, before_send
        self.sent = 0
        self._tls = None

    def guard(self):
        if self.cancel.is_set():
            if not self.sent:
                raise Cancelled()
            # 取消本机读取不代表模型服务已停止或不会计费。
            raise ConnectionIssue('modelReply')
        if time.monotonic() >= self.deadline:
            # 本地队列已提交也可能还没发出首个请求，此时允许本人重试。
            issue = RejectedRequest if not self.sent else ConnectionIssue
            raise issue('timeout')

    async def _request(self, data):
        headers = {'Authorization': 'Bearer ' + self._secret, 'Content-Type': 'application/json',
                   'Accept': 'application/json', 'Accept-Encoding': 'identity'}
        # 同一轮串行回填工具结果，只加载一次 HTTPX 默认信任库。
        # 每个请求仍使用独立客户端，每次新对话轮次或连接检测重新加载。
        if self._tls is None:
            self._tls = httpx.create_ssl_context(trust_env=False)
        async with httpx.AsyncClient(verify=self._tls, trust_env=False, follow_redirects=False, timeout=90) as client:
            self.guard()
            if not self.sent and self.before_send:
                # 将本次凭据版本和额度校验放在本地队列的提交边界内。锁不跨网络请求。
                self.before_send(self.reserve)
            else:
                self.reserve()
            self.guard()
            self.sent += 1
            async with client.stream('POST', self.endpoint.base + '/chat/completions',
                                     content=data, headers=headers) as response:
                if response.status_code in (401, 403):
                    raise RejectedRequest('keyRequired')
                if response.status_code in (402, 429):
                    raise RejectedRequest('modelQuota')
                if response.status_code in (400, 422):
                    raise UnsupportedTools()
                if response.status_code in (404, 405, 413, 415):
                    raise RejectedRequest('modelRequest')
                if response.status_code >= 500:
                    raise ConnectionIssue('modelNetwork')
                if response.status_code != 200:
                    raise ConnectionIssue('modelRequest')
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    if len(raw) + len(chunk) > MAX_BYTES:
                        raise ConnectionIssue('modelReply')
                    raw.extend(chunk)
                return _reply(raw, self._secret)

    async def _wait(self, data):
        task = asyncio.create_task(self._request(data))
        try:
            while not task.done():
                self.guard()
                await asyncio.wait({task}, timeout=.1)
            # 保留已知的连接失败或明确拒绝。即使请求成功，也不能处理迟到的工具指令。
            result = task.result()
            self.guard()
            return result
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def ask(self, messages, definitions=(), *, sample=False):
        self.guard()
        if self.sent >= MAX_REQUESTS:
            raise ConnectionIssue('modelRounds')
        payload = dict(model=self.endpoint.model, messages=messages, stream=False)
        if definitions:
            payload['tools'] = functions(definitions)
        if self.endpoint.service == 'deepseek':
            payload['thinking'] = {'type': 'disabled'}
        elif self.endpoint.service == 'bailian':
            payload['enable_thinking'] = False
        if sample and self.endpoint.service in ('deepseek', 'bailian'):
            payload['max_tokens'] = 256
        data = encoded(payload).encode('utf-8')
        if len(data) > MAX_BYTES or self._secret.encode('ascii') in data:
            raise ConnectionIssue('modelRequest')
        try:
            return asyncio.run(self._wait(data))
        except RejectedRequest as exc:
            # 首次请求遭明确拒绝时没有业务效果。回填失败前可能已操作，仍需人工核对。
            if not sample and self.sent > 1:
                raise ConnectionIssue(exc.phase) from None
            raise
        except (ConnectionIssue, Cancelled):
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            issue = RejectedRequest if self.sent <= 1 else ConnectionIssue
            raise issue('modelNetwork' if isinstance(exc, httpx.ConnectError) else 'timeout') from None
        except (TimeoutError, httpx.TimeoutException):
            raise ConnectionIssue('timeout') from None
        except Exception:
            # 服务商响应、网络异常和鉴权头一律不进入应用错误与会话日志。
            raise ConnectionIssue('modelNetwork') from None


def probe(client):
    """独立合成样本，既不读取工作台上下文，也不授予任何真实工具。"""
    system = dict(role='system', content='请按要求完成连接检测，只返回要求的短答案。')
    first, calls = client.ask([system, dict(role='user', content='请只回复 OK。')], sample=True)
    if calls or not first['content'].strip():
        raise ConnectionIssue('modelReply')
    definitions = [dict(name='connection_test', description='获取本次测试的随机校验码。',
                        inputSchema=dict(type='object', properties={}, additionalProperties=False))]
    messages = [system, dict(role='user', content='请先调用 connection_test 获取校验码。收到结果后只回复码本身，不能带其他文字。')]
    try:
        reply, calls = client.ask(messages, definitions, sample=True)
        if len(calls) != 1 or calls[0][1:] != ('connection_test', {}):
            return False
        nonce = secrets.token_hex(5)
        messages.extend([reply, dict(role='tool', tool_call_id=calls[0][0], content=nonce)])
        final, calls = client.ask(messages, definitions, sample=True)
        return not calls and final['content'].strip() == nonce
    except UnsupportedTools:
        return False


def converse(client, prompt, turn=None, authorize=lambda: None):
    data = json.loads(prompt)
    if turn is None:
        system = '本连接只能对话，没有任何工具或实际执行权限。请按以下处理规则回复，不得声称已执行操作。\n' + encoded(data.pop('handlingRules'))
    else:
        instructions = data.pop('instructions')
        system = '\n\n'.join(filter(None, [instructions.get('baseInstructions'), instructions.get('developerInstructions')]))
        if not turn.checked:
            system += '\n首先调用 get_event_definition，type 必须等于 event.type。收到规则后再处理本轮事件。'
    messages = [dict(role='system', content=system), dict(role='user', content=encoded(data))]
    seen = set()
    refused = {}
    while True:
        offered = []
        if turn is not None:
            if client.sent:
                turn.guard()
            offered = turn.definitions if turn.checked else [turn.tools['get_event_definition']]
        reply, calls = client.ask(messages, offered)
        if not calls:
            return reply['content']
        available = {item['name'] for item in offered}
        for ident, name, _ in calls:
            if name not in available or ident in seen:
                raise ConnectionIssue('restricted')
            seen.add(ident)
        if len(seen) > MAX_CALLS or client.sent >= MAX_REQUESTS:
            raise ConnectionIssue('modelRounds')
        messages.append(reply)
        for ident, name, args in calls:
            client.guard()
            turn.guard()
            authorize()
            key = (name, encoded(args))
            if key in refused:
                result = refused[key]
            elif not turn.confirm(name, args):
                turn.guard()
                result = {'error': '该操作未获允许，不能重试或声称已执行。'}
            else:
                authorize()
                try:
                    result = turn.invoke(name, args)
                except ToolRefused as exc:
                    # 调度器已记录失败。只阻止本轮重复执行原请求，其他调用仍需各自核权。
                    result = refused[key] = dict(error=str(exc), retryable=False,
                                                 note='本次请求已拒绝，不要重试或声称成功。')
                except Exception:
                    # 失败可能发生在真实操作之后，不给模型自动重试的机会。
                    raise ConnectionIssue('tools') from None
            # 大块二进制不能被解释成文本。兼容未来工具返回未在定义中声明的图片。
            if isinstance(result, dict) and result.get('type') == 'image' and 'data' in result:
                result = {'error': '本连接只能接收文字，无法查看图片。请勿重试或推断图片内容。'}
            messages.append(dict(role='tool', tool_call_id=ident, content=encoded(result)))
