"""用本机回环服务验证真实 HTTP 客户端、工具发现和定义复核。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from unittest.mock import patch

from integrations.external import exposed, invoke


class ExampleService(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if 'id' not in request:
            self.send_response(202)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if request['method'] == 'initialize':
            result = dict(protocolVersion=request['params']['protocolVersion'],
                          serverInfo=dict(name='example',version='1'), capabilities=dict(tools={}))
        elif request['method'] == 'tools/list':
            schema = dict(type='object',properties={})
            result = dict(tools=[
                dict(name='find', description=self.server.description, inputSchema=schema, annotations=dict(readOnlyHint=True)),
                dict(name='save', description='edit', inputSchema=schema, annotations=dict(readOnlyHint=False)),
                dict(name='other', description='unknown', inputSchema=schema)])
        elif request['method'] == 'tools/call':
            self.server.calls.append(request['params']['name'])
            result = dict(content=[dict(type='text', text='sample')], isError=False)
        else:
            self.send_error(400)
            return
        body = json.dumps(dict(jsonrpc='2.0',id=request['id'],result=result)).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MCPTests(unittest.TestCase):
    def test_read_only_discovery_call_and_changed_definition(self):
        provider = dict(name='Docs', enabled=True, urlEnv='TEST_LOCAL_DOCS_URL', tokenEnv='', tools=[])
        with ThreadingHTTPServer(('127.0.0.1', 0), ExampleService) as server:
            server.description, server.calls = 'search', []
            thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, {provider['urlEnv']:f'http://127.0.0.1:{server.server_port}/mcp'}):
                    provider['tools'] = invoke(provider)
                    self.assertEqual([t['name'] for t in provider['tools']], ['find'])
                    doc = dict(extensions=dict(mcp=[provider]))
                    (desc, call), = exposed(doc)
                    self.assertEqual(desc['name'],'ext_Docs_find')
                    self.assertEqual(call({}), {'content':['sample']})
                    server.description = 'definition changed'
                    with self.assertRaises(ValueError):
                        call({})
                    self.assertEqual(server.calls, ['find'])
                    provider['enabled'] = False
                    self.assertEqual(list(exposed(doc)), [])
            finally:
                server.shutdown()
                thread.join(2)

    def test_discovery_budget_leaves_time_for_bridge_and_client(self):
        from sessions.transparency import BRIDGE_SECONDS, EXTERNAL_MCP_SECONDS, MCP_TOOL_SECONDS
        self.assertLess(EXTERNAL_MCP_SECONDS, BRIDGE_SECONDS)
        self.assertLess(BRIDGE_SECONDS, MCP_TOOL_SECONDS)

    def test_cleartext_remote_and_credential_in_url_are_rejected(self):
        provider = dict(name='Docs', enabled=True, urlEnv='TEST_LOCAL_DOCS_URL', tokenEnv='', tools=[])
        for address in ('http://example.invalid/mcp', 'https://user@localhost/mcp', 'https://example.invalid/mcp?q=1'):
            with self.subTest(address=address), patch.dict(os.environ, {provider['urlEnv']:address}), self.assertRaises(ValueError):
                invoke(provider)
