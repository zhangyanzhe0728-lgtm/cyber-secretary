"""本人消息优先级、原生轮次边界和引导回执。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
from threading import Event
import unittest
from unittest.mock import patch

from sessions import turn_control
from sessions.codex import CodexSession
from web.workspace import workspace

try:
    from .test_starter import WorkspaceCase
except ImportError:
    from test_starter import WorkspaceCase


class TurnControl(WorkspaceCase):
    def setUp(self):
        super().setUp()
        mock=patch('sessions.codex.codex_command',return_value=['synthetic'])
        mock.start()
        self.addCleanup(mock.stop)
        self.session.thread_id='current-thread'
        self.job=self.owner(threadId='current-thread')['id']
        self.running(self.job)
        self.session.turn_id='turn-1'
        self.session.state='working'
        with self.session.db() as db:
            db.execute('UPDATE jobs SET turn_id=? WHERE id=?', ('turn-1',self.job))
        self.params=dict(op='steerTurn',jobId=self.job,turnId='turn-1',threadId='current-thread',
                         requestKey='steer-001',revision=self.store.read()['revision'],text='只写摘要')

    def steer(self, **changes):
        return workspace(self.params|changes,self.store,self.session,self.agents,None)

    def test_one_job_cannot_be_both_pending_and_current_in_status(self):
        # 在统计与查询原生轮次之间完成一次出队。读写并发时仍应看到同一份快照。
        connect = self.session.db
        with connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute("UPDATE jobs SET status='pending',turn_id=NULL WHERE id=?", (self.job,))
        self.session.turn_id = None
        started = []
        def dequeue(sql):
            if not started and sql.startswith('SELECT id,status,answer'):
                with connect() as other:
                    other.execute("UPDATE jobs SET status='running',turn_id='turn-1' WHERE id=?", (self.job,))
                self.session.turn_id = 'turn-1'
                started.append(True)

        @contextmanager
        def observed():
            with connect() as db:
                db.set_trace_callback(dequeue)
                yield db
        with patch.object(self.session,'db',observed):
            before = self.session.snapshot()
        self.assertTrue(started)
        self.assertEqual(before['counts'],{'pending':1})
        self.assertIsNone(before['activeTurn'])
        self.assertEqual(before['jobs'][0]['status'],'pending')
        after = self.session.snapshot()
        self.assertEqual(after['counts'],{'running':1})
        self.assertEqual(after['activeTurn']['jobId'],self.job)

    def enqueue(self, key, **changes):
        return self.owner(requestKey=key,threadId='current-thread',revision=self.params['revision'],
                          enable=False,text='只写摘要',**changes)

    def test_guidance_is_bound_to_existing_turn_and_survives_restart(self):
        queued=self.enqueue('queue-001')
        with patch.object(self.session,'rpc',return_value=dict(turnId='turn-1')) as rpc:
            result=self.steer()
            self.assertEqual(result['state'],'accepted')
            rpc.assert_called_once_with('turn/steer',dict(threadId='current-thread',expectedTurnId='turn-1',
                                         input=[dict(type='text',text='【本轮引导】\n只写摘要')]),timeout=12)
            self.session.turn_id='different'
            self.assertEqual(self.steer(),result)
            with self.assertRaises(ValueError):
                self.steer(text='另一个要求')
            with self.assertRaises(ValueError):
                self.steer(turnId='different')
            with self.assertRaises(ValueError):
                self.enqueue('steer-001')
            rpc.assert_called_once()
        history=CodexSession(self.store,self.directory).history()['items']
        self.assertEqual(len(history),2)
        self.assertEqual(history[0]['guidance'][0]['state'],'accepted')
        self.assertEqual(history[1]['id'],queued['id'])
        self.assertEqual(history[1]['status'],'pending')
        self.assertNotIn('guidance',history[1])

    def test_stale_or_wrong_target_and_waiting_approval_are_rejected(self):
        with patch.object(self.session,'rpc') as rpc:
            for change in (dict(threadId='other'),dict(jobId='other'),dict(turnId='other'),
                           dict(revision=0),dict(enable=True),dict(priority=True),dict(text=''),
                           dict(threadId=None),dict(text='no\x00'),dict(requestKey='x'),dict(op='ownerMessage')):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    self.steer(**change)
            self.session.requests['decision']={}
            with self.assertRaisesRegex(ValueError,'审批'):
                self.steer()
            self.assertIn('decision',self.session.requests)
            self.session.requests.clear()
            self.session.identity_task_id='child'
            with self.assertRaises(PermissionError):
                self.steer()
            self.session.identity_task_id='secretary'
            with self.session.db() as db:
                db.execute("UPDATE jobs SET status='completed'")
            with self.assertRaises(ValueError):
                self.steer()
            rpc.assert_not_called()
            self.assertEqual(len(self.session.history()['items']),1)
            self.assertNotIn('guidance',self.session.history()['items'][0])

    def test_native_rejection_disconnect_timeout_and_incorrect_ack_never_requeue(self):
        outcomes=[(turn_control.NativeRejection('no active turn'),'rejected'),
                  (TimeoutError(),'unknown'),(OSError(),'unknown'),(dict(turnId='other'),'unknown')]
        for i,(outcome,state) in enumerate(outcomes):
            params=dict(requestKey=f'outcome-{i}')
            with patch.object(self.session,'rpc',side_effect=[outcome]) as rpc:
                result=self.steer(**params)
                self.assertEqual(result['state'],state)
                self.assertEqual(result,self.steer(**params))
                rpc.assert_called_once()
        history=self.session.history()['items']
        self.assertEqual(len(history),1)
        self.assertEqual([x['state'] for x in history[0]['guidance']],[s for _,s in outcomes])

    def test_overlap_cannot_double_send_or_block_the_response_reader(self):
        sent,release=Event(),Event()
        def blocked(*args,**kwargs):
            sent.set()
            self.assertTrue(release.wait(5))
            return dict(turnId='turn-1')
        with patch.object(self.session,'rpc',side_effect=blocked) as rpc, ThreadPoolExecutor(2) as executor:
            future=executor.submit(self.steer)
            try:
                self.assertTrue(sent.wait(2))
                self.assertEqual(self.steer()['state'],'sending')
                with self.assertRaises(ValueError):
                    self.steer(requestKey='different-key')
                self.assertEqual(self.session.snapshot()['activeTurn']['jobId'],self.job)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=3)['state'],'accepted')
            rpc.assert_called_once()

    def test_priority_fifo_persists_across_reload_and_cannot_be_forged_by_other_events(self):
        first=self.enqueue('normal-01')
        early=self.enqueue('priority-1',priority=True)
        second=self.enqueue('normal-02')
        late=self.enqueue('priority-2',priority=True)
        self.assertEqual(self.enqueue('priority-1',priority=True)['id'],early['id'])
        with self.assertRaises(ValueError):
            self.enqueue('priority-1')
        with self.assertRaises(ValueError):
            self.enqueue('priority-3',priority=1)
        with self.assertRaises(ValueError):
            self.steer(requestKey='normal-01')
        restarted=CodexSession(self.store,self.directory)
        with restarted.db() as db:
            db.execute("UPDATE jobs SET event=json_set(event,'$.type','manual.request','$.data.priority',1) WHERE id=?",
                       (second['id'],))
            for expected in (early,late,first,second):
                row=turn_control.next_job(db)
                self.assertEqual(row['id'],expected['id'])
                db.execute("UPDATE jobs SET status='completed' WHERE id=?",(row['id'],))
            self.assertIsNone(turn_control.next_job(db))

    def test_no_active_target_from_old_row_or_large_backlog(self):
        with self.session.db() as db:
            db.executemany("""INSERT INTO jobs(id,event,status,created_at)
                SELECT ?,event,'pending','test' FROM jobs WHERE id=?""",[(str(i),self.job) for i in range(45)])
        snapshot=self.session.snapshot()
        self.assertNotIn(self.job,[j['id'] for j in snapshot['jobs']])
        self.assertEqual(snapshot['activeTurn']['jobId'],self.job)
        self.session.turn_id='replaced'
        self.assertIsNone(self.session.snapshot()['activeTurn'])

    def test_restart_never_resends_in_flight_guidance(self):
        with self.session.db() as db:
            db.execute("INSERT INTO turn_guidance VALUES ('key',?,'current-thread','turn-1','step','sending','now')",
                       (self.job,))
        restarted=CodexSession(self.store,self.directory)
        with patch.object(restarted.worker,'start'),patch.object(restarted,'rpc') as rpc:
            restarted.start()
            rpc.assert_not_called()
        item=restarted.history()['items'][0]
        self.assertEqual(item['status'],'uncertain')
        self.assertEqual(item['guidance'][0]['state'],'unknown')

    def test_native_request_id_reuse_does_not_reuse_owner_approval(self):
        from types import SimpleNamespace
        session = self.session
        msg = dict(method='item/commandExecution/requestApproval', id=7,
                   params=dict(threadId=session.thread_id,turnId=session.turn_id))
        issued = []
        def stream():
            for _ in range(2):
                yield json.dumps(msg)
                issued.append(session.snapshot()['requests'][0]['id'])
                if len(issued)==1:
                    session.requests.clear()
            self.assertNotEqual(*issued)
            with self.assertRaises(ValueError):
                session.respond(issued[0], {'decision':'accept'})
            with self.assertRaises(ValueError):
                session.respond(issued[1], {'decision':'acceptForSession'})
            session.respond(issued[1], {'decision':'decline'})
        process = session.process = SimpleNamespace(stdout=stream())
        try:
            with patch.object(session,'send') as send:
                session.read(process)
                send.assert_called_once_with({'id':7,'result':{'decision':'decline'}})
        finally:
            session.process = None

    def test_delta_batching_keeps_last_fragment_on_disconnect_and_completion(self):
        session = self.session
        def post(method,**kw):
            session.notifications.put(dict(method=method,params=dict(threadId=session.thread_id,turnId=session.turn_id,**kw)))
        for disconnected in (True, False):
            for _ in range(100):
                post('item/agentMessage/delta',itemId='a',delta='字')
            if disconnected:
                post('connection/closed')
            else:
                post('item/completed',item=dict(type='agentMessage',id='a',text='完整内容'))
                post('turn/completed',turn=dict(id=session.turn_id,status='completed'))
            with patch.object(session,'db',wraps=session.db) as db, patch('sessions.codex.time.monotonic', return_value=1):
                if disconnected:
                    with self.assertRaisesRegex(RuntimeError,'连接中断'):
                        session.collect_turn(self.job,10)
                else:
                    session.collect_turn(self.job,10)
                self.assertLessEqual(db.call_count,3)
            with session.db() as db:
                row=db.execute('SELECT timeline,answer,status FROM jobs WHERE id=?',(self.job,)).fetchone()
            text=json.loads(row['timeline'])[0]['text']
            self.assertEqual(text,'字'*100 if disconnected else '完整内容')
            if not disconnected:
                self.assertEqual((row['answer'],row['status']),('完整内容','completed'))

    def test_same_origin_only_no_agent_token(self):
        port=self.server.server_port
        headers={'Content-Type':'application/json','Origin':f'http://127.0.0.1:{port}',
                 'X-Event-Config':'1','Sec-Fetch-Site':'same-origin'}
        with patch.object(self.session,'rpc',return_value=dict(turnId='turn-1')) as rpc:
            for other in ({'Authorization':'Bearer test-bridge'},{'Origin':'http://example.invalid'},
                          {'Sec-Fetch-Site':'cross-site'},{}):
                client=HTTPConnection('127.0.0.1',port,timeout=4)
                try:
                    client.request('POST','/api/workspace',json.dumps(self.params),headers|other)
                    response=client.getresponse()
                    result=json.loads(response.read())
                    self.assertEqual(response.status,403 if other else 200)
                    if not other:
                        self.assertEqual(result['state'],'accepted')
                finally:
                    client.close()
            rpc.assert_called_once()


if __name__=='__main__':
    unittest.main()
