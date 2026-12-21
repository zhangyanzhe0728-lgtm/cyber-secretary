"""隔离验收事项的取证边界、失败回执、投递去重和队列恢复。"""
from datetime import datetime, timezone
import json
import os
import unittest
from unittest.mock import Mock, call, patch

import httpx

from events import adapters
from events.registry import ToolRefused
from inbox import threads
from integrations import gitlab_reader, workflows
from sessions import model_protocol
from sessions.agent_cli import ConnectionIssue

if __package__:
    from . import test_model_business as api, test_model_protocol as protocol
    from .test_gitlab_reader import chat, gitlab_stub, source, update
    from .test_workflows import WorkflowCase
else:
    import test_model_business as api, test_model_protocol as protocol
    from test_gitlab_reader import chat, gitlab_stub, source, update
    from test_workflows import WorkflowCase


READ, UPDATE = 'ext_local_read_case', 'ext_local_update_case'


class CaseAccess(WorkflowCase):
    def pipeline(self):
        with gitlab_stub(self.project('pipelines')):
            self.enable('pipeline', project='git', logs='excerpt')
            self.route('first', update())

    def pause_and_restore(self):
        for enabled in (False, True):
            doc = self.store.read()
            doc['subscriptions'][-1]['enabled'] = enabled
            self.store.save(doc)

    def test_revision_changes_even_if_permissions_restored_between_requests(self):
        self.pipeline()
        for after in range(1, 5):  # 元数据、失败任务、日志、最后一次版本核对。
            def change(request, data):
                if len(calls) == after:
                    self.pause_and_restore()

            with (self.subTest(after=after), gitlab_stub(self.git, hook=change) as calls,
                  patch('integrations.case_tools._issue') as issue):
                with self.assertRaisesRegex(ToolRefused, '配置已变化'):
                    self.call(READ)
                self.assertEqual(len(calls), after)
                issue.assert_not_called()

    def test_verify_cannot_read_or_write_after_authority_change(self):
        self.pipeline()
        for before_request in (True, False):
            with gitlab_stub(self.git):
                evidence = self.call(READ)

            def change(request, data):
                if not before_request:
                    self.pause_and_restore()

            with self.subTest(before_request=before_request), gitlab_stub(self.git, hook=change) as calls:
                create = gitlab_reader._client

                def client(token):
                    if before_request:
                        self.pause_and_restore()
                    return create(token)

                with patch.object(gitlab_reader, '_client', client), self.assertRaisesRegex(ToolRefused, '配置已变化'):
                    self.write(evidence)
                self.assertEqual(len(calls), 0 if before_request else 1)
                self.assertEqual(self.store.mailbox.listing()['total'], 0)

    def test_working_repeats_only_when_previous_evidence_was_incomplete_and_now_complete(self):
        with gitlab_stub(self.project()):
            card = self.prepare('review', chat=self.group(), project='git')
            self.decision(card)
            sample = card['samples'][0]['event']

        def capture(key, sha, complete, duplicate):
            self.route(key, sample)
            with gitlab_stub(self.git, sha=sha * 40, diff=None if complete else ''):
                result = self.call(READ)
                self.assertEqual(result['duplicate'], duplicate)
                if duplicate:
                    self.assertNotIn('receipt', result)
                else:
                    self.assertEqual(result['resource']['complete'], complete)
                    self.write(result, state='working')

        capture('first', 'b', True, False)
        capture('unchanged', 'b', True, True)
        capture('less', 'b', False, True)
        capture('new', 'c', False, False)
        capture('still-missing', 'c', False, True)
        capture('recovered', 'c', True, False)
        capture('already-updated', 'c', True, True)
        self.assertEqual(self.store.mailbox.notify.call_count, 3)
        self.assertEqual(self.store.mailbox.listing()['total'], 1)


class ToolRefusalTests(unittest.TestCase):
    def test_public_reasons_contain_no_original_body(self):
        with self.assertRaises(ToolRefused):
            gitlab_reader.resolve(source(), chat('请评审 !42 和 !77'))
        git = source('pipelines')
        for value in ('', 'invalid\nvalue'):
            with (patch.dict(os.environ, {git['config']['tokenEnv']: value}),
                  patch.object(gitlab_reader, '_client') as client):
                with self.assertRaises(ToolRefused):
                    gitlab_reader.read(git, update())
                client.assert_not_called()
        with gitlab_stub(git, state='success'), self.assertRaises(ToolRefused):
            gitlab_reader.read(git, update())
        with gitlab_stub(git, hook=lambda *_: httpx.Response(503, text='private-fragment')):
            with self.assertRaises(ToolRefused) as rejected:
                gitlab_reader.read(git, update())
        self.assertNotIn('private-fragment', str(rejected.exception))

    def test_refusal_prevents_exact_repeat_but_not_other_granted_calls(self):
        turn, client = protocol.tools(), Mock(sent=1)
        turn.invoke.side_effect = [ToolRefused('目标不明确'), dict(ok=True)]
        args = dict(subscriptionId='a', key='one')
        calls = [('a', 'sample', args), ('b', 'sample', dict(key='one', subscriptionId='a')),
                 ('c', 'sample', dict(subscriptionId='b'))]
        client.ask.side_effect = [(dict(role='assistant'), calls), (dict(content='核对完成'), [])]
        model_protocol.converse(client, protocol.PROMPT, turn)
        results = [json.loads(m['content']) for m in client.ask.call_args.args[0] if m['role'] == 'tool']
        self.assertEqual(results[0], results[1])
        self.assertFalse(results[0]['retryable'])
        self.assertEqual(results[2], dict(ok=True))
        self.assertEqual(turn.invoke.call_args_list, [call('sample', args), call('sample', dict(subscriptionId='b'))])
        for exc in (ValueError('未知错误'), PermissionError('已撤权')):
            turn.invoke.side_effect = exc
            client.ask.side_effect = [(dict(role='assistant'), calls)]
            with self.assertRaises(ConnectionIssue):
                model_protocol.converse(client, protocol.PROMPT, turn)

    def test_api_rejected_read_and_write_do_not_block_next_job_but_lost_write_receipt_does(self):
        # 复用真实本机 Chat Completions 工作台，禁用 CLI。工具失败必须在两份审计里保留。
        fixture = api.ApiOnlyBusiness()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        app, model = fixture.app, fixture.model
        cfg, git = app.config, source('pipelines')

        def step(prompt, count, messages):
            kind = prompt['event']['type']
            if not count:
                return 'get_event_definition', dict(type=kind)
            if kind == 'gitlab.pipeline':
                if count == 1:
                    return READ, {}
                result = json.loads(messages[-1]['content'])
                if count == 2 and 'receipt' in result:
                    return UPDATE, dict(receipt=result['receipt'], title='失败', body='请核对。', state='attention')

        model.next_call = step
        app.finish(app.submit('test-queue-read', '准备工作台'))
        with gitlab_stub(git):
            doc = cfg.read()
            doc['sources'].append(git)
            base = cfg.save(doc)
            _, card = workflows.open_card(cfg, base, dict(workflow='pipeline', mode='workflow',
                                                           baseRevision=base['revision']))
            stamp = next(w['stamp'] for w in card['workflows'] if w['id'] == 'pipeline')
            plan, _ = workflows.compile_card(cfg, base, dict(workflow='pipeline', stamp=stamp,
                                                              answers=dict(project=git['id'], branch='main')))
            app.runtime.apply(cfg.save(plan))

        def fire(key, status='completed'):
            now = datetime.now(timezone.utc)
            event = adapters.make_event(git, 'gitlab.pipeline', key, now.isoformat(), now, update()['data'])
            cfg.journal.route(cfg.read(), event, app.runtime.event_handler)
            row = app.finish(event.id, status)
            name = READ if key in ('tag', 'edited') else UPDATE
            self.assertEqual([s['status'] for s in row['timeline'] if s.get('tool') == name], ['failed'])
            with cfg.journal.db() as db:
                states = db.execute('SELECT state FROM attempts WHERE id=? AND name=?', (event.id, name))
                self.assertEqual([r[0] for r in states], ['failed'])
            self.assertEqual(bool(app.chat.snapshot()['blockedJob']), status == 'uncertain')
            if status == 'completed':
                self.assertIn('error', model.results[-1])
                self.assertFalse(model.results[-1]['retryable'])
                self.assertEqual(cfg.mailbox.listing()['total'], 0)

        def tag(request, data):
            data['tag'] = True

        with gitlab_stub(git, hook=tag) as calls:
            fire('tag')
            self.assertEqual(len(calls), 1)

        def edit(request, data):
            if request.url.path.endswith('/jobs'):
                current = cfg.read()
                current['sources'].append(dict(id='extra', name='手动入口', kind='manual', config={}))
                cfg.save(current)

        with gitlab_stub(git, hook=edit) as calls:
            fire('edited')
            self.assertEqual(len(calls), 2)

        def changed(request, data):
            if len(calls) == 4:  # 元数据、失败任务、元数据，随后是写入前的核对。
                data['status'] = 'success'

        with gitlab_stub(git, hook=changed) as calls:
            fire('stale')
            self.assertEqual(len(calls), 4)

        write = threads.write

        def lose_receipt(*args, **kwargs):
            write(*args, **kwargs)
            raise ValueError('合成的写入后异常')

        with gitlab_stub(git), patch.object(threads, 'write', lose_receipt):
            fire('lost-receipt', 'uncertain')
            self.assertEqual(cfg.mailbox.listing()['total'], 1)
