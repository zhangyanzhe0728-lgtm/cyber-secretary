"""在提交的不同等待点撤销配对。临时工作台、受控 CLI 和本机模拟模型，不接触个人账号。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from events.impl.voice import REQUEST
from events.registry import make_event
from sessions.agent_cli import RejectedRequest
from sessions.codebuddy import CodeBuddy
from sessions.model_store import Endpoint, ModelStore
from sessions.roles import DEFAULT

if __package__:
    from .probe_codebuddy import Workspace
    from .probe_model import MemoryVault, serve_model
    from .test_voice import ORIGIN, TEXT
else:
    from probe_codebuddy import Workspace
    from probe_model import MemoryVault, serve_model
    from test_voice import ORIGIN, TEXT


class Submission(unittest.TestCase):
    def prepare(self, cli=False):
        stack = self.enterContext(ExitStack())
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch('sessions.codex.codex_command', side_effect=RuntimeError('未安装')))
        stack.enter_context(patch('sessions.model_store.SystemVault', return_value=MemoryVault()))
        stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('不应启动外部进程')))
        stack.enter_context(patch.object(CodeBuddy, 'installed', return_value=cli))
        stack.enter_context(patch.object(CodeBuddy, 'check_access', return_value=None))
        self.calls = []

        def run_cli(engine, prompt, submitted, cancel, timeout, turn):
            submitted()
            self.calls.append(prompt)
            args = {'type': turn.event['type']}
            if turn.confirm('get_event_definition', args):
                turn.invoke('get_event_definition', args)
            return '合成回执'

        stack.enter_context(patch.object(CodeBuddy, 'run_turn', run_cli))
        path = root / 'config.json'
        key = 'codebuddy'
        if not cli:
            model = serve_model(stack)
            model.next_call = lambda p, i, m: None if i else ('get_event_definition', dict(type=p['event']['type']))
            self.calls = model.calls
            store = ModelStore(path.with_suffix('.models.sqlite3'))
            key = store.save(Endpoint('custom', model.base, model.model), model.secret, False, 100, 100)

        self.app = app = Workspace(stack, path)
        self.session = app.hub.session(key)
        self.session.first_use.check_now()
        doc = app.config.read()
        self.source = dict(id='incoming', kind='manual', name='合成登记', config={})
        doc['sources'].append(self.source)
        doc['subscriptions'].append(dict(id='target', name='登记', enabled=True, delivery='internal',
                                         tools=[], match=dict(sourceId='incoming', type='manual.request')))
        doc['secretary'].update(enabled=True, cwd=str(root))
        doc['automationProvider'] = key
        app.config.save(doc)
        self.portal = app.config.voice
        self.portal.port = 0
        self.desktop('addQuery', targetId='target', name='查进度', phrases=TEXT)
        invite = self.desktop('invite', origin=ORIGIN)['url'].split('#pair=')[1]
        pair = self.portal.mobile(ORIGIN, '', dict(action='pair', invite=invite, name='合成设备'))
        state = self.desktop('status')
        self.device = state['pending'][0]['id']
        self.desktop('approve', id=self.device, code=pair['code'], queryId=state['queries'][0]['id'])
        self.token = pair['token']
        self.ordinary('before')
        self.rid = self.portal.mobile(ORIGIN, self.token, dict(action='prepare', text=TEXT))['requestId']

    def desktop(self, action, **fields):
        return self.portal.desktop(DEFAULT, dict(action=action, revision=self.app.config.published_revision, **fields))

    def ordinary(self, key):
        now = datetime.now(timezone.utc)
        event = make_event(self.source, 'manual.request', key, now.isoformat(), now, dict(text='合成输入'))
        cfg = self.app.config
        self.assertEqual((['target'], 'queued'), cfg.journal.route(cfg.read(), event, self.app.main.enqueue))
        self.app.finish(event.id, session=self.session)

    def revoke_during(self, obj, name, *, follow_up=False):
        entered, release = threading.Event(), threading.Event()
        session, initial = self.session, getattr(obj, name)
        count = len(self.calls)

        def blocked(*args, **kwargs):
            result = initial(*args, **kwargs)
            turn = session.active_turn
            if (threading.current_thread() is session.worker and turn and turn.event['type'] == REQUEST
                    and (name != 'status' or turn.started) and (not follow_up or len(self.calls) > count)):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError
            return result

        def confirm():
            try:
                self.portal.mobile(ORIGIN, self.token, dict(action='confirm', requestId=self.rid))
            except PermissionError:
                pass  # 同一请求的手机回执可能恰好在撤权后读取。

        with patch.object(obj, name, blocked), ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(confirm)
            try:
                self.assertTrue(entered.wait(10))
                ident = session.active_turn.job
                self.desktop('revoke', id=self.device)
            finally:
                release.set()
            task.result()
            self.app.finish(ident, 'uncertain' if follow_up else 'failed', session)
        self.assertEqual(len(self.calls) - count, int(follow_up))
        self.assertTrue(session.owns_lock)
        if not follow_up:
            self.ordinary('after')
            self.assertNotIn(REQUEST, str(self.calls[count:]))

    def test_cli_revoke_after_check_before_queue_commit(self):
        self.prepare(cli=True)
        self.revoke_during(self.session, 'check_send')

    def test_cli_timeout_does_not_mask_explicit_presend_refusal(self):
        with (patch('sessions.codebuddy.command', return_value=['fixture']),
              patch('subprocess.Popen'), patch('sessions.codebuddy.Exchange') as exchange):
            exchange.return_value.timed_out = True
            exchange.return_value.submitting = False
            exchange.return_value.exchange.side_effect = RejectedRequest('restricted')
            with self.assertRaises(RejectedRequest) as refused:
                CodeBuddy().complete('合成输入', lambda: None, threading.Event())
            self.assertEqual(refused.exception.phase, 'restricted')

    def test_api_revoke_during_quota_reservation(self):
        self.prepare()
        self.revoke_during(self.session.engine.store, 'reserve')
        self.assertEqual(self.session.engine.status()['used'], len(self.calls) + 1)

    def test_api_revoke_during_final_credential_check(self):
        self.prepare()
        self.revoke_during(self.session.engine, 'status')

    def test_api_revoke_after_first_request_blocks_tool_result_but_keeps_uncertainty(self):
        self.prepare()
        self.revoke_during(self.session.engine.store, 'reserve', follow_up=True)
