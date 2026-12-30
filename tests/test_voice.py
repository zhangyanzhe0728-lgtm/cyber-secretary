"""仅使用合成事件、独立临时目录和本机回环。没有真实手机、外部语音或在线模型。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import ConfigurationConflict, ConfigStore, validate_config
from events.impl.voice import REQUEST, TOOL
from events.registry import make_event
from sessions.agent_cli import registered
from sessions.conversations import Conversations, browser_tab
from sessions.dispatch import invoke
from sessions.roles import DEFAULT, profiles
from web.phone import DeviceError, VoicePortal
from web.phone_transport import BRIDGE, trusted_origin

RID = 'r0123456789abcdef'
ORIGIN = 'https://phone.example.test'
TEXT = '查看我的进度'
SECRET = '这是一段不会出现在手机端的原文'


class Voice(unittest.TestCase):
    def setUp(self):
        self.addCleanup(browser_tab.reset, browser_tab.set('a'*32))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = cfg = ConfigStore(self.root / 'config.json')
        self.hub = hub = Conversations(cfg, registered())
        self.addCleanup(cfg.setup.connections.close)
        self.addCleanup(hub.close)
        self.addCleanup(hub.primary.close)
        self.portal = cfg.voice = VoicePortal(cfg, hub, port=0)
        self.addCleanup(self.portal.close)
        doc = cfg.read()
        doc['secretary'].update(enabled=True, cwd=str(self.root))
        self.source = dict(id='incoming', kind='manual', name='登记', config={})
        doc['sources'].append(self.source)
        doc['subscriptions'].append(dict(id='target', enabled=True, name='处理登记', tools=[],
                                         delivery='internal', match=dict(sourceId='incoming', type='manual.request')))
        doc = cfg.save(doc)
        doc['team'] = dict(roles=profiles(doc) + [dict(id=RID, name='秘书乙', instructions='',
                            automationProvider='codex', paused=False)], assignments={'target':RID})
        hub.create_role(RID, doc)
        self.session = hub.for_role(RID).primary
        self.desktop('addQuery', targetId='target', name='查登记', phrases=TEXT+'|查询')
        self.query = self.desktop('status')['queries'][0]['id']

    def desktop(self, action, role=RID, **fields):
        fields.setdefault('revision', self.cfg.published_revision)
        return self.portal.desktop(role, dict(action=action, **fields))

    def connect(self, query=True, role=RID):
        invitation = self.desktop('invite', role, origin=ORIGIN)
        key = invitation['url'].split('#pair=')[1]
        args = dict(action='pair', name='测试手机', invite=key)
        pair = self.portal.mobile(ORIGIN, '', args)
        with self.assertRaises(PermissionError):
            self.portal.mobile(ORIGIN, '', args)
        self.token = pair['token']
        self.assertEqual('waiting', self.mobile('status')['phase'])
        with self.assertRaises(PermissionError):
            self.mobile('prepare', text=TEXT)
        self.device = self.desktop('status', role)['pending'][0]['id']
        self.desktop('approve', role, code=pair['code'], id=self.device,
                     queryId=self.query if query else '', announce=query)
        self.assertEqual('ready', self.mobile('status')['phase'])
        return self.token

    def mobile(self, action, **args):
        return self.portal.mobile(ORIGIN, self.token, dict(action=action, **args))

    def original(self, key='one'):
        now = datetime.now(timezone.utc)
        event = make_event(self.source, 'manual.request', key, now.isoformat(), now, dict(text=SECRET))
        self.assertEqual((['target'], 'queued'),
            self.cfg.journal.route(self.cfg.read(), event, self.hub.primary.enqueue))
        return event.id

    def request(self):
        self.connect()
        self.original()
        req = self.mobile('prepare', text=TEXT)
        self.assertEqual(req['kind'], 'query')
        self.assertNotIn(SECRET, str(req))
        return req['requestId']

    def running(self, rid):
        self.mobile('confirm', requestId=rid)
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE json_extract(event,'$.type')!=?", (REQUEST,))
            db.execute("UPDATE jobs SET status='running' WHERE json_extract(event,'$.type')=?", (REQUEST,))
            return db.execute("SELECT * FROM jobs WHERE status='running'").fetchone()

    def read(self, name=TOOL, **args):
        return invoke(self.cfg, SimpleNamespace(secretary=self.session), self.session, None,
                      'secretary', name, args)

    def test_one_confirmation_one_scoped_read_and_one_cue(self):
        rid = self.request()
        with ThreadPoolExecutor(max_workers=5) as pool:
            rows = list(pool.map(lambda _: self.mobile('confirm', requestId=rid), range(10)))
        self.assertTrue(all(r['state'] in ('queued','check') for r in rows), rows)
        self.assertEqual('queued', self.mobile('receipt', requestId=rid)['state'])
        with self.hub.primary.db() as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM jobs').fetchone()[0])
        with self.session.db() as db:
            self.assertEqual(2, db.execute('SELECT count(*) FROM jobs').fetchone()[0])
        job = self.running(rid)
        self.session.check_input(job)
        event = json.loads(job['event'])
        self.assertEqual({'requestId','reference'}, set(event['data']))
        for value in [SECRET, TEXT, self.token, self.device]:
            self.assertNotIn(value, job['event'])
        with self.assertRaises(PermissionError):
            self.portal.read_status(DEFAULT, event, self.query)
        with self.assertRaises(PermissionError):
            self.portal.read_status(RID, event, 'different')
        with self.assertRaises((ValueError, PermissionError)):
            self.read(id='different')
        with self.assertRaises(PermissionError):
            self.read('get_agent_result')
        evidence = self.read()
        self.assertNotIn(SECRET, str(evidence))
        self.assertEqual('running', self.mobile('receipt', requestId=rid)['state'])
        self.assertEqual('', self.mobile('cue', requestId=rid)['text'])
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (job['id'],))
        result = self.mobile('receipt', requestId=rid)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['hint'], evidence['status'])
        self.assertNotIn(SECRET, str(result))
        self.assertTrue(self.mobile('cue', requestId=rid)['text'])
        self.assertEqual('', self.mobile('cue', requestId=rid)['text'])

    def test_recovered_delivery_uses_original_request_and_permissions(self):
        rid = self.request()
        journal = self.cfg.journal
        def unavailable(*_args, **_kwargs):
            raise OSError('模拟本机队列暂时不可用')
        with patch.dict(journal.destinations, {self.session.target:unavailable}):
            try:
                self.mobile('confirm', requestId=rid)
            except OSError:
                pass
        ident = self.portal.requests[rid].event.id
        self.assertEqual('check', self.mobile('receipt', requestId=rid)['state'])
        journal.recover(self.hub.primary.enqueue, ident=ident)
        self.assertEqual('queued', self.mobile('receipt', requestId=rid)['state'])
        job = self.running(rid)
        self.assertEqual(ident, job['id'])
        self.session.check_input(job)
        self.assertNotIn(SECRET, str(self.read()))
        self.desktop('revoke', id=self.device)
        with self.assertRaises(PermissionError):
            self.session.check_input(job)

    def test_codex_rechecks_device_after_committing_queue_before_turn(self):
        rid = self.request()
        self.mobile('confirm', requestId=rid)
        ident = self.portal.requests[rid].event.id
        session = self.session
        database = session.db
        with database() as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (ident,)).fetchone()
        session.check_input(job)
        with self.assertRaises(PermissionError):
            session.process_job(job, session.settings())
        session.agent_bridge = dict(url='http://127.0.0.1:1', token='simulation')
        revoked = []

        @contextmanager
        def revoke_on_commit():
            with database() as db:
                yield db
            with database() as db:
                state = db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()[0]
            if state == 'running' and not revoked:
                revoked.append(True)
                self.desktop('revoke', id=self.device)

        with patch.object(session, 'db', revoke_on_commit), patch.object(session, 'prepare_thread'), \
                patch.object(session, 'rpc') as rpc:
            with self.assertRaises(PermissionError):
                session.process_job(job, session.settings())
            rpc.assert_not_called()
        self.assertEqual([True], revoked)
        with database() as db:
            self.assertEqual('failed', db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()[0])

    def test_drafts_require_computer_even_with_exact_text(self):
        self.connect(False)
        req = self.mobile('prepare', text=TEXT)
        self.assertEqual(req['kind'], 'draft')
        self.assertEqual([], self.desktop('status')['drafts'])
        rid = req['requestId']
        self.assertEqual('draft', self.mobile('confirm', requestId=rid)['state'])
        self.assertEqual([], self.desktop('status', DEFAULT)['drafts'])
        with self.assertRaises(ConfigurationConflict):
            self.desktop('take', DEFAULT, id=rid)
        self.assertEqual(TEXT, self.desktop('take', id=rid)['text'])
        self.assertEqual('taken', self.mobile('receipt', requestId=rid)['state'])
        tab = browser_tab.set('b'*32)
        try:
            self.assertEqual([], self.desktop('status')['drafts'])
            for action in ('take','finishTake','dismiss'):
                with self.assertRaises(ConfigurationConflict):
                    self.desktop(action, id=rid)
        finally:
            browser_tab.reset(tab)
        self.assertTrue(self.desktop('status')['drafts'][0]['taken'])
        self.assertEqual(TEXT, self.desktop('take', id=rid)['text'])
        self.desktop('finishTake', id=rid)
        with self.assertRaises(ConfigurationConflict):
            self.desktop('take', id=rid)
        self.assertEqual('closed', self.mobile('receipt', requestId=rid)['state'])
        with self.session.db() as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM jobs').fetchone()[0])

    def test_replacement_withdrawal_and_expiration_do_not_submit(self):
        rid = self.request()
        new = self.mobile('prepare', text=TEXT+'，同时重试')
        self.assertEqual('draft', new['kind'])
        self.assertEqual('expired', self.mobile('confirm', requestId=rid)['state'])
        self.mobile('confirm', requestId=new['requestId'])
        self.mobile('withdraw', requestId=new['requestId'])
        self.assertEqual([], self.desktop('status')['drafts'])
        later = self.mobile('prepare', text=TEXT)['requestId']
        self.portal.requests[later].expires = 0
        with self.assertRaises(DeviceError):
            self.mobile('confirm', requestId=later)
        self.assertEqual('expired', self.mobile('receipt', requestId=later)['state'])
        with self.session.db() as db:
            self.assertEqual(1, db.execute('SELECT count(*) FROM jobs').fetchone()[0])

    def test_request_stays_with_selected_original_and_device(self):
        rid = self.request()
        ref = self.portal.requests[rid].reference['id']
        new = self.original('two')
        self.assertNotEqual(new, ref)
        job = self.running(rid)
        self.assertEqual(ref, json.loads(job['event'])['data']['reference'])
        self.connect()
        self.assertEqual('expired', self.mobile('receipt', requestId=rid)['state'])
        with self.assertRaises(DeviceError):
            self.mobile('confirm', requestId=rid)
        with self.assertRaises(PermissionError):
            self.portal.mobile('https://different.example.test', self.token, dict(action='status'))

    def test_result_requires_tool_evidence(self):
        rid = self.request()
        job = self.running(rid)
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (job['id'],))
        self.assertEqual('check', self.mobile('receipt', requestId=rid)['state'])
        self.assertFalse(self.mobile('cue', requestId=rid)['text'])

    def test_revocation_blocks_queued_job_and_tool_and_ends_access(self):
        rid = self.request()
        job = self.running(rid)
        self.desktop('revoke', id=self.device)
        with self.assertRaises(PermissionError):
            self.mobile('receipt', requestId=rid)
        with self.assertRaises(PermissionError):
            self.session.check_input(job)
        with self.assertRaises(PermissionError):
            self.read()

    def test_disabled_secretary_only_allows_drafts(self):
        doc = self.cfg.read()
        doc['secretary']['enabled'] = False
        self.cfg.save(doc)
        state = self.desktop('status')
        self.assertFalse(state['queryEnabled'])
        self.assertEqual([], state['queries'])
        with self.assertRaisesRegex(ConfigurationConflict, '启用秘书'):
            self.connect()
        self.desktop('approve', id=self.device, code=self.mobile('status')['code'])
        self.assertEqual('ready', self.mobile('status')['phase'])
        self.assertEqual('draft', self.mobile('prepare', text=TEXT)['kind'])

    def test_preview_stops_if_subscription_changes_during_read(self):
        from integrations import voice_queries
        self.connect()
        self.original()
        latest = voice_queries.latest
        def disable_during_lookup(*args):
            result = latest(*args)
            doc = self.cfg.read()
            doc['subscriptions'][-1]['enabled'] = False
            self.cfg.save(doc)
            return result
        with patch.object(voice_queries, 'latest', disable_during_lookup), self.assertRaises(PermissionError):
            self.mobile('prepare', text=TEXT)
        self.assertEqual({}, self.portal.requests)

    def test_stop_during_authorization_history_read(self):
        rid = self.request()
        job = self.running(rid)
        for _ in range(2):
            doc = self.cfg.read()
            doc['secretary']['developerInstructions'] += '。'
            self.cfg.save(doc)
        previous = self.cfg.journal.revision
        def disable_before_return(number):
            doc = self.cfg.read()
            if doc['subscriptions'][-1]['enabled']:
                doc['subscriptions'][-1]['enabled'] = False
                self.cfg.save(doc)
            return previous(number)
        with patch.object(self.cfg.journal, 'revision', disable_before_return), self.assertRaises(PermissionError):
            self.session.check_input(job)
        self.assertTrue(self.desktop('status')['devices'][0]['invalid'])

    def test_expiry_during_receipt_lookup_prevents_submission(self):
        rid = self.request()
        job = self.running(rid)
        original = self.portal._routed
        def expire(req):
            result = original(req)
            req.expires = 0
            return result
        with patch.object(self.portal, '_routed', expire), self.assertRaises(PermissionError):
            self.session.check_input(job)
        self.assertNotIn(rid, self.portal.requests)

    def test_reassignment_after_queue_does_not_transfer_permission(self):
        rid = self.request()
        job = self.running(rid)
        doc = self.cfg.read()
        doc['team']['assignments'].pop('target')
        self.cfg.save(doc, team_change=True)
        with self.assertRaises(PermissionError):
            self.session.check_input(job)
        with self.assertRaises(PermissionError):
            self.read()
        with self.assertRaises(PermissionError):
            self.mobile('receipt', requestId=rid)
        self.assertEqual([], self.desktop('status')['queries'])

    def test_restart_invalidates_pairing_without_moving_the_job(self):
        rid = self.request()
        job = self.running(rid)
        self.portal.close()
        self.cfg.voice = VoicePortal(self.cfg, self.hub, port=0)
        self.addCleanup(self.cfg.voice.close)
        with self.assertRaises(PermissionError):
            self.cfg.voice.mobile(ORIGIN, self.token, dict(action='receipt', requestId=rid))
        with self.assertRaises(PermissionError):
            self.session.check_input(job)
        self.assertEqual(self.session.target, self.cfg.journal.target_for(job['id']))

    def test_old_revision_changed_and_missing_original(self):
        self.connect()
        with self.assertRaises(DeviceError):
            self.mobile('prepare', text=TEXT)
        self.original()
        rid = self.mobile('prepare', text=TEXT)['requestId']
        doc = self.cfg.read()
        doc['secretary']['developerInstructions'] = '新规则'
        self.cfg.save(doc)
        with self.assertRaises(DeviceError):
            self.mobile('confirm', requestId=rid)

    def test_query_shape_and_phone_grant(self):
        doc = self.cfg.read()
        for field, value in [('tools', [TOOL,'get_agent_result']), ('delivery','self')]:
            invalid = deepcopy(doc)
            invalid['subscriptions'][-1][field] = value
            with self.assertRaises(ValueError):
                validate_config(invalid)
        with self.assertRaises(ValueError):
            self.desktop('addQuery', DEFAULT, targetId='target', name='未分配', phrases=TEXT)
        with self.assertRaises(ValueError):
            self.desktop('addQuery', targetId='target', name='重复', phrases='a|a')
        self.connect(False)
        with self.assertRaises(PermissionError):
            self.mobile('transcribe', consent=True)
        with self.assertRaises(DeviceError):
            self.mobile('approve', queryId=self.query)
        with self.assertRaises(DeviceError):
            self.mobile('prepare', text='a'*801)

    def test_no_reviving_a_grant_by_switching_away_and_back(self):
        rid = self.request()
        job = self.running(rid)
        for enabled in (False, True):
            doc = self.cfg.read()
            doc['subscriptions'][-1]['enabled'] = enabled
            self.cfg.save(doc)
        with self.assertRaises(PermissionError):
            self.session.check_input(job)
        self.assertTrue(self.desktop('status')['devices'][0]['invalid'])
        with self.assertRaises(PermissionError):
            self.read()

    def test_changed_payload_never_enters_queue(self):
        rid = self.request()
        with self.assertRaises(DeviceError):
            self.mobile('confirm', requestId=rid, text='更改授权内容')
        with self.session.db() as db:
            self.assertEqual(1, db.execute('SELECT count(*) FROM jobs').fetchone()[0])

    def test_configured_mapping_and_number_without_raw_title_or_details(self):
        import guide
        plan = json.loads((guide.ROOT / 'examples/voice.json').read_text('utf-8'))
        plan['sources'][-1]['config']['stateLabels'] = '{"failed":"原信号需要跟进"}'
        draft = guide.prepare(self.cfg.read(), plan)
        guide.inspect_plan(draft, plan)
        self.cfg.save(draft)
        self.query = plan['subscriptions'][-1]['id']
        self.connect(role=DEFAULT)
        data = plan['samples'][0]['event']
        now = datetime.now(timezone.utc)
        data['data']['title'] = SECRET
        event = make_event(plan['sources'][0], data['type'], 'example', now.isoformat(), now, data['data'])
        self.cfg.journal.route(self.cfg.read(), event, self.hub.primary.enqueue)
        self.session = self.hub.primary
        req = self.mobile('prepare', text=plan['sources'][-1]['config']['phrases'].split('|')[0])
        self.assertIn('#42', req['label'])
        self.assertNotIn(SECRET, str(req))
        self.running(req['requestId'])
        result = self.read()
        self.assertIn('原信号需要跟进', result['status'])
        for value in [SECRET, 'abc123', 'failed', 'example.invalid']:
            self.assertNotIn(value, str(result))
        with self.assertRaises(ValueError):
            draft['sources'][-1]['config']['stateLabels'] = '{"failed":"<不允许>"}'
            validate_config(draft)

    def test_bridge_roundtrip_only_one_local_draft(self):
        from web.audio_bridge import DraftBridge
        self.desktop('invite', origin=BRIDGE)
        with self.assertRaises(DeviceError):
            self.desktop('invite', DEFAULT, origin=BRIDGE)
        self.assertIsNone(self.portal.listener)
        with patch.dict(os.environ, CYBER_SECRETARY_QWEN_PORT=str(self.portal.bridge_port)):
            bridge = DraftBridge()
            msg = bridge.execute('connect')
            pending = self.desktop('status')['pending'][0]
            self.assertIn(pending['code'], msg)
            with self.assertRaises(ValueError):
                self.desktop('approve', id=pending['id'], code=pending['code'], queryId=self.query)
            self.desktop('approve', id=pending['id'], code=pending['code'])
            self.assertIn('只能', bridge.execute('connect'))
            self.assertIn('秘书乙', bridge.execute('connect'))
            with self.assertRaises(DeviceError):
                self.desktop('invite', DEFAULT, origin=BRIDGE)
            self.assertIn('尚未派单', bridge.execute('draft', TEXT))
            self.assertIn('尚未派单', bridge.execute('draft', TEXT))
            drafts = self.desktop('status')['drafts']
            self.assertEqual(1, len(drafts))
            self.desktop('take', id=drafts[0]['id'])
            self.assertIn('已由电脑领取', bridge.execute('progress'))
            self.desktop('finishTake', id=drafts[0]['id'])
            self.assertIn('已由电脑处理', bridge.execute('progress'))
            self.desktop('revoke', id=pending['id'])
            self.assertIn('没有有效配对', bridge.execute('progress'))
            self.assertFalse(bridge.token)

    def test_only_companion_is_served_on_device_port(self):
        for value in ('http://phone.example.test','https://phone.example.test/other',''):
            with self.assertRaises(ValueError):
                trusted_origin(value, 12345)
        self.connect()
        self.assertEqual('127.0.0.1', self.portal.listener.server_address[0])
        for page, code in [('/',200),('/app.js',200),('/api/workspace',404)]:
            conn = HTTPConnection('127.0.0.1', self.portal.port, timeout=5)
            try:
                conn.request('GET', page)
                response = conn.getresponse()
                self.assertEqual(code, response.status)
                self.assertEqual('no-store', response.getheader('Cache-Control'))
                self.assertNotIn(self.token.encode(), response.read())
            finally:
                conn.close()

    def test_local_mcp_has_three_draft_tools_and_a_separate_port(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        # 使用安装包时，始终核对包内的桥接脚本。
        from web import phone
        script = Path(phone.__file__).with_name('audio_bridge.py')
        self.desktop('invite', origin=ORIGIN)
        self.desktop('invite', origin=BRIDGE)
        self.assertNotEqual(self.portal.port, self.portal.bridge_port)
        params = StdioServerParameters(command=sys.executable, args=['-I','-B',str(script)],
                                       env={'CYBER_SECRETARY_QWEN_PORT':str(self.portal.bridge_port)})

        async def check():
            async with asyncio.timeout(60), stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    names = {item.name for item in (await client.list_tools()).tools}
                    self.assertEqual(names, {'voice_connect','voice_progress','voice_draft'})
                    reply = await client.call_tool('voice_connect', {})
                    pending = self.desktop('status')['pending'][0]
                    self.assertIn(pending['code'], reply.content[0].text)
                    self.desktop('approve', id=pending['id'], code=pending['code'])
                    receipt = await client.call_tool('voice_draft', {'text':TEXT})
                    self.assertIn('尚未派单', receipt.content[0].text)
                    self.assertEqual(1, len(self.desktop('status')['drafts']))
                    again = await client.call_tool('voice_progress', {})
                    self.assertEqual(receipt.content[0].text, again.content[0].text)

        asyncio.run(check())
