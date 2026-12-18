"""工作台本人对话。真实工作台存储、匹配和接口，使用本地合成的会话适配器。"""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guide
from events.runtime import EventRuntime
from sessions.agents import AgentTasks

from configuration import ConfigStore, ConfigurationConflict
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from events.adapters import make_event
from sessions.codex import CodexCLI
from sessions.conversations import Conversations
from sessions.agent_cli import Cancelled, ConnectionIssue, TextCLI
from web.server import make_server
from web.workspace import owner_message, workspace


class Engine(TextCLI):
    key, label = 'test', '测试助手'
    install_url, login_hint = 'https://example.org/', '使用官方程序登录'

    def __init__(self):
        self.inputs = []
        self.checks = 0
        self.behavior = None
        self.started = threading.Event()

    def installed(self):
        return True

    def check(self):
        self.checks += 1

    def complete(self, prompt, before_send, cancel):
        if self.behavior == 'login':
            raise ConnectionIssue('login')
        before_send()
        self.inputs.append(json.loads(prompt))
        self.started.set()
        if self.behavior == 'wait':
            if not cancel.wait(5):
                raise AssertionError('未停止')
            raise Cancelled()
        if self.behavior == 'unknown':
            raise RuntimeError('不能显示的进程原文')
        return '答复' + str(len(self.inputs))


class ConversationCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.config = ConfigStore(self.folder / 'config.json')
        self.orig = self.config.read()
        self.engine = Engine()
        self.codex = patch('sessions.codex.codex_command', return_value=['fake'])
        self.command = self.codex.start()
        self.addCleanup(self.codex.stop)
        self.attach()

    def attach(self):
        self.hub = Conversations(self.config, [CodexCLI(), self.engine])
        self.main = self.hub.primary
        self.chat = self.hub.text['test']
        self.addCleanup(self.hub.close)

    def call(self, op, **extra):
        return workspace(dict(op=op, **extra), self.config, self.main, None, None)

    def choose(self, key='test', **overrides):
        params = dict(action='select', selection=self.hub.selection, provider=key)
        return self.call('connections', **(params | overrides))

    def send(self, key='request-01', **overrides):
        body = dict(op='ownerMessage', text='合成请求', requestKey=key, revision=self.config.read()['revision'],
                    selection=self.hub.selection, threadId=self.chat.thread_id, enable=False)
        return owner_message(body | overrides, self.config, self.main)

    def wait(self, status, index=-1):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            history = self.chat.history()['items']
            if history and history[index]['status'] == status:
                return history[index]
            time.sleep(.025)
        self.fail(str(self.chat.history()))

    def serve(self):
        agents = AgentTasks(self.config, self.folder)
        agents.secretary = self.main
        runtime = EventRuntime(self.config, self.main.enqueue)
        server = make_server(self.config, runtime, 0, self.main, agents, 'test-bridge')
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever,kwargs=dict(poll_interval=.02),daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_port, runtime

    def test_guide_never_uses_selected_text_queue_to_authorize_automations(self):
        port, runtime = self.serve()
        self.choose()
        self.send()
        stop = threading.Event()
        worker = threading.Thread(target=runtime.run, args=(stop,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 4)
        self.addCleanup(stop.set)
        args = SimpleNamespace(port=port, revision=1, action='apply', plan=guide.ROOT / 'examples/minutes.json',
                               start_secretary=True, activate=True)
        with patch.object(guide, 'DEFAULT_CONFIG', self.config.path):
            client = guide.Local(port)
            self.assertEqual(client.status()['jobs'], {})
            self.assertEqual(client.request('secretary/status?scope=conversation')['counts'], {'pending':1})
            self.assertEqual(client.request('secretary/history')['items'],[])
            with self.main.db() as db:
                db.execute("""INSERT INTO jobs(id,event,status,created_at) VALUES('old','{}','pending','0')""")
            self.assertEqual(client.status()['jobs'], {'pending':1})
            with self.assertRaisesRegex(ValueError,'积压'):
                guide.execute(args)
            self.assertEqual(self.config.read(), self.orig)
            with self.main.db() as db:
                db.execute("UPDATE jobs SET status='stopped' WHERE id='old'")
            self.assertEqual(guide.execute(args)['appliedRevision'],2)
            self.assertTrue(self.config.read()['secretary']['enabled'])
            self.assertEqual(self.hub.key,'test')

    def test_detection_only_suggests_one_installed_cli_on_first_open(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.command.side_effect = RuntimeError('not installed')
            doc = ConfigStore(folder / 'config.json')
            hub = Conversations(doc, [CodexCLI(), self.engine])
            main = hub.primary
            self.assertEqual(hub.key, 'test')
            self.assertEqual(self.engine.checks, 0)
            self.assertFalse(main.history()['items'])
            self.assertEqual(self.orig, doc.read())
            self.assertEqual(hub.configure(dict(op='connections',action='list'))['providers'][0]['phase'], 'missing')
            self.assertEqual(self.hub.key, 'codex')

    def test_recommend_by_access_without_changing_saved_choice_or_enabling_tools(self):
        def recommend(primary, other):
            self.main.first_use.state = dict(primary,attempt='test')
            self.chat.first_use.state = dict(other,attempt='test')
            return self.call('connections', action='recommend', selection=self.hub.selection)['current']

        ready = dict(phase='ready')
        plus = dict(phase='chatgpt', plan='Plus', quota='available')
        self.assertEqual(recommend(dict(phase='login'),ready), 'test')
        self.assertEqual(recommend(plus,ready), 'codex')
        self.assertEqual(recommend(plus | {'quota':'limited'},ready), 'test')
        self.assertEqual(recommend(dict(phase='checking'),ready), 'test')
        self.assertEqual(recommend(dict(phase='apiKey'),dict(phase='login')), 'codex')
        self.assertTrue(self.hub.automatic)
        self.assertIsNone(self.main.meta('ownerSelection'))
        with patch.object(self.engine,'check',side_effect=ConnectionIssue('login')):
            self.assertEqual(self.choose()['current'], 'codex')
        self.chat.first_use.state = dict(ready,attempt='test')
        self.choose()
        self.assertFalse(self.hub.automatic)
        self.assertEqual(recommend(plus,dict(phase='missing')), 'test')
        self.hub.close()
        self.attach()
        self.assertEqual(self.hub.key,'test')
        self.assertFalse(self.hub.automatic)
        self.assertEqual(self.config.read(),self.orig)

    def test_only_just_verified_handshake_can_be_consumed_once(self):
        result = self.choose(action='check')
        proof = result['providers'][1]['attempt']
        self.assertEqual(self.engine.checks, 1)
        self.assertEqual(self.choose(verified=proof)['current'],'test')
        self.assertEqual(self.engine.checks, 1)
        self.choose('codex')
        self.assertEqual(self.choose(verified=proof),dict(recheck=True))
        self.assertEqual(self.engine.checks, 1)
        self.choose(action='check')
        self.assertEqual(self.choose(verified='previous-tab'),dict(recheck=True))
        self.chat.first_use.fresh_until = 0
        self.assertEqual(self.choose(verified=proof),dict(recheck=True))
        self.assertEqual(self.engine.checks, 2)
        self.assertEqual(self.hub.key,'codex')
        with patch.object(self.engine, 'check', side_effect=ConnectionIssue('login')):
            self.assertEqual(self.choose()['current'],'codex')

    def test_expired_login_does_not_change_preference_but_offline_review_is_available(self):
        self.choose()
        self.hub.start()
        self.engine.behavior = 'unknown'
        item = self.send()
        waiting = self.wait('uncertain')
        self.choose('codex')
        preferred = self.main.meta('ownerSelection')
        with patch.object(self.engine,'check',side_effect=ConnectionIssue('login')):
            result = self.choose()
            self.assertEqual(result['current'],'codex')
            self.assertEqual(result['providers'][1]['phase'],'login')
            self.assertEqual(self.choose(action='check')['providers'][1]['phase'],'login')
            self.assertEqual(self.main.meta('ownerSelection'),preferred)
            self.assertEqual(self.choose(action='review')['current'],'test')
            self.chat.resolve_job(item['id'],'skip',waiting['turn_id'],'uncertain')
            self.wait('skipped')
            with self.assertRaisesRegex(ValueError,'尚未连接'):
                self.send('request-02')

    def test_old_unresolved_messages_are_fetched_without_intervening_history(self):
        self.choose()
        port, _ = self.serve()
        with self.chat.db() as db:
            db.executemany("INSERT INTO jobs(id,event,status,answer,created_at) VALUES(?,?,?,?,?)",
                           [(str(i),'{}','completed' if i>1 else 'failed','正文'*1500,str(i)) for i in range(1,302)])
        with patch.object(guide,'DEFAULT_CONFIG',self.config.path):
            client=guide.Local(port)
            base='secretary/history?provider=test&selection='+self.hub.selection+'&'
            for _ in range(2):
                tail=client.request(base+'after=301')
                update=client.request(base+'watch=1')
                self.assertEqual([i['sequence'] for i in tail['items']+update['items']],[301,1])
                self.assertFalse(tail['hasMore'] or update['hasMore'])
            for invalid in ('watch=1&after=2','watch=0','watch=-2','watch='+','.join(['1']*65)):
                with self.assertRaises(ValueError):
                    client.request(base+invalid)

    def test_auto_selected_text_chat_is_pinned_on_first_send(self):
        self.main.first_use.state = dict(phase='login')
        self.chat.first_use.state = dict(phase='ready')
        self.call('connections', action='recommend', selection=self.hub.selection)
        self.assertEqual(self.hub.key,'test')
        self.send()
        self.assertFalse(self.hub.automatic)
        self.hub.close()
        self.attach()
        self.assertEqual(self.hub.key,'test')
        self.assertEqual(len(self.chat.history()['items']),1)
        self.assertFalse(self.main.history()['items'])

    def test_configure_is_same_origin_and_fails_closed(self):
        port, _ = self.serve()
        body = dict(op='connections', action='select', provider='test', selection='codex')
        headers = {'X-Event-Config':'1','Content-Type':'application/json'}
        address = f'127.0.0.1:{port}'
        for extra, expected in [({},403), ({'Origin':'http://example.org','Sec-Fetch-Site':'same-origin'},403),
                                ({'Authorization':'Bearer fake'},403),
                                ({'Origin':'http://'+address,'Sec-Fetch-Site':'same-origin'},200)]:
            with closing(HTTPConnection(address, timeout=5)) as client:
                client.request('POST','/api/workspace',json.dumps(body),headers | extra)
                self.assertEqual(client.getresponse().status, expected)
        for provider, origin, expected in [('test',False,403), ('other',True,400), ('test',True,200)]:
            with closing(HTTPConnection(address, timeout=5)) as client:
                extra = {'Origin':'http://'+address,'Sec-Fetch-Site':'same-origin'} if origin else {}
                client.request('POST','/api/secretary/first-use',json.dumps(
                    dict(action='status',provider=provider)),headers | extra)
                self.assertEqual(client.getresponse().status, expected)
        self.assertEqual(self.engine.checks,1)
        self.assertEqual(self.hub.key, 'test')
        with self.assertRaises(ValueError):
            self.choose('other')
        with self.assertRaises(ValueError):
            self.choose(command='arbitrary')

    def test_third_cli_needs_only_registration_and_keeps_queues_separate(self):
        class Another(Engine):
            key, label = 'other', '另一个助手'

        self.hub.close()
        other = Another()
        self.hub = Conversations(self.config, [self.engine, CodexCLI(), other])
        self.addCleanup(self.hub.close)
        self.main = self.hub.primary
        self.chat = self.hub.text['test']
        self.assertEqual(self.hub.key, 'codex')
        self.assertEqual([p['textOnly'] for p in self.choose()['providers']], [True, False, True])
        a = self.send()
        first = self.chat
        self.choose(other.key)
        self.chat = self.hub.text[other.key]
        self.assertNotEqual(first.thread_id, self.chat.thread_id)
        with self.assertRaisesRegex(ValueError, '不能更换'):
            self.send()
        b = self.send('request-02', text='其他消息')
        self.hub.start()
        self.wait('completed')
        self.assertEqual(other.inputs[0]['history'], [])
        self.assertEqual(other.inputs[0]['event']['data'], {'text':'其他消息'})
        self.assertEqual(self.hub.snapshot()['conversation']['name'], other.label)
        self.assertIs(self.hub.for_job(a['id']), first)
        self.assertIs(self.hub.for_job(b['id']), self.chat)
        self.choose()
        self.chat = first
        self.wait('completed')
        self.assertEqual(self.engine.inputs[0]['history'], [])
        self.assertEqual(len(self.engine.inputs), 1)
        self.assertEqual(self.config.read(), self.orig)

    def test_bad_registrations_do_not_replace_existing_targets(self):
        for engines in ([CodexCLI(), Engine(), Engine()], [CodexCLI(), CodexCLI()], [Engine()]):
            with self.assertRaises(ValueError):
                Conversations(self.config, engines)
        other = Engine()
        for key in ('../wrong','a:b','codex','TEST'):
            other.key = key
            with self.assertRaises(ValueError):
                Conversations(self.config, [CodexCLI(), other])
        self.assertEqual(set(self.config.journal.destinations), {'chat/test'})

    def test_missing_previous_cli_requires_explicit_selection(self):
        self.hub.close()
        self.main.meta('ownerSelection', 'removed:previous')
        self.attach()
        with self.assertRaises(ConfigurationConflict):
            self.hub.current('removed:previous')
        self.assertEqual(self.choose('codex')['current'], 'codex')
        self.assertEqual(self.config.read(),self.orig)

    def test_check_and_switch_do_not_publish_or_replace_subscription_snapshot(self):
        with patch.object(self.engine, 'check', side_effect=ConnectionIssue('login')):
            result = self.choose()
        self.assertEqual(result['providers'][1]['phase'], 'login')
        self.assertEqual(result['current'], 'codex')
        self.choose(action='check')
        self.assertEqual(self.hub.key, 'codex')
        original = self.main.meta('ownerSelection')
        switched = self.choose()
        self.assertNotEqual(original, switched['selection'])
        self.assertEqual(self.config.read(), self.orig)
        self.assertFalse(self.main.history()['items'])
        self.assertFalse(self.chat.history()['items'])
        with self.config.journal.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inbox').fetchone()[0], 0)

    def test_slow_native_check_does_not_own_business_locks(self):
        def check():
            for lock in (self.main.lock, self.config.lock, self.config.journal.lock):
                self.assertTrue(lock.acquire(timeout=.5))
                lock.release()
            entered.set()
            release.wait(4)
        entered, release = threading.Event(), threading.Event()
        with patch.object(self.engine, 'check', side_effect=check):
            thread = threading.Thread(target=self.choose)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.config.journal.lock, self.main.lock, self.config.lock:
                    with self.assertRaises(ConfigurationConflict):
                        self.choose()
                    self.assertEqual(self.hub.key, 'codex')
            finally:
                release.set()
                thread.join(timeout=4)
            self.assertEqual(self.hub.key, 'test')

    def test_old_tabs_and_old_questions_never_switch_targets(self):
        self.choose()
        stale = self.hub.selection
        for values in (dict(enable=True), dict(connection='chatgpt'), dict(answerTo='0'*64),
                       dict(threadId=None), dict(revision=50), dict(selection='codex'),
                       dict(op='steerTurn', turnId='t', jobId='j')):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.send(**values)
        self.choose('codex')
        self.choose()
        with self.assertRaises(ConfigurationConflict):
            self.send(selection=stale)
        self.assertEqual(self.chat.history()['items'], [])
        self.assertFalse(self.config.read()['secretary']['enabled'])

    def test_reused_key_is_bound_to_original_assistant_and_body(self):
        self.choose()
        result = self.send()
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(result, self.send())
        for changes in (dict(priority=True),dict(text='其他消息')):
            with self.assertRaisesRegex(ValueError,'不能更换'):
                self.send(**changes)
        self.choose('codex')
        with self.assertRaises(ValueError):
            self.send(threadId=None)
        receipt = self.call('ownerReceipt',requestKey='request-01')
        self.assertEqual(receipt['jobStatus'],'pending')
        self.assertEqual(receipt['id'],result['id'])
        self.assertEqual(len(self.chat.history()['items']),1)
        self.assertFalse(self.main.history()['items'])
        self.assertEqual(self.config.read(),self.orig)

    def test_ordinary_events_and_primary_approvals_stay_on_original_assistant(self):
        self.main.requests['test'] = dict(method='test', params={'secret':'private'})
        self.choose()
        status = self.hub.snapshot()
        self.assertTrue(status['primaryWaiting'])
        self.assertEqual(status['requests'],[])
        self.assertIsNone(status['setupReview'])
        with self.assertRaises(ValueError):
            self.chat.enqueue(type('Other', (), dict(type='manual.request',sourceId='other'))())
        self.send()
        with self.assertRaises(ValueError):
            self.send(text='不同正文')
        self.choose('codex')
        self.assertEqual(self.main.requests['test']['params']['secret'],'private')

    def test_recovery_after_switch_and_restart_only_delivers_to_original_target(self):
        self.choose()
        with patch.object(self.chat, 'enqueue', side_effect=RuntimeError('模拟投递中断')):
            with self.assertRaises(RuntimeError):
                self.send()
        self.choose('codex')
        with self.assertRaisesRegex(ValueError, '不能更换'):
            self.send(threadId=None,enable=True,connection='chatgpt')
        self.assertFalse(self.config.read()['secretary']['enabled'])
        self.hub.close()
        self.config = ConfigStore(self.folder / 'config.json')
        self.config.journal.recover(self.main.enqueue)
        self.assertEqual(self.main.history()['items'], [])
        self.attach()
        self.assertEqual(self.hub.key,'codex')
        self.config.journal.recover(self.main.enqueue)
        self.config.journal.recover(self.main.enqueue)
        self.assertEqual(len(self.chat.history()['items']), 1)
        self.assertEqual(self.main.history()['items'], [])
        self.hub.start()
        self.wait('completed')
        self.assertEqual(len(self.engine.inputs), 1)

    def test_processing_uses_current_owner_rule_and_only_its_own_completed_history(self):
        self.choose()
        self.send()
        self.send('request-02',text='先处理这一条',priority=True)
        doc = self.config.read()
        doc['eventHandlingRules'] = {OWNER_MESSAGE:[dict(title='自定义',rules=['保持简洁'])]}
        doc['secretary']['developerInstructions'] = '仅供原生会话'
        self.config.save(doc)
        self.hub.start()
        self.wait('completed',0)
        self.assertEqual(self.engine.inputs[0]['event']['data']['text'],'先处理这一条')
        self.assertEqual(self.engine.inputs[1]['history'],[dict(user='先处理这一条', assistant='答复1')])
        self.assertIn('保持简洁',str(self.engine.inputs))
        self.assertNotIn('仅供原生会话',str(self.engine.inputs))
        with self.config.journal.db() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT revision FROM lookups')],[2,2])
        self.hub.close()
        self.attach()
        self.assertEqual(self.hub.key,'test')
        self.send('request-03',text='接上一次')
        self.hub.start()
        self.wait('completed')
        self.assertEqual([v['assistant'] for v in self.engine.inputs[-1]['history']],['答复1','答复2'])
        self.assertEqual(len(self.engine.inputs),3)
        self.assertEqual(len(self.chat.history(before=3)['items']),2)
        self.assertEqual(len(self.chat.history(after=3)['items']),1)

    def test_lost_receipt_after_upgrade_of_settings_and_revocation_stays_idempotent(self):
        self.choose()
        original = self.send()
        self.hub.start()
        self.wait('completed')
        self.choose('codex')
        doc = self.config.read()
        doc['secretary']['mcpServers']['events']['enabled'] = False
        self.config.save(doc)
        self.choose()
        self.assertEqual(self.send(revision=1)['id'],original['id'])
        self.assertEqual(self.call('ownerReceipt',requestKey='request-01')['jobStatus'],'completed')
        with self.assertRaisesRegex(ValueError, '不能更换'):
            self.send(revision=1,text='变更后的正文')
        with self.assertRaisesRegex(ValueError, '启用事件定义'):
            self.send('request-02')
        self.assertEqual(len(self.engine.inputs),1)
        self.assertEqual(len(self.chat.history()['items']),1)

    def test_lost_journal_ack_after_session_committed_repairs_only_original_target(self):
        self.choose()
        journal = self.config.journal
        def interrupted(body, deliver):
            from events.routing import Event
            deliver(Event(**body))
            raise OSError('模拟实际入队后回执落库中断')
        with patch.object(journal, 'deliver', interrupted), self.assertRaises(OSError):
            self.send()
        self.hub.start()
        self.wait('completed')
        result = self.call('ownerReceipt',requestKey='request-01')
        self.assertEqual((result['state'],result['jobStatus']), ('pending','completed'))
        doc = self.config.read()
        doc['secretary']['mcpServers']['events']['enabled'] = False
        self.config.save(doc)
        with self.assertRaisesRegex(ValueError, '不能更换'):
            self.send(revision=1,text='不是原消息')
        self.assertEqual(self.send(revision=1)['state'],'queued')
        self.assertEqual(len(self.chat.history()['items']),1)
        self.assertEqual(len(self.engine.inputs),1)

    def test_restart_distinguishes_unsubmitted_from_possible_submission(self):
        self.choose()
        first = self.send()
        self.send('request-02')
        self.assertEqual(self.chat._claim()['id'], first['id'])
        self.hub.close()
        self.attach()
        self.hub.start()
        self.wait('completed')
        previous = self.wait('failed',0)
        self.assertEqual(len(self.engine.inputs),1)
        self.chat.resolve_job(first['id'],'retry',previous['turn_id'],'failed')
        self.wait('completed',0)
        self.assertEqual(len(self.engine.inputs),2)
        self.hub.close()
        self.attach()
        self.send('request-03')
        self.chat._claim()
        with self.chat.db() as db:
            db.execute("DELETE FROM meta WHERE key='preparingJob'")
        self.hub.close()
        self.attach()
        self.hub.start()
        self.wait('uncertain')
        self.assertEqual(len(self.engine.inputs),2)

    def test_stop_pending_and_running_never_includes_cancelled_messages(self):
        self.choose()
        self.engine.behavior = 'wait'
        running = self.send()
        queued = self.send('request-02',text='不应执行')
        self.hub.start()
        self.assertTrue(self.engine.started.wait(5))
        self.assertEqual(self.call('stop',id=queued['id'])['status'],'stopped')
        with self.assertRaises(ConfigurationConflict):
            self.call('stop',task='',id=running['id'])
        self.assertFalse(self.chat.active[1].is_set())
        turn = self.chat.running_job()['turnId']
        self.assertEqual(self.call('stop',provider='test',id=running['id'],turnId=turn)['status'],'interrupting')
        self.wait('stopped',0)
        self.engine.behavior = None
        self.send('request-03')
        self.wait('completed')
        self.assertEqual(len(self.engine.inputs),2)
        self.assertFalse(self.engine.inputs[-1]['history'])

    def test_cancel_queue_never_interrupts_running_automatic_task_or_later_attempt(self):
        # 旧版会话没有排队版本。保留原来的消息，切走后仍按原助手和实际轮次操作。
        self.hub.close()
        directory = self.folder / 'older'
        directory.mkdir()
        with closing(sqlite3.connect(directory / 'secretary.sqlite3')) as db, db:
            db.execute("""CREATE TABLE jobs(id TEXT PRIMARY KEY, event TEXT NOT NULL, status TEXT NOT NULL,
                       answer TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', turn_id TEXT,
                       created_at TEXT NOT NULL)""")
            db.execute("""INSERT INTO jobs(id,event,status,created_at)
                          VALUES('manual','{"type":"manual.request"}','pending','0')""")
        self.config = ConfigStore(directory / 'config.json')
        self.attach()
        self.assertEqual(self.main.history()['items'][0]['queue_version'],0)
        self.choose()
        item = self.send()
        ident = item['id']
        with self.chat.db() as db:
            db.execute("UPDATE jobs SET status='failed',turn_id='first' WHERE id=?", (ident,))
        self.chat.resolve_job(ident,'retry','first','failed')
        for fields in ({},{'queueVersion':0}):
            with self.assertRaises(ConfigurationConflict):
                self.call('stop',id=ident,**fields)
        self.assertEqual(self.chat.history()['items'][0]['status'],'pending')
        self.assertEqual(self.call('stop',id=ident,queueVersion=1)['status'],'stopped')
        with self.main.db() as db:
            db.execute("UPDATE jobs SET status='running',turn_id='new-turn' WHERE id='manual'")
        self.main.turn_id='new-turn'
        with patch.object(self.main, 'rpc') as rpc:
            with self.assertRaises(ConfigurationConflict):
                self.call('stop',id='manual',queueVersion=0)
            rpc.assert_not_called()
            self.call('stop',id='manual',provider='codex',turnId='new-turn')
            rpc.assert_called_once()
        with self.main.db() as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id='manual'")
        self.main.turn_id=None
        self.main.resolve_job('manual','retry')
        with self.assertRaises(ConfigurationConflict):
            self.call('stop',id='manual',queueVersion=0)
        self.assertEqual(self.call('stop',id='manual',queueVersion=1)['status'],'stopped')
        with self.main.db() as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id='manual'")
        with self.assertRaisesRegex(ValueError,'结果已变化'):
            self.main.resolve_job('manual','skip',expected=('failed',0))
        self.main.resolve_job('manual','skip',expected=('failed',1))

    def test_background_interrupt_needs_original_provider_job_and_turn(self):
        self.choose()
        self.engine.behavior = 'wait'
        item = self.send()
        self.hub.start()
        self.assertTrue(self.engine.started.wait(4))
        self.choose('codex')
        run, = self.hub.snapshot()['runs']
        self.assertEqual(run['jobId'],item['id'])
        self.assertEqual(run['provider'],'test')
        request = dict(id=item['id'], provider='test', turnId=run['turnId'])
        for changes in [dict(provider='codex'),dict(turnId='old'),dict(id='other'),dict(turnId=None)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.call('stop', **(request | changes))
            self.assertFalse(self.chat.active[1].is_set())
        self.assertEqual(self.call('stop',**request)['status'],'interrupting')
        self.wait('stopped')
        with self.assertRaises(ValueError):
            self.call('stop',**request)
        self.assertFalse(self.hub.snapshot()['runs'])
        self.assertEqual(self.hub.key,'codex')

    def test_uncertain_pauses_queue_and_no_automatic_replay(self):
        self.choose()
        self.engine.behavior = 'unknown'
        first = self.send()
        self.send('request-02')
        self.hub.start()
        item = self.wait('uncertain',0)
        self.assertNotIn('不能显示',item['error'])
        self.assertEqual(self.send(),first)
        with self.assertRaises(ValueError):
            self.send('request-03')
        with self.assertRaises(ValueError):
            self.chat.resolve_job(first['id'],'retry',item['turn_id'],'uncertain')
        self.assertEqual(self.wait('pending')['event']['id'],self.call('ownerReceipt',requestKey='request-02')['id'])
        self.engine.behavior=None
        self.chat.resolve_job(first['id'],'skip',item['turn_id'],'uncertain')
        self.wait('completed')
        self.assertEqual(len(self.engine.inputs),2)
        self.assertFalse(self.engine.inputs[-1]['history'])

    def test_old_card_cannot_skip_uncertain_retry_of_same_message(self):
        port, _ = self.serve()
        self.choose()
        self.engine.behavior='login'
        first = self.send()
        self.hub.start()
        failed = self.wait('failed')

        def resolve(action, row):
            address = f'127.0.0.1:{port}'
            headers = {'X-Event-Config':'1','Content-Type':'application/json',
                       'Origin':'http://'+address,'Sec-Fetch-Site':'same-origin'}
            body = dict(id=first['id'], action=action, selection=self.hub.selection,
                        status=row['status'], turnId=row['turn_id'])
            with closing(HTTPConnection(address, timeout=5)) as client:
                client.request('POST','/api/secretary/resolve',json.dumps(body),headers)
                return client.getresponse().status

        self.engine.behavior='unknown'
        self.assertEqual(resolve('retry',failed),200)
        newer = self.wait('uncertain')
        self.assertNotEqual(failed['turn_id'],newer['turn_id'])
        self.assertEqual(resolve('skip',failed),400)
        self.assertEqual(resolve('skip',dict(failed,status='uncertain')),400)
        self.assertEqual(self.wait('uncertain'), newer)
        self.assertEqual(resolve('skip',newer),200)
        self.wait('skipped')

    def test_permission_revocation_and_login_failure_can_only_retry_by_hand(self):
        self.choose()
        first = self.send()
        doc = self.config.read()
        doc['secretary']['mcpServers']['events']['enabled']=False
        current=self.config.save(doc)
        with self.assertRaisesRegex(ValueError,'启用事件定义'):
            self.send('request-02')
        self.hub.start()
        self.wait('failed')
        self.assertFalse(self.engine.inputs)
        current['secretary']['mcpServers']['events']['enabled']=True
        self.config.save(current)
        self.engine.behavior='login'
        self.chat.resolve_job(first['id'],'retry',self.wait('failed')['turn_id'],'failed')
        self.assertIn('登录',self.wait('failed')['error'])
        self.engine.behavior=None
        self.chat.resolve_job(first['id'],'retry',self.wait('failed')['turn_id'],'failed')
        self.wait('completed')
        self.assertEqual(len(self.engine.inputs),1)
