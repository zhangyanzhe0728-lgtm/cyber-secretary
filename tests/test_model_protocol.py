"""仅使用内存 HTTP 传输，验证模型协议、能力探测和单轮调用边界。"""
import json
import secrets
import ssl
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

import httpx

from sessions.agent_cli import Cancelled, ConnectionIssue, RejectedRequest
from sessions import model_protocol as protocol
from sessions.model_api import ToolModel
from sessions.model_store import Endpoint
from sessions.tool_turn import offer
from sessions.tools import TOOL_DEFINITIONS


LOOKUP = 'get_event_definition'
PROMPT = json.dumps(dict(instructions=dict(developerInstructions='当前指令'),
                         role='secretary', event=dict(type='owner.message'), history=[]))
CUSTOM = Endpoint('custom', 'https://model.example/v1', 'example/chat:1')


def function(ident, name='sample', arguments='{}'):
    return dict(id=ident, type='function', function=dict(name=name, arguments=arguments))


def reply(text=None, *calls, reason=None):
    message = dict(role='assistant', content=text)
    if calls:
        message.update(tool_calls=calls, reasoning_content='临时推理')
    end = reason or ('tool_calls' if calls else 'stop')
    return dict(choices=[dict(message=message, finish_reason=end)])


def tools(checked=True):
    definitions = [dict(name=name, description='合成工具', inputSchema=dict(type='object'), local=True)
                   for name in (LOOKUP, 'sample')]
    turn = Mock(checked=checked, definitions=definitions, tools={t['name']: t for t in definitions})
    turn.confirm.return_value = True

    def invoke(name, args):
        if name == LOOKUP:
            turn.checked = True
        return dict(ok=True)

    turn.invoke.side_effect = invoke
    return turn


class ProtocolCase(unittest.TestCase):
    def setUp(self):
        self.secret = secrets.token_urlsafe(24)
        self.responses, self.requests, self.trace = [], [], []
        self.cancel = threading.Event()
        make_client = httpx.AsyncClient

        def create(**options):
            return make_client(transport=httpx.MockTransport(self.send), **options)

        factory = patch.object(protocol.httpx, 'AsyncClient', side_effect=create)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def send(self, request):
        self.requests.append(request)
        self.trace.append('post')
        step = self.responses.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = step(json.loads(request.content))
        if isinstance(step, httpx.Response):
            return step
        raw = step if isinstance(step, bytes) else json.dumps(step).encode()
        return httpx.Response(200, stream=httpx.ByteStream(raw))

    def client(self, *responses, endpoint=CUSTOM):
        self.responses = list(responses)
        def start(reserve):
            reserve()
            self.trace.append('start')

        return protocol.Completion(endpoint, self.secret, self.cancel, time.monotonic() + 15,
                                   lambda: self.trace.append('reserve'), start)

    def issue(self, phase, fn, *args):
        with self.assertRaises(ConnectionIssue) as caught:
            fn(*args)
        self.assertEqual(caught.exception.phase, phase)
        self.assertNotIn(self.secret, str(caught.exception))

    def test_service_presets_and_custom_request_shape(self):
        for service, base, model, options in [
            ('deepseek', 'https://api.deepseek.com', 'deepseek-flash', dict(thinking=dict(type='disabled'))),
            ('bailian', 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-plus', dict(enable_thinking=False)),
            ('custom', CUSTOM.base, CUSTOM.model, {}),
        ]:
            with self.subTest(service=service):
                client = self.client(reply('完成'), endpoint=Endpoint(service, base, model))
                self.assertEqual(protocol.converse(client, json.dumps(dict(handlingRules=[], history=[]))), '完成')
                request = self.requests[-1]
                self.assertEqual(request.method, 'POST')
                self.assertEqual(str(request.url), base + '/chat/completions')
                self.assertEqual(request.headers['Authorization'], 'Bearer ' + self.secret)
                self.assertNotIn(self.secret.encode(), request.content)
                body = json.loads(request.content)
                self.assertEqual([item['role'] for item in body.pop('messages')], ['system', 'user'])
                self.assertEqual(body, dict(model=model, stream=False, **options))
                self.assertFalse(self.factory.call_args.kwargs['trust_env'])

    def test_one_verified_context_per_turn_and_separate_requests(self):
        with patch.object(httpx, 'create_ssl_context', wraps=httpx.create_ssl_context) as create:
            first = self.client(reply('第一次'), reply('第二次'))
            first.ask([])
            first.ask([])
            self.client(reply('下一轮')).ask([])
        self.assertEqual(create.call_args_list, [call(trust_env=False)] * 2)
        contexts = [c.kwargs['verify'] for c in self.factory.call_args_list]
        self.assertIs(contexts[0], contexts[1])
        self.assertIsNot(contexts[1], contexts[2])
        for ctx in contexts:
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.trace, ['reserve','start','post','reserve','post','reserve','start','post'])

    def test_probe_requires_actual_synthetic_call_and_tool_result_roundtrip(self):
        sample = reply(None, function('probe-1', 'connection_test'))
        client = self.client(reply('OK'), sample, lambda data: reply(data['messages'][-1]['content']))
        self.assertTrue(protocol.probe(client))
        one, two, three = [json.loads(r.content) for r in self.requests]
        for request in (one, two, three):
            self.assertEqual([m['role'] for m in request['messages'][:2]], ['system', 'user'])
            self.assertNotIn('max_tokens', request)
            self.assertNotIn('当前指令', str(request))
        self.assertNotIn('tools', one)
        self.assertEqual([t['function']['name'] for t in two['tools']], ['connection_test'])
        self.assertEqual(two['tools'], three['tools'])
        last = three['messages'][-1]
        self.assertEqual(last['role'], 'tool')
        self.assertEqual(last['tool_call_id'], 'probe-1')
        self.assertTrue(last['content'])
        self.assertNotIn(last['content'], json.dumps(two))
        self.assertEqual(self.trace, ['reserve', 'start', 'post', 'reserve', 'post', 'reserve', 'post'])

    def test_tool_incompatibility_is_text_only_but_service_errors_are_not(self):
        sample = reply(None, function('probe-1', 'connection_test'))
        for steps in [[reply('我已调用工具')], [reply(None, function('other'))], [httpx.Response(422)],
                      [sample, reply('错误校验码')]]:
            with self.subTest(steps=steps):
                client = self.client(reply('OK'), *steps)
                self.assertFalse(protocol.probe(client))
                self.assertEqual(client.sent, 1 + len(steps))
        for code, phase in [(401, 'keyRequired'), (429, 'modelQuota'), (503, 'modelNetwork')]:
            self.issue(phase, protocol.probe, self.client(reply('OK'), httpx.Response(code)))
        self.issue('modelRequest', protocol.probe, self.client(httpx.Response(400)))

    def test_redirect_and_errors_are_never_forwarded_or_retried(self):
        for step, phase in [
            (httpx.Response(307, headers={'Location': 'https://other.example/'}), 'modelRequest'),
            (httpx.Response(403, content=self.secret), 'keyRequired'),
            (httpx.Response(402), 'modelQuota'),
            (httpx.ConnectError(self.secret), 'modelNetwork'),
            (httpx.ReadTimeout(self.secret), 'timeout'),
            (reply(self.secret), 'modelReply'),
            (reply(None, function('call', arguments=json.dumps(dict(value=self.secret)))), 'modelReply'),
        ]:
            with self.subTest(phase=phase):
                before = len(self.requests)
                self.issue(phase, self.client(step).ask, [])
                self.assertEqual(len(self.requests), before + 1)
                self.assertEqual(self.trace[-3:], ['reserve', 'start', 'post'])

    def test_only_clear_first_rejection_is_safe_for_manual_retry(self):
        for step in [httpx.ConnectError('offline'), httpx.ConnectTimeout('offline'), httpx.Response(429)]:
            with self.assertRaises(RejectedRequest):
                self.client(step).ask([])
            after_call = self.client(reply(None, function('a')), step)
            with self.assertRaises(ConnectionIssue) as raised:
                protocol.converse(after_call, PROMPT, tools())
            self.assertNotIsInstance(raised.exception, RejectedRequest)
        for step in [httpx.ReadTimeout('unknown'), httpx.Response(502), httpx.WriteError('unknown')]:
            with self.assertRaises(ConnectionIssue) as raised:
                self.client(step).ask([])
            self.assertNotIsInstance(raised.exception, RejectedRequest)

    def test_deadline_preserves_explicit_connection_failure_but_blocks_late_reply(self):
        def offline(_):
            client.deadline = 0
            raise httpx.ConnectTimeout('offline')

        client = self.client(offline)
        with self.assertRaises(RejectedRequest):
            client.ask([])

        def late(_):
            client.deadline = 0
            return reply(None, function('x'))

        client, turn = self.client(late), tools()
        with self.assertRaises(ConnectionIssue) as raised:
            protocol.converse(client, PROMPT, turn)
        self.assertNotIsInstance(raised.exception, RejectedRequest)
        self.assertEqual(raised.exception.phase, 'timeout')
        turn.invoke.assert_not_called()

    def test_text_protocol_omits_image_tools_and_never_serializes_binary_results(self):
        settings = dict(mcpServers=dict(events=dict(enabled=True, tools=TOOL_DEFINITIONS)))
        session = Mock(identity_task_id='secretary', agent_bridge={'url': 'http://127.0.0.1'},
                       engine=ToolModel(None, 'k', CUSTOM))
        catalog, _ = offer(session, settings)
        names = {entry['name'] for entry in catalog}
        self.assertIn(LOOKUP, names)
        self.assertNotIn('download_dingtalk_image', names)
        turn = tools()
        turn.invoke.side_effect = lambda *_: dict(type='image', mimeType='image/png', data='A' * (3 * 1024**2))
        client = self.client(reply(None, function('a')), reply('请补充文字说明。'))
        self.assertEqual(protocol.converse(client, PROMPT, turn), '请补充文字说明。')
        result = json.loads(self.requests[-1].content)['messages'][-1]['content']
        self.assertIn('无法查看图片', result)
        self.assertNotIn('AAAA', result)

    def test_malformed_or_incomplete_result_never_invokes_a_partial_batch(self):
        for bad in [b'{"choices":', reply('截断', reason='length'), reply('拒绝', reason='content_filter'),
                    reply(None, function('x'), reason='stop'), reply('   '),
                    dict(choices=reply('A')['choices'] + reply('B')['choices']),
                    *[reply(None, function('good'), function('bad', arguments=value))
                      for value in ['[]', '{"n":1,"n":2}', '{"n":NaN}', '{"n":', {'n': 1}]]]:
            with self.subTest(bad=bad):
                turn = tools()
                self.issue('modelReply', protocol.converse, self.client(bad), PROMPT, turn)
                turn.confirm.assert_not_called()
                turn.invoke.assert_not_called()

    def test_size_limits_and_cancellation_before_and_after_submission(self):
        with patch.object(protocol, 'MAX_BYTES', 200):
            self.issue('modelRequest', self.client().ask, [dict(role='user', content='a' * 200)])
            self.assertFalse(self.trace)
            self.issue('modelReply', self.client(reply('a' * 200)).ask, [])
        self.trace.clear()
        self.cancel.set()
        with self.assertRaises(Cancelled):
            self.client().ask([])
        self.cancel.clear()
        late = self.client()
        late.deadline = time.monotonic() - 1
        self.issue('timeout', late.ask, [])
        self.assertFalse(self.trace)

        def cancel_in_flight(_):
            self.cancel.set()
            return reply(None, function('x'))

        turn = tools()
        self.issue('modelReply', protocol.converse, self.client(cancel_in_flight), PROMPT, turn)
        turn.invoke.assert_not_called()
        self.assertEqual(self.trace, ['reserve', 'start', 'post'])

    def test_lookup_then_batch_honors_each_permission_and_pairs_results(self):
        turn = tools(checked=False)
        turn.confirm.side_effect = [True, False, True]
        args = dict(type='owner.message')
        client = self.client(reply(None, function('a', LOOKUP, json.dumps(args))),
                             reply(None, function('b'), function('c', arguments='{"n":2}')), reply('完成'))
        self.assertEqual(protocol.converse(client, PROMPT, turn), '完成')
        first, second, final = [json.loads(r.content) for r in self.requests]
        self.assertEqual(first['tools'], [dict(type='function', function=dict(
            name=LOOKUP, description='合成工具', parameters=dict(type='object')))])
        self.assertIn('当前指令', first['messages'][0]['content'])
        self.assertEqual([tool['function']['name'] for tool in second['tools']], [LOOKUP, 'sample'])
        self.assertEqual(turn.invoke.call_args_list, [call(LOOKUP, args), call('sample', {'n': 2})])
        self.assertEqual(turn.confirm.call_count, 3)
        results = [m for m in final['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], ['a', 'b', 'c'])
        self.assertIn('error', json.loads(results[1]['content']))
        self.assertTrue(json.loads(results[2]['content'])['ok'])

    def test_offer_and_call_id_checks_precede_tool_execution(self):
        first = reply(None, function('a'))
        for turn, batch in [(tools(False), first), (tools(), reply(None, function('a'), function('a'))),
                            (tools(), reply(None, function('a'), function('b', 'unknown')))]:
            self.issue('restricted', protocol.converse, self.client(batch), PROMPT, turn)
            turn.confirm.assert_not_called()
        turn = tools()
        self.issue('restricted', protocol.converse, self.client(first, first), PROMPT, turn)
        turn.invoke.assert_called_once()
        self.issue('restricted', protocol.converse, self.client(first), json.dumps({'handlingRules': []}))

    def test_withdrawal_during_approval_or_unconfirmed_tool_result_stops_this_turn(self):
        request = reply(None, function('x'))
        turn = tools()
        recheck = Mock(side_effect=[None, ConnectionIssue('keyRequired')])
        self.issue('keyRequired', protocol.converse, self.client(request), PROMPT, turn, recheck)
        turn.invoke.assert_not_called()
        turn.invoke.side_effect = RuntimeError(self.secret)
        self.issue('tools', protocol.converse, self.client(request), PROMPT, turn)
        turn.invoke.assert_called_once()
        self.assertEqual(len(self.requests), 2)

    def test_round_and_total_call_limits_do_not_start_more_tools(self):
        for cap, limit in [('MAX_REQUESTS', 2), ('MAX_CALLS', 1)]:
            with self.subTest(cap=cap), patch.object(protocol, cap, limit):
                turn = tools()
                client = self.client(reply(None, function('a')), reply(None, function('b')))
                self.issue('modelRounds', protocol.converse, client, PROMPT, turn)
                self.assertEqual(client.sent, 2)
                turn.invoke.assert_called_once()
