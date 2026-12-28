"""待办只读投影。真实配置与队列，临时档案，三种助手均不启动外部进程。"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from configuration import ConfigStore
from events.routing import Journal
from inbox import threads
from inbox.storage import stamp
from integrations.dingtalk_messages import DingTalkMessages
from sessions.agents import AgentTasks
from sessions.codex import CodexCLI
from sessions.conversations import Conversations
from sessions.codebuddy import CodeBuddy
from sessions.model_api import ToolModel
from web.server import original_resolution, respond
from web.workspace import workspace


API = 'api_' + 'a' * 24


class Attention(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.cfg = ConfigStore(root/'config.json')
        with patch('sessions.codex.codex_command', return_value=['fixture']):
            self.hub = Conversations(self.cfg, [
                CodexCLI(), CodeBuddy(), ToolModel(None, API, SimpleNamespace(name='示例', model='fixture'))])
        self.addCleanup(self.hub.close)
        self.agents = AgentTasks(self.cfg, root)
        self.agents.secretary = self.hub.primary
        self.box = self.cfg.mailbox

    def call(self, action, **args):
        return workspace(dict(op='inbox', action=action, **args), self.cfg, self.hub.primary, self.agents, None)

    def items(self, pending, unread=0):
        data = self.call('list')
        rows = data.pop('items')
        self.assertEqual(self.call('counts'), data)
        self.assertEqual(data['total'], len(rows))
        self.assertEqual(data['unread'], unread)
        self.assertEqual(data['pending'], pending)
        self.assertEqual(sum(m['section']=='mine' for m in rows), pending)
        self.assertEqual(len({m['id'] for m in rows}), len(rows))
        return rows

    def send(self, key, kind='action'):
        args = dict(kind=kind, purpose='test', caseKey=key, title='请核对', body='合成内容', requestKey=key)
        return self.box.send('inventory', key, '测试', args)['messageId']

    def thread(self, key, *, previous=None, event=None, label='确认', state='attention'):
        return threads.write(self.box, 'inventory', event['id'] if event else key, '示例',
                             purpose='test', case_key=key, request_key=key + str(previous), title='请核对',
                             body='合成内容', confirm_label=label, state=state,
                             expected=previous['version'] if previous else '', event=event)

    def routing(self, provider):
        doc = self.cfg.read()
        doc['automationProvider'] = provider
        if not any(sub['id']=='reply' for sub in doc['subscriptions']):
            doc['subscriptions'].append(dict(id='reply', name='核对反馈', enabled=True, delivery='internal',
                match={'sourceId': self.cfg.inbox_source_id, 'type': 'inbox.responded', 'data.purpose': 'test'},
                tools=[], rules=[]))
        self.cfg.save(doc)

    def job(self, provider, key, status, kind='manual.request'):
        with self.hub.sessions[provider].db() as db:
            db.execute("""INSERT INTO jobs(id,status,created_at,turn_id,event) VALUES (?,?,?,?,?)""",
                       (key, status, stamp(), 'turn-'+key, json.dumps(dict(type=kind, data={'text':'PRIVATE'}))))

    def test_old_mail_read_and_acknowledgment_are_independent_of_pending(self):
        old = self.send('old')
        notice = self.send('note', 'notice')
        follow = self.thread('follow', label='')['messageId']
        draft = self.thread('draft', state='working')['messageId']
        rows = self.items(2, 4)
        self.assertEqual({m['id']:m['reason'] for m in rows},
                         {old:'reply', notice:'notice', follow:'tracking', draft:'supplement'})
        for row in rows:
            self.call('open', id=row['id'])
        self.items(2)
        self.assertEqual(self.call('acknowledge', id=notice)['reason'], 'acknowledged')
        with self.box.db(True) as db:
            db.execute("UPDATE letters SET expires='2000-01-01' WHERE id=?", (old,))
        self.assertEqual(next(m for m in self.items(1) if m['id']==old)['reason'], 'expired')
        self.job('codex', 'note', 'running')
        self.assertEqual(len(self.items(1)), 4)

    def test_version_and_delivery_stay_with_original_assistant(self):
        for provider, session in self.hub.sessions.items():
            with self.subTest(provider=provider):
                self.routing(provider)
                current = self.thread(provider)
                ident = current['messageId']
                for number, content in enumerate((dict(text='请补充地点'), dict(choice='确认'))):
                    self.items(1, 1)
                    request = dict(id=ident, version=current['version'], requestKey=provider+str(number), **content)
                    reply = self.call('respond', response=request)
                    self.assertEqual(reply, self.call('respond', response=request))
                    event_id = reply['eventId']
                    self.assertIs(self.hub.for_job(event_id), session)
                    self.assertEqual(self.items(0)[0]['section'], 'following')
                    with session.db() as db:
                        event = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (event_id,)).fetchone()[0])
                        db.execute("UPDATE jobs SET status='running' WHERE id=?", (event_id,))
                    self.assertEqual(len(self.items(0)), list(self.hub.sessions).index(provider)+1)
                    current = self.thread(provider, previous=current, event=event, state='done' if number else 'attention')
                    with self.assertRaises(ValueError):
                        self.call('respond', response=dict(request, requestKey='outdated'))
                    self.items(0 if number else 1, 1)
                    with session.db() as db:
                        db.execute("UPDATE jobs SET status='completed' WHERE id=?", (event_id,))
                self.assertEqual(self.call('open', id=ident)['section'], 'closed')
                self.items(0)

    def test_same_request_keys_in_three_sessions_are_independent_and_read_only(self):
        for provider, session in self.hub.sessions.items():
            self.job(provider, provider, 'running')
            for i, method in enumerate(('workspace/toolApproval', 'item/tool/requestUserInput')):
                session.requests['PRIVATE-KEY-'+str(i)] = dict(method=method, params={'text':'PRIVATE'})
        with patch.object(self.cfg, 'read', side_effect=AssertionError('不应恢复配置')), \
             patch.object(self.hub.primary, 'snapshot', side_effect=AssertionError('不应读取原会话')):
            rows = self.items(6)
        self.assertNotIn('PRIVATE', json.dumps(rows))
        self.assertEqual({row['target']['provider'] for row in rows}, set(self.hub.sessions))
        self.assertEqual({row['reason'] for row in rows}, {'authorize','answer'})
        selection = self.hub.selection
        self.hub.primary.requests.clear()
        follow = self.items(4)[-1]
        self.assertEqual((follow['section'], follow['target']['provider']), ('following','codex'))
        self.assertEqual(selection, self.hub.selection)
        self.assertEqual(self.box.listing()['total'], 0)

    def test_approval_reserves_only_this_request_and_releases_config_before_native_io(self):
        session = self.hub.primary
        session.thread_id, session.turn_id = 'thread', 'active'
        pending = dict(id=1,method='mcpServer/elicitation/request',params=dict(
            threadId='thread',turnId='active',serverName='secretary_events',mode='form',
            _meta=dict(codex_approval_kind='mcp_tool_call',tool_name='send_inbox_message'),
            requestedSchema=dict(type='object',properties={})))
        session.requests['only'] = pending
        answer = dict(id='only',response=dict(threadId='thread',turnId='active',tool='send_inbox_message',decision='accept'))
        def read_lock():
            if not self.cfg.lock.acquire(blocking=False):
                return False
            self.cfg.lock.release()
            return True
        with ThreadPoolExecutor(1) as pool:
            def validate(*_):
                self.assertFalse(pool.submit(read_lock).result(timeout=2))
                self.assertIs(session.requests['only'], pending)
                return True
            def transfer(_):
                self.assertNotIn('only', session.requests)
                self.assertTrue(pool.submit(read_lock).result(timeout=2))
                raise BrokenPipeError()
            with patch('web.server.approval_current', side_effect=validate), patch.object(session,'send',side_effect=transfer):
                with self.assertRaises(BrokenPipeError):
                    respond(self.cfg, session, answer)
                self.assertIs(session.requests['only'], pending)
            with patch('web.server.approval_current',return_value=False), patch.object(session,'send') as send:
                with self.assertRaises(PermissionError):
                    respond(self.cfg, session, answer)
                send.assert_not_called()
                self.assertIs(session.requests['only'], pending)

    def test_unknown_receipt_in_any_part_blocks_retry_and_keeps_single_item(self):
        self.routing(API)
        current = self.thread('version')
        ident = current['messageId']
        reply = self.call('respond', response=dict(id=ident, version=current['version'], text='修改', requestKey='r'))
        key = reply['eventId']
        with self.hub.sessions[API].db() as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id=?", (key,))
        item, = self.items(1)
        self.assertEqual((item['id'], item['target']['provider']), (ident, API))
        self.cfg.journal.receipt(key, 1, {'status':'unknown'})
        self.cfg.journal.receipt(key, 2, {'status':'failed'})
        with self.hub.sessions[API].db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (key,))
        self.assertEqual(self.items(1)[0]['reason'], 'receipt')
        self.assertFalse(self.call('view', id=ident)['replies'][-1]['canRetry'])
        with self.assertRaisesRegex(ValueError, '交付结果'):
            self.call('redeliver', id=ident, responseId=reply['responseId'], eventId=key, requestKey='retry')
        self.assertEqual(self.call('view', id=ident)['replies'][-1]['attempts'], 1)

    def test_new_delivery_and_new_version_retire_the_original_failed_job(self):
        for pending, (provider, session) in enumerate(self.hub.sessions.items()):
            self.routing(provider)
            self.hub.select(provider)
            current = self.thread(provider)
            ident = current['messageId']
            reply = self.call('respond', response=dict(id=ident, version=current['version'],
                              text='修改', requestKey=provider))
            first = reply['eventId']
            with session.db() as db:
                db.execute("UPDATE jobs SET status='failed' WHERE id=?", (first,))
            def reason(count, unread=0):
                return next(m['reason'] for m in self.items(count+pending, unread) if m['id']==ident)
            self.assertEqual(reason(1), 'failed')
            request = dict(action='retry', id=first, selection=self.hub.selection)
            guard = original_resolution(self.cfg, self.hub, session, request)
            redelivery = dict(id=ident, responseId=reply['responseId'], eventId=first, requestKey='again-'+provider)
            old_attempt = self.call('view', id=ident)['replies'][-1]['attempt']
            with session.db() as db:
                db.execute("UPDATE jobs SET queue_version=queue_version+1 WHERE id=?", (first,))
            for stale in ({}, dict(attempt=old_attempt)):
                with self.assertRaisesRegex(ValueError, '更新处理结果'):
                    self.call('redeliver', **redelivery, **stale)
            redelivery['attempt'] = self.call('view', id=ident)['replies'][-1]['attempt']
            newer = self.call('redeliver', **redelivery)['eventId']
            self.assertEqual(self.call('redeliver', **redelivery)['eventId'], newer)
            self.assertEqual(reason(0), 'submitted')
            with self.assertRaisesRegex(ValueError, '重新投递'), guard:
                self.fail('旧回执不应进入队列更新')
            with session.db() as db:
                self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?',(first,)).fetchone()[0], 'failed')
                event = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (newer,)).fetchone()[0])
                db.execute("UPDATE jobs SET status='running' WHERE id=?", (newer,))
            self.thread(provider, previous=current, event=event)
            self.assertEqual(reason(1, 1), 'confirm')
            with self.assertRaisesRegex(ValueError, '已处理'), self.box.guard_retry(newer):
                self.fail('新版本不能重试旧稿')
            with session.db() as db:
                db.execute("UPDATE jobs SET status='completed' WHERE id=?", (newer,))
            self.call('open', id=ident)
            self.assertEqual(reason(1), 'confirm')

    def test_archived_result_keeps_exact_reply_action(self):
        self.routing('codex')
        current = self.thread('original')
        ident = current['messageId']
        reply = self.call('respond', response=dict(id=ident, version=current['version'], text='改', requestKey='r'))
        with self.hub.primary.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (reply['eventId'],))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('historyStart','2')")
        row, = self.items(1)
        self.assertEqual(row['reason'], 'check-result')
        self.assertNotIn('target', row)
        self.assertTrue(self.call('view', id=ident)['replies'][-1]['canRetry'])

    def test_unknown_delivery_keeps_original_blocking_turn_and_receipt(self):
        self.job('codex','unclear','uncertain')
        with self.cfg.journal.db() as db:
            db.execute("""INSERT INTO inbox(id,source,type,received,state,trace,matches,revision)
                          VALUES ('unclear','fixture','manual.request',?,'queued','[]','[]',1)""", (stamp(),))
        self.cfg.journal.receipt('unclear', '01', {'status':'unknown','requestKey':'01','notice':'PRIVATE'})
        self.cfg.journal.receipt('unclear', '1', {'status':'sent','requestKey':'1'})
        self.cfg.journal.receipt('unclear', 1, {'status':'sent'})
        row, = self.items(1)
        self.assertEqual((row['reason'], row['target']['kind'], row['target']['status']),
                         ('receipt','job','uncertain'))
        with self.cfg.journal.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM receipts').fetchone()[0], 3)
            db.execute('UPDATE inbox SET created=unixepoch()-91*86400')
        for _ in range(2):
            journal = Journal(self.cfg.journal.path)
            with self.assertRaisesRegex(ValueError, '交付结果'):
                journal.check_delivery('unclear')
            with journal.db() as db:
                marker, = db.execute('SELECT detail FROM receipts').fetchall()
                self.assertEqual(json.loads(marker[0]), dict(status='unknown', historical=True))
            self.assertEqual(self.items(1)[0]['reason'], 'receipt')

    def test_checked_receipt_is_versioned_and_never_grants_resend_or_closes_a_turn(self):
        journal = self.cfg.journal
        self.job('codebuddy', 'reply-event', 'uncertain')
        with journal.db() as db:
            db.execute("""INSERT INTO inbox(id,source,type,received,state,trace,matches,revision,target)
                VALUES ('reply-event','fixture','manual.request',?,'queued','[]','[]',1,'chat/codebuddy')""", (stamp(),))
        def call(method, **args):
            return workspace(dict(op=method, id='reply-event', **args), self.cfg, self.hub.primary, self.agents, None)
        def view():
            return call('trace')['job']
        for i in range(1,5):
            key = 'reply-0'+str(i)
            journal.receipt('reply-event', key, dict(status='unknown' if i==4 else 'sent', requestKey=key))
        before = view()
        self.assertEqual([r['requestKey'] for r in before['receipts']], ['reply-01','reply-02','reply-03','reply-04'])
        self.assertEqual(before['receipts'][-1]['status'], 'unknown')
        journal.receipt('reply-event', 'next', dict(status='failed', requestKey='next'))
        with self.assertRaisesRegex(ValueError, '交付记录已更新'):
            call('acknowledgeDelivery', version=before['receiptVersion'])
        self.assertEqual(self.items(1)[0]['reason'], 'receipt')
        call('acknowledgeDelivery', version=view()['receiptVersion'])
        self.assertEqual(self.items(1)[0]['reason'], 'uncertain')
        journal.receipt('reply-event', 'reply-04', dict(status='unknown', requestKey='reply-04'))
        self.assertTrue(view()['receipts'][3]['reviewedAt'])
        self.assertIsNone(view()['receiptVersion'])
        self.assertTrue(view()['receipts'][-1]['reviewedAt'])
        with self.hub.sessions['codebuddy'].db() as db:
            db.execute("UPDATE jobs SET status='skipped'")
        self.items(0)
        with self.assertRaisesRegex(ValueError, '交付结果'):
            journal.check_delivery('reply-event')
        journal.receipt('reply-event', 'later', dict(status='rejected',requestKey='later'))
        self.assertEqual(self.items(1)[0]['reason'], 'receipt')
        call('acknowledgeDelivery', version=view()['receiptVersion'])
        with journal.db() as db:
            db.execute('UPDATE inbox SET created=unixepoch()-91*86400')
        Journal(journal.path)
        self.items(0)
        self.assertEqual(view()['receipts'][0]['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, '交付结果'):
            journal.check_delivery('reply-event')

    def test_checked_delivery_distinguishes_duplicate_lookup_and_real_failed_retry(self):
        journal = self.cfg.journal
        messenger = DingTalkMessages(self.cfg, self.cfg.path.parent)
        account = SimpleNamespace(profile='test')
        def check(key, sender, retry=False):
            args = dict(requestKey=key,content='合成',conversationId='target',messageId='m')
            result = messenger._deliver(account,args,'secretary',sender,'m',retry=retry)
            journal.receipt('dispatch', key, result)
            with journal.db() as db:
                return journal.delivery_view(db, 'dispatch')[1]
        error = Mock(side_effect=OSError())
        journal.acknowledge_delivery('dispatch', check('one', error))
        self.assertIsNone(check('one', error))
        error.assert_called_once()
        failed = Mock(return_value=dict(deliveryStatus='failed'))
        version = check('two',failed)
        journal.acknowledge_delivery('dispatch', version)
        retried = check('two', failed, retry=True)
        self.assertTrue(retried)
        self.assertNotEqual(retried, version)
        self.assertEqual(failed.call_count, 2)

    def test_legacy_numeric_request_keys_keep_order_during_upgrade(self):
        journal = self.cfg.journal
        with journal.db() as db:
            db.executemany('INSERT INTO receipts VALUES (?,?,?)', [('old', k, json.dumps(dict(
                requestKey=k, status='unknown' if k=='01' else 'sent'))) for k in ('01','2','3')])
        journal.receipt('old','01',dict(status='unknown',requestKey='01',deduplicated=True))
        for i in (3,1,2):
            journal.receipt('parts', i, dict(status='sent', requestKey='origin:msg:'+str(i)))
        with journal.db() as db:
            self.assertEqual([r['requestKey'] for r in journal.delivery_view(db, 'old')[0]], ['01','2','3'])
            self.assertEqual([r['part'] for r in journal.delivery_view(db, 'parts')[0]], [1,2,3])

    def test_older_than_activity_page_and_past_archives(self):
        with self.cfg.journal.db() as db:
            db.executemany("""INSERT INTO inbox(id,source,type,received,state,trace,matches,revision)
                             VALUES (?,'fixture','manual.request',?,?,'[]','[]',1)""",
                           [(str(i), stamp(), ('held','failed','queued')[min(i,2)]) for i in range(509)])
        self.cfg.journal.receipt('2', 1, {'status':'unknown'})
        self.job('codex', 'archived', 'failed')
        with self.hub.primary.db() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('historyStart','2')")
        self.job('codex', 'blocked', 'uncertain')
        rows = self.items(4)
        self.assertEqual({m['reason'] for m in rows}, {'delivery-held','delivery-failed','receipt','uncertain'})
        detail = workspace(dict(op='trace', id='2'), self.cfg, self.hub.primary, self.agents, None)
        self.assertEqual(detail['event']['id'], '2')
        self.assertEqual(detail['job']['receipts'][0]['status'], 'unknown')

    def test_previous_setup_no_longer_actionable_after_revision_or_newer_owner_message(self):
        session = self.hub.sessions['codebuddy']
        self.job('codebuddy','one','completed','owner.message')
        with self.cfg.journal.db() as db:
            db.execute("""INSERT INTO setup_reviews(thread,event,id,revision,request,preview,expected,state)
                       VALUES (?,'one','PRIVATE',?,'{}','{"mode":"ask"}','{}','ready')""",
                       (session.thread_id, self.cfg.published_revision))
        self.assertEqual(self.items(1)[0]['reason'], 'question')
        with self.assertRaisesRegex(ValueError, '原助手'):
            workspace(dict(op='setupDecision', threadId=session.thread_id, id='PRIVATE',
                           assistantSelection=self.hub.selection, action='apply'), self.cfg, self.hub.primary, self.agents, None)
        self.cfg.save(self.cfg.read())
        self.items(0)
        with self.cfg.journal.db() as db:
            db.execute("UPDATE setup_reviews SET revision=?", (self.cfg.published_revision,))
        self.items(1)
        self.job('codebuddy','two','pending','owner.message')
        self.items(0)
        with self.cfg.journal.db() as db:
            self.assertEqual(db.execute('SELECT state FROM setup_reviews').fetchone()[0], 'ready')

    def test_task_summary_never_reopens_a_dormant_or_completed_task(self):
        with self.agents.db() as db:
            db.execute("""INSERT INTO tasks(id,tool_id,request_key,project,message,settings,tool_name,title,created_at)
                          VALUES ('child','tool','a','example','PRIVATE',?,'fixture','PRIVATE',?)""",
                       (json.dumps({'_provider':API}),stamp()))
        with patch.object(self.agents, 'session', side_effect=AssertionError('不应重启事项')):
            self.items(0)
            self.assertFalse((self.agents.directory/'child').exists())
            state = self.hub.sessions[API]
            self.agents.sessions['child'] = SimpleNamespace(
                lock=state.lock, db=state.db, task_cycle=1,
                requests={'PRIVATE-id':{'method':'workspace/toolApproval', 'params':{'text':'PRIVATE'}}})
            row, = self.items(1)
            self.assertEqual(row['target']['task'], 'child')
            self.assertEqual(row['target']['provider'], API)
            self.assertNotIn('PRIVATE', json.dumps(row))
            with self.agents.db() as db:
                db.execute("""INSERT INTO task_completions VALUES ('child',1,'{}')""")
            self.items(0)
            with self.agents.db() as db:
                db.execute("UPDATE tasks SET cycle=2 WHERE id='child'")
            self.items(0)

    def test_unavailable_source_does_not_report_zero(self):
        with patch.object(self.hub.sessions[API], 'db', side_effect=OSError('不可用')):
            with self.assertRaises(OSError):
                self.call('counts')
