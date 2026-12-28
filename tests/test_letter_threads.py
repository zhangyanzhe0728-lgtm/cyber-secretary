"""隔离的站内信、回执路由与版本事务。使用与随附模板不同的示例。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from events.routing import Journal
from inbox import api, threads
from inbox.service import Mailbox


class LetterThreads(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        journal = Journal(Path(tmp.name) / 'journal.sqlite3')
        self.doc = dict(revision=1, subscriptions=[dict(
            id='reply', enabled=True, delivery='internal',
            match={'sourceId': 'inbox', 'type': 'inbox.responded', 'data.purpose': 'check'})])
        journal.remember(self.doc)
        self.config = SimpleNamespace(path=Path(tmp.name) / 'config.json', journal=journal,
                                      inbox_source_id='inbox', read=lambda: self.doc)
        self.box = Mailbox(self.config)
        self.box.notify = Mock()
        self.events = []

    def write(self, key='one', *, event=None, **kw):
        args = dict(subscription='inventory', source='物品清单', purpose='check', case_key='shelf',
                    origin=event['id'] if event else key, request_key=key, title='教室设备',
                    state='attention', expected='', body='三把椅子', resource_version='a', event=event)
        return threads.write(self.box, **(args | kw))

    def versioned(self, *args, **kw):
        return self.write(*args, confirm_label='确认无误', **kw)

    def read(self, event=None):
        return threads.read(self.box, 'inventory', 'check', 'shelf', event=event)

    def submit(self, receipt, key='reply', **args):
        return self.box.submit(dict(id=receipt['messageId'], version=receipt['version'], requestKey=key, **args),
                               self.events.append)

    def test_external_status_requires_version_and_cannot_be_acked_or_replied_to(self):
        self.assertIsNone(self.read())
        first = self.write()
        ident = first['messageId']
        self.assertEqual(self.box.detail(ident)['choices'], [])
        with self.assertRaises(ValueError):
            self.box.detail(ident, acknowledge=True)
        with self.assertRaises(ValueError):
            self.submit(first, text='结束')
        with self.assertRaises(ValueError):
            self.write('two', state='done')
        with self.assertRaises(PermissionError):
            self.versioned('two', expected=first['version'])
        self.assertFalse(self.events)
        working = self.write('two', expected=first['version'], state='working', body='缺少清单')
        self.assertTrue(self.read()['needsInfo'])
        with self.assertRaises(ValueError):
            self.write('three', expected=first['version'], state='done')
        done = self.write('three', expected=working['version'], state='done', resource_version='b', body='已齐全')
        self.assertEqual(self.box.listing()['pending'], 0)
        self.assertEqual(self.read()['state'], 'done')
        self.assertEqual(self.read()['resourceVersion'], 'b')
        self.assertEqual(self.read()['latestEventId'], 'three')
        reopened = self.write('four', expected=done['version'], state='attention', body='少一把')
        self.assertEqual(reopened['messageId'], ident)
        self.assertEqual(self.box.listing()['total'], 1)
        self.assertEqual(self.box.listing()['pending'], 0)
        self.assertEqual(self.box.listing()['items'][0]['section'], 'following')
        self.assertEqual(self.box.listing()['items'][0]['state'], 'attention')
        self.assertEqual(self.box.detail(ident)['body'], '少一把')
        self.assertEqual(self.read()['originEventId'], 'one')
        self.assertEqual(self.read()['latestEventId'], 'four')
        self.assertEqual(self.read()['resourceVersion'], 'a')
        self.assertEqual(self.box.links('two'), self.box.links('four'))
        self.assertEqual(self.box.notify.call_count, 4)

    def test_retries_after_restart_return_original_receipt_and_no_duplicate_progress(self):
        first = self.write()
        second = self.write('two', expected=first['version'], body='四把椅子')
        self.box = Mailbox(self.config)
        self.box.notify = Mock()
        self.assertEqual(self.write(), dict(first, status='existing'))
        self.assertEqual(self.write('two', expected=first['version'], body='四把椅子'),
                         dict(second, status='existing'))
        for different in (dict(body='五把椅子'), dict(case_key='other'), dict(origin='other')):
            with self.assertRaises(ValueError):
                self.write(**different)
        self.box.notify.assert_not_called()
        self.assertEqual(self.read()['version'], second['version'])
        self.assertEqual(self.read()['body'], '四把椅子')

    def test_only_explicit_current_choice_closes_and_cannot_replace_what_was_confirmed(self):
        with self.assertRaises(PermissionError):
            self.versioned(state='done')
        first = self.versioned()
        ident = first['messageId']
        self.assertTrue(self.box.detail(ident)['canConfirm'])
        for invalid in [dict(), dict(choice='其他'), dict(choice='确认无误', text='还有修改'),
                        dict(action='confirm', draftId='other')]:
            with self.assertRaises(ValueError):
                self.submit(first, **invalid)
        with self.assertRaises(ValueError):
            self.box.submit(dict(id=ident, choice='确认无误', requestKey='no-version'), self.events.append)
        reply = self.submit(first, text='确认无误')
        self.assertEqual(reply, self.submit(first, text='确认无误'))
        self.assertEqual(len(self.events), 1)
        event = asdict(self.events[0])
        with self.assertRaises(PermissionError):
            self.versioned('two', expected=first['version'], state='done', event=event)
        # 服务端不根据文字判断是否确认，原信的显式选择和版本才是凭据。
        next_version = self.versioned('two', expected=first['version'], event=event,
                                      body='四把椅子', resource_version='b')
        self.assertEqual(self.read(event)['latestEventId'], event['id'])
        self.assertEqual(self.read()['history'][0]['feedback'], '确认无误')
        with self.assertRaises(ValueError):
            self.submit(first, 'stale', choice='确认无误')
        with self.assertRaises(PermissionError):
            self.versioned('three', expected=next_version['version'], state='done', event=event)
        self.submit(next_version, 'confirm', choice='确认无误')
        confirmation = asdict(self.events[-1])
        with self.assertRaises(PermissionError):
            self.read(event)
        self.assertEqual(self.read(confirmation)['state'], 'submitted')
        with self.assertRaises(PermissionError):
            self.versioned('three', expected=next_version['version'], state='attention', event=confirmation)
        third = dict(expected=next_version['version'], state='done', event=confirmation,
                     title='不可替换', body='清点结束', resource_version='c')
        done = self.versioned('three', **third)
        self.assertEqual(self.read(confirmation)['version'], done['version'])
        self.assertEqual(self.versioned('three', **third), dict(done, status='existing'))
        result = self.box.detail(ident)
        self.assertEqual(result['title'], '教室设备')
        self.assertEqual(result['body'], '四把椅子')
        self.assertEqual(result['result'], '清点结束')
        self.assertEqual(self.read()['resourceVersion'], 'b')
        self.assertEqual(result['state'], 'done')
        self.assertEqual(len(result['posts']), 2)
        self.assertFalse(result['canConfirm'])
        with self.assertRaises(ValueError):
            self.submit(done, 'after', text='继续')
        with self.assertRaises(PermissionError):
            self.versioned('four', expected=done['version'], event=confirmation)
        self.assertEqual(self.box.notify.call_count, 3)

    def test_question_suppresses_confirmation_until_next_version(self):
        first = self.versioned()
        self.submit(first, text='还缺一个物品')
        question = self.versioned('ask', expected=first['version'], body='还缺什么？', state='working',
                                  event=asdict(self.events[-1]))
        info = self.box.detail(first['messageId'])
        self.assertEqual(info['choices'], [])
        self.assertFalse(info['canConfirm'])
        with self.assertRaises(ValueError):
            self.submit(question, 'premature', choice='确认无误')
        self.submit(question, 'answer', text='凳子')
        event = asdict(self.events[-1])
        self.assertTrue(self.read(event)['needsInfo'])
        self.assertEqual(self.read(event)['history'][0]['body'], '三把椅子')
        self.versioned('updated', expected=question['version'], event=event, body='三把椅子和一张凳子')
        self.assertTrue(self.box.detail(first['messageId'])['canConfirm'])

    def test_questions_keep_last_full_version_available_but_limit_older_history(self):
        first = self.versioned()
        self.submit(first, text='先按类别整理')
        body, feedback = '桌椅清单' * 1000, '逐项复查' * 500
        current = self.versioned('second', expected=first['version'], body=body, event=asdict(self.events[-1]))
        for i in range(8):
            self.submit(current, f'answer-{i}', text=feedback if not i else str(i))
            current = self.versioned(f'ask-{i}', expected=current['version'], body='补充哪一项？',
                                     state='working', event=asdict(self.events[-1]))
        history = self.read()['history']
        self.assertEqual([p['sequence'] for p in history], [1, 2, 6, 7, 8, 9])
        self.assertEqual(history[1]['body'], body)
        self.assertEqual(history[1]['feedback'], feedback)
        self.assertFalse(history[1]['truncated'])

    def test_ordinary_mail_and_feedback_cannot_update_versioned_cases(self):
        first = self.versioned()
        self.submit(first, choice='确认无误')
        event = asdict(self.events[-1])
        with self.assertRaises(PermissionError):
            self.box.follow_up('reply', event, dict(requestKey='reply-action', body='替换', state='done'))
        ordinary = dict(kind='action', requestKey='ordinary', caseKey='shelf', purpose='check',
                        title='普通待办', body='内容')
        with self.assertRaises(PermissionError):
            self.box.send('inventory', 'origin', '清单', ordinary)
        sent = self.box.send('inventory', 'origin', '清单', dict(ordinary, caseKey='other'))
        with self.assertRaises(PermissionError):
            self.write('conflict', case_key='other')
        with self.assertRaises(ValueError):
            self.submit(dict(sent, version=first['version']), 'extra', text='不支持')
        self.box.submit(dict(id=sent['messageId'], requestKey='reply2', text='旧回执照常'),
                        self.events.append)
        with self.assertRaises(PermissionError):
            self.read(asdict(self.events[-1]))
        self.assertEqual(self.read()['state'], 'submitted')

    def test_another_letter_forged_response_and_superseded_delivery_rejected(self):
        first = self.versioned()
        other = self.versioned('other', case_key='else')
        self.submit(first, text='补充信息')
        old = asdict(self.events[-1])
        self.submit(other, 'reply2', choice='确认无误')
        another = asdict(self.events[-1])
        for event in [another, dict(old, data=dict(old['data'], choice='确认无误', text='')),
                      dict(old, data=dict(old['data'], title='替换标题')),
                      dict(old, id=another['id']), dict(old, sourceId='manual'), dict(id=old['id'], data={})]:
            with self.assertRaises(PermissionError):
                self.read(event)
            with self.assertRaises(PermissionError):
                self.versioned('attempt', event=event, expected=first['version'], state='done')
        self.box.redeliver(dict(id=first['messageId'], responseId=old['data']['responseId'],
                                requestKey='redeliver'), self.events.append, unhandled=lambda _: True)
        new = asdict(self.events[-1])
        self.assertNotEqual(new['id'], old['id'])
        self.assertEqual(new['data'], old['data'])
        with self.assertRaises(ValueError):
            self.box.redeliver(dict(id=first['messageId'], responseId=old['data']['responseId'],
                                    eventId=old['id'], requestKey='stale-attempt'), self.events.append,
                               unhandled=lambda _: True)
        with self.assertRaises(PermissionError):
            self.read(old)
        self.versioned('recovered', event=new, expected=first['version'])

    def test_unmatched_confirmation_survives_restart_and_needs_explicit_redelivery(self):
        enabled = self.doc
        self.doc = dict(revision=2, subscriptions=[])
        self.config.journal.remember(self.doc)
        first = self.versioned()
        ack = self.submit(first, choice='确认无误')
        self.assertEqual(ack['delivery'], 'unmatched')
        self.doc = dict(enabled, revision=3)
        self.config.journal.remember(self.doc)
        self.box = Mailbox(self.config)
        self.box.recover(self.events.append)
        self.assertFalse(self.events)
        self.assertEqual(self.read()['state'], 'submitted')
        with self.assertRaises(ValueError):
            self.submit(first, 'other', choice='确认无误')
        request = dict(id=first['messageId'], responseId=ack['responseId'], requestKey='once')
        retry = self.box.redeliver(request, self.events.append)
        self.assertEqual(self.box.redeliver(request, self.events.append), retry)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(retry['responseId'], ack['responseId'])
        self.assertNotEqual(retry['eventId'], ack['eventId'])
        event = asdict(self.events[-1])
        self.versioned('finish', event=event, expected=first['version'], state='done')
        with self.assertRaises(ValueError):
            self.box.redeliver(dict(request, requestKey='twice'), self.events.append, unhandled=lambda _: True)
        self.assertEqual(self.read()['state'], 'done')

    def test_explicit_skip_allows_only_latest_unhandled_reply_to_be_reissued(self):
        from sessions.codebuddy import CodeBuddy
        from sessions.codex import CodexCLI
        from sessions.conversations import Conversations
        from sessions.model_api import ToolModel

        # 使用三种真实的持久队列与核实入口。禁止启动工作线程和外部助手。
        self.config.mailbox = self.box
        self.doc['automationProvider'] = 'codex'
        model = ToolModel(None, 'modeltest', SimpleNamespace(name='示例', model='test'))
        hub = Conversations(self.config, [CodexCLI(), CodeBuddy(), model])
        self.addCleanup(hub.close)

        def call(action, **kw):
            return api.handle(self.config, hub.primary, dict(action=action, **kw))

        for provider, session in hub.sessions.items():
            with self.subTest(provider=provider):
                self.doc = dict(self.doc, revision=self.doc['revision']+1, automationProvider=provider)
                self.config.journal.remember(self.doc)
                current = self.versioned(provider, case_key=provider)
                ident = current['messageId']
                for state, content in [('attention', dict(text='再核对')), ('done', dict(choice='确认无误'))]:
                    key = f'{provider}-{state}'
                    ack = call('respond', response=dict(id=ident, version=current['version'], requestKey=key, **content))
                    event_id = ack['eventId']
                    self.assertIs(hub.for_job(event_id), session)
                    retry = dict(id=ident, responseId=ack['responseId'], eventId=event_id, requestKey='retry-'+key)
                    for status in ('pending', 'running', 'uncertain'):
                        with session.db() as db:
                            db.execute("UPDATE jobs SET status=?,turn_id='turn' WHERE id=?", (status, event_id))
                        row = call('view', id=ident)['replies'][-1]
                        self.assertEqual(row['processing'], status)
                        self.assertFalse(row['canRetry'])
                        with self.assertRaises(ValueError):
                            call('redeliver', **retry)
                    # 任务已经入库但投递回报丢失，也不能在核实前绕过原助手。
                    with self.config.journal.db() as db:
                        db.execute("UPDATE inbox SET state='failed' WHERE id=?", (event_id,))
                    with self.assertRaises(ValueError):
                        call('redeliver', **retry)
                    with self.config.journal.db() as db:
                        db.execute("UPDATE inbox SET state='queued' WHERE id=?", (event_id,))
                    if session is hub.primary:
                        session.resolve_job(event_id, 'skip')
                    else:
                        session.resolve_job(event_id, 'skip', 'turn', 'uncertain')
                    self.box.recover(hub.primary.enqueue)
                    replies = call('view', id=ident)['replies']
                    self.assertEqual(replies[-1]['processing'], 'skipped')
                    self.assertEqual(replies[-1]['attempts'], 1)
                    self.assertTrue(replies[-1]['canRetry'])
                    retry['attempt'] = replies[-1]['attempt']
                    if len(replies) > 1:
                        self.assertFalse(replies[0]['canRetry'])
                        with self.assertRaises(ValueError):
                            call('redeliver', **dict(retry, responseId=replies[0]['id']))
                    if state == 'attention':
                        # 队列已收件，但本地尚未持久化投递回执时也只能明确重投一次。
                        with self.box.db(True) as db:
                            db.execute("UPDATE outbox SET state='saved' WHERE id=?", (event_id,))
                    sent = call('redeliver', **retry)
                    self.assertNotEqual(sent['eventId'], event_id)
                    self.assertEqual(sent['responseId'], ack['responseId'])
                    self.assertEqual(call('redeliver', **retry), sent)
                    self.assertFalse(call('view', id=ident)['replies'][-1]['canRetry'])
                    with session.db() as db:
                        event = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (sent['eventId'],)).fetchone()[0])
                        db.execute("UPDATE jobs SET status='completed' WHERE id=?", (sent['eventId'],))
                    current = self.versioned('write-'+key, case_key=provider, expected=current['version'],
                                             event=event, state=state, title='核实后', body='四把椅子')
                    self.assertFalse(call('view', id=ident)['replies'][-1]['canRetry'])
                    with self.assertRaises(ValueError):
                        call('redeliver', **dict(retry, eventId=sent['eventId'], requestKey='stale-'+key))

    def test_expired_delivery_cannot_be_reissued_even_if_mailbox_still_says_queued(self):
        first = self.versioned()
        ack = self.submit(first, choice='确认无误')
        with self.config.journal.db() as db:
            db.execute("UPDATE inbox SET state='expired' WHERE id=?", (ack['eventId'],))
        with self.assertRaises(ValueError):
            self.box.redeliver(dict(id=first['messageId'], responseId=ack['responseId'], requestKey='retry'),
                               self.events.append, unhandled=lambda _: True)
        self.assertEqual(len(self.events), 1)

    def test_recover_uses_title_from_replied_version_after_interrupted_publication(self):
        first = self.versioned()
        route = self.config.journal.route

        def crash(*args):
            route(*args)
            raise SystemExit('已入队，站内信尚未收到投递结果')

        with patch.object(self.config.journal, 'route', crash), self.assertRaises(SystemExit):
            self.submit(first, text='调整标题')
        event = asdict(self.events[0])
        self.versioned('new', event=event, expected=first['version'], title='新的标题')
        self.box = Mailbox(self.config)
        self.box.recover(self.events.append)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.read(event)['title'], '新的标题')
        info = self.box.detail(first['messageId'])
        self.assertEqual(info['title'], '新的标题')
        self.assertEqual(info['replies'][0]['delivery'], 'queued')
        self.assertEqual(info['replies'][0]['eventId'], event['id'])
        self.assertEqual(info['replies'][0]['attempts'], 1)

    def test_concurrent_writers_and_competing_receipts_commit_only_once(self):
        first = self.write()
        def append(i):
            try:
                return self.write(str(i), expected=first['version'])
            except ValueError:
                return None
        other = self.versioned('alt', case_key='alt')
        def submit(i):
            try:
                return self.submit(other, str(i), choice='确认无误') if i else self.submit(other, '0', text='补充')
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(bool(x) for x in pool.map(append, range(4))), 1)
            self.assertEqual(sum(bool(x) for x in pool.map(submit, range(4))), 1)
        self.assertEqual(self.read()['sequence'], 2)
        self.assertEqual(len(self.events), 1)

    def test_model_context_bounded_without_losing_history_or_event_links(self):
        first = self.write(body='物品' * 2000)
        old = first
        for i in range(25):
            old = self.write(str(i), expected=old['version'], body='清点记录' + str(i))
        info = self.read()
        self.assertEqual(len(info['history']), 5)
        self.assertTrue(info['history'][0]['truncated'])
        self.assertEqual(info['history'][-1]['body'], '清点记录23')
        self.assertEqual(self.box.links('0'), self.box.links('one'))
        self.assertEqual(self.box.detail(first['messageId'])['posts'][0]['body'], '物品' * 2000)
        self.assertEqual(self.box.listing()['items'][0]['preview'], '清点记录24')
        self.assertIsNone(threads.read(self.box, 'other', 'check', 'shelf'))
        self.assertIsNone(threads.read(self.box, 'inventory', 'other', 'shelf'))
