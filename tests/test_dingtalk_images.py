import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from integrations.dingtalk_images import download_image, image_account, image_event, read_image
from events.routing import Journal
from events.models import Event
from sessions.codex import CodexSession, defaults, public_item
from sessions.tools import TOOL_DEFINITIONS, handle_mcp
from web.server import make_server


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
TOOL = 'download_dingtalk_image'


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.doc = {'secretary': defaults(), 'dingtalk': {'accounts': [{'id': 'a', 'profile': 'corp:test'}]},
                    'sources': [{'kind': 'dingtalk', 'id': 'work', 'config': {
                        'accountId': 'a', 'conversations': [{'id': 'group'}]}}]}
        self.event = {'type': 'dingtalk.message.received', 'id': 'event', 'sourceId': 'work', 'data': {
            'conversation': {'id': 'group'}, 'messageId': 'current',
            'content': [{'type': 'text', 'text': '正文[图片消息](mediaId=@first)[图片消息](mediaId=@second)'}],
            'replyToMessageId': 'prior', 'quote': {'message_id': 'prior', 'conversation_id': 'group',
                                                  'content': '[图片消息](mediaId=@old)'}}}
        self.doc['secretary']['availableTools'].append(TOOL)
        self.doc['secretary']['mcpServers']['events']['tools'] = TOOL_DEFINITIONS
        self.args = {'conversationId': 'group', 'messageId': 'current', 'mediaId': '@second'}

    def test_multiple_and_quoted(self):
        for message, media in [('current', '@first'), ('current', '@second'), ('prior', '@old')]:
            args = dict(self.args, messageId=message, mediaId=media)
            self.assertEqual(image_account(self.doc, self.event, args), 'corp:test')
        with patch('integrations.dingtalk_images.subprocess.run') as run:
            for change in [{'conversationId': 'other'}, {'messageId': 'prior'}, {'mediaId': '@old'},
                           {'mediaId': '@sec'}, {'sourceId': 'other'}, {'output': 'arbitrary'}, {'mediaId': ''}]:
                with self.assertRaises((PermissionError, ValueError)):
                    download_image(self.doc, self.event, {**self.args, **change})
            self.event['data']['quote']['conversation_id'] = 'other'
            with self.assertRaises(PermissionError):
                download_image(self.doc, self.event, args)
            run.assert_not_called()

    def test_bad_files_and_timeout(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'x'
            path.write_bytes(b'<html>login')
            with self.assertRaises(ValueError):
                read_image(path)
            path.write_bytes(PNG)
            with patch('integrations.dingtalk_images.MAX_BYTES', 10), self.assertRaises(ValueError):
                read_image(path)
        with patch('integrations.dingtalk_images.subprocess.run', side_effect=subprocess.TimeoutExpired('x', 1)):
            with self.assertRaisesRegex(RuntimeError, '超时'):
                download_image(self.doc, self.event, self.args)

    def test_authenticated_mcp_image_and_history(self):
        with TemporaryDirectory() as folder:
            config = SimpleNamespace(read=lambda: self.doc, journal=Journal(Path(folder)/'events.sqlite3'))
            self.doc.update(revision=1, subscriptions=[], agentTools=[])
            config.journal.remember(self.doc)
            config.journal.route(self.doc,Event(**self.event,receivedAt='t',occurredAt='t'),lambda _: None)
            secretary = CodexSession(config, folder)
            with secretary.db() as db:
                db.execute("INSERT INTO jobs(id,event,status,created_at) VALUES(?,?,'running','t')",
                           ('event', json.dumps(self.event)))
            server = make_server(config, None, 0, secretary, SimpleNamespace(), 'test-token')
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            def fake_run(command, **kwargs):
                self.assertIn('--profile=corp:test', command)
                self.assertIn('--type=mediaId', command)
                self.assertIn('--message-id=current', command)
                self.assertIn('--resource-id=@second', command)
                self.assertIn('--open-conversation-id=group', command)
                path = Path(kwargs['cwd']) / 'received.img'
                path.write_bytes(PNG)
                self.output = path
                return SimpleNamespace(returncode=0)
            request = {'method': 'tools/call', 'params': {'name': TOOL, 'arguments': self.args}}
            try:
                with patch.dict(os.environ, {'CYBER_SECRETARY_AGENT_URL': f'http://127.0.0.1:{server.server_port}/api/agent-tools/call',
                                             'CYBER_SECRETARY_AGENT_TOKEN': 'test-token'}), \
                        patch('integrations.dingtalk_images.subprocess.run', side_effect=fake_run) as run:
                    result = handle_mcp(request, TOOL_DEFINITIONS)
                    self.assertFalse(result['isError'], result)
                    self.assertFalse(self.output.parent.exists())
                    item = public_item({'type':'mcpToolCall', 'tool': TOOL, 'result': result})
                    self.assertNotIn('data', item['result']['content'][0])
                    image = result['content'][0]
                    self.assertEqual((image['type'], image['mimeType']), ('image','image/png'))
                    self.assertEqual(base64.b64decode(image['data']), PNG)
                    self.doc['dingtalk']['accounts'][0]['profile']='other:test'
                    self.assertTrue(handle_mcp(request, TOOL_DEFINITIONS)['isError'])
                    self.doc['dingtalk']['accounts'][0]['profile']='corp:test'
                    self.doc['secretary']['availableTools'].remove(TOOL)
                    self.assertTrue(handle_mcp(request, TOOL_DEFINITIONS)['isError'])
                    self.doc['secretary']['availableTools'].append(TOOL)
                    self.doc['secretary']['mcpServers']['events']['enabled'] = False
                    self.assertTrue(handle_mcp(request, TOOL_DEFINITIONS)['isError'])
                    run.assert_called_once()
                with secretary.db() as db:
                    db.execute("UPDATE jobs SET status='completed'")
                with self.assertRaises(PermissionError):
                    image_event(secretary, None, 'secretary')
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                secretary.close()
