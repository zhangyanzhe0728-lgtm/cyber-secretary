from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from sessions.agents import AgentSession
from sessions.codex import CodexSession, defaults
from sessions.instructions import instruction_bundle
from sessions.tool_config import REPORT_INSTRUCTIONS
from web.server import make_server


class InstructionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.settings = defaults()
        self.settings.update(developerInstructions='我的职责', eventInstructions='事件约定', baseInstructions='基础要求')
        self.config = SimpleNamespace(read=lambda: {'secretary': deepcopy(self.settings)})
        self.session = CodexSession(self.config, self.temp.name)
        self.session.thread_id = 'current-thread'
        self.session.agent_bridge = {'url': 'http://localhost', 'token': 'test'}

    def tearDown(self):
        self.session.close()
        self.temp.cleanup()

    def test_secretary_preview_matches_actual_request_assembly(self):
        preview = instruction_bundle(self.settings, 'current-thread')
        actual = self.session.thread_params(self.settings)
        self.assertEqual(preview['developerInstructions'], actual['developerInstructions'])
        self.assertEqual(preview['baseInstructions'], actual['baseInstructions'])
        self.assertEqual(preview['identityInstructions'], self.session.identity_instructions())
        self.assertIn(preview['identityInstructions'], actual['developerInstructions'])
        self.assertNotIn('additionalContext', preview)
        self.assertIn('我的职责\n\n事件约定', preview['developerInstructions'])
        self.assertNotIn(REPORT_INSTRUCTIONS, preview['developerInstructions'])

    def test_agent_preview_includes_same_runtime_rules_and_context(self):
        child = AgentSession(self.config, Path(self.temp.name) / 'child')
        child.thread_id, child.identity_task_id = 'child-thread', 'child-task'
        child.agent_bridge = {**self.session.agent_bridge, 'canReport': True}
        child.caller_context = {'callerThreadId': 'parent-thread', 'taskId': 'child-task'}
        try:
            preview = instruction_bundle(self.settings, child.thread_id, child.identity_task_id, child.caller_context)
            self.assertEqual(preview, child.instruction_preview(self.settings))
            self.assertEqual(preview['developerInstructions'], child.thread_params(self.settings)['developerInstructions'])
            self.assertIn(REPORT_INSTRUCTIONS, preview['developerInstructions'])
            self.assertIn('parent-thread', preview['developerInstructions'])
        finally:
            child.close()

    def test_default_base_is_not_invented(self):
        preview = instruction_bundle({}, '{{threadId}}', '{{taskId}}')
        self.assertIsNone(preview['baseInstructions'])
        self.assertIn('{{threadId}}', preview['identityInstructions'])

    def test_http_preview_uses_unsaved_form_without_changing_config(self):
        original = deepcopy(self.config.read())
        server = make_server(self.config, None, 0, self.session)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def preview(payload):
            request = Request(f'http://127.0.0.1:{server.server_port}/api/session-instructions/preview',
                              data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'X-Event-Config': '1'})
            with urlopen(request) as response:
                return json.load(response)
        try:
            result = preview({'kind': 'secretary', 'fields': {'developerInstructions': '<draft>', 'eventInstructions': 'draft-events'}})
            self.assertIn('<draft>\n\ndraft-events', result['developerInstructions'])
            self.assertIn('current-thread', result['identityInstructions'])
            agent = preview({'kind': 'agent', 'fields': {'developerInstructions': 'agent draft'}})
            self.assertIn('{{callerThreadId}}', agent['developerInstructions'])
            self.assertIn('{{taskId}}', agent['identityInstructions'])
            with self.assertRaises(HTTPError) as error:
                preview({'kind': 'agent', 'fields': {'developerInstructions': []}})
            self.assertEqual(error.exception.code, 400)
            self.assertEqual(self.config.read(), original)
        finally:
            server.shutdown(); server.server_close(); worker.join()


if __name__ == '__main__':
    unittest.main()
