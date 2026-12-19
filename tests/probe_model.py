"""本机合成的 Chat Completions 服务，只替代模型决策。供隔离测试和浏览器验收共用。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets

if __package__:
    from .probe_codebuddy import dump, serve, weekly_decision
else:
    from probe_codebuddy import dump, serve, weekly_decision


class MemoryVault:
    """只在测试工作台内使用。"""
    def __init__(self):
        self.values = {}

    def read(self, target):
        return self.values[target]

    def write(self, target, secret):
        self.values[target] = secret

    def forget(self, target):
        self.values.pop(target, None)


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        server = self.server
        try:
            assert self.path == '/v1/chat/completions'
            assert self.headers.get('Authorization') == 'Bearer ' + server.secret
            body = self.rfile.read(int(self.headers['Content-Length']))
            assert server.secret.encode() not in body
            request = json.loads(body)
            assert request['model'] == server.model and request['stream'] is False
            server.calls.append(request)
            if server.reject:
                self.send_error(server.reject)
                return
            message = self.answer(request)
            finish = 'tool_calls' if message.get('tool_calls') else 'stop'
            result = dict(id='chatcmpl-test', object='chat.completion', model=server.model,
                          choices=[dict(index=0, message=message, finish_reason=finish)])
            data = dump(result).encode()
        except Exception as exc:
            server.errors.append(exc)
            self.send_error(500)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def answer(self, request):
        supplied = set()
        for item in request.get('tools', []):
            fn = item['function']
            assert item['type'] == 'function' and fn['name'] not in supplied
            assert fn['description'] and fn['parameters']['type'] == 'object'
            supplied.add(fn['name'])

        def call(name, args):
            assert name in supplied, (name, supplied)
            action = dict(id='call_' + secrets.token_hex(8), type='function',
                          function=dict(name=name, arguments=dump(args)))
            return dict(role='assistant', content=None, tool_calls=[action])

        messages = request['messages']
        for index, item in enumerate(messages):
            if item['role'] == 'tool':
                previous = messages[index - 1]
                assert previous['role'] == 'assistant'
                original, = previous['tool_calls']
                assert item['tool_call_id'] == original['id']

        system, user = messages[:2]
        assert system['role'] == 'system' and system['content'] and user['role'] == 'user'
        if not user['content'].startswith('{'):
            # 连接检测只有合成问题及无副作用的测试函数，不能包含任何真实业务上下文。
            assert len(messages) in (2, 4) and 'max_tokens' not in request
            if not supplied:
                return dict(role='assistant', content='OK')
            assert supplied == {'connection_test'}
            if self.server.text_only:
                return dict(role='assistant', content='此模型只能对话。')
            if len(messages) == 2:
                return call('connection_test', {})
            return dict(role='assistant', content=messages[-1]['content'])

        prompt = json.loads(user['content'])
        event = prompt['event']
        if self.server.text_only:
            assert not supplied and len(messages) == 2 and event['type'] == 'owner.message'
            self.server.turns.append(prompt)
            return dict(role='assistant', content='仅对话的合成回复。')
        count = sum(1 for m in messages if m['role'] == 'tool')
        if not count:
            self.server.turns.append(prompt)
            if prompt['role'] == 'secretary':
                assert supplied == {'get_event_definition'}, supplied
        else:
            value = json.loads(messages[-1]['content'])
            self.server.results.append(value)
            if count == 1 and prompt['role'] == 'secretary':
                assert value['type'] == event['type'] and value['subscriptions'] and value['handlingRules']
                assert event['id'] in value['matchedVersions']
            if event['type'] == 'owner.message':
                assert supplied == {'get_event_definition', 'inspect_setup', 'propose_setup'}
            else:
                assert not supplied.intersection({'inspect_setup', 'propose_setup'})
        action = self.server.next_call(prompt, count, messages)
        if action:
            return call(*action)
        return dict(role='assistant', content='合成回复。')


def serve_model(stack):
    server = ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler)
    server.secret = secrets.token_hex(24)
    server.model = 'fixture'
    server.text_only = False
    server.reject = None
    server.base = f'http://127.0.0.1:{server.server_port}/v1'
    server.calls, server.turns, server.results, server.errors = [], [], [], []
    server.next_call = weekly_decision()
    return serve(stack, server)
