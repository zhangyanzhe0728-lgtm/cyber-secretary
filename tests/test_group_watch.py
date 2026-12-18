"""钉钉向导的所有外部响应为合成数据，试配、真实路由、保存、送达核验使用项目服务。"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import threading
from unittest.mock import patch

from configuration import ConfigStore, ConfigurationConflict, initial_config
from events.routing import DurableBus
from integrations import dingtalk_access
from copy import deepcopy
from integrations.dingtalk_streams import DingTalkStreams
from integrations.setup_plan import compile_request
from web.workspace import workspace

if __package__:
    from .test_setup import ConversationCase
    from .directory_fixture import Directory
else:
    from test_setup import ConversationCase
    from directory_fixture import Directory


class GroupWatch(ConversationCase):
    def setUp(self):
        super().setUp()
        self.directory_mock = Directory()
        self.addCleanup(self.directory_mock.mocks().close)
        self.addCleanup(self.reviews.connections.close)
        self.access = self.reviews.connections.adapters['dingtalk']

    def connect(self, **fields):
        self.turn()
        self.assertIn('group-inbox', self.call('inspect_setup')['connectionGuides'])
        result = self.preview(mode='connect', guide=fields.pop('guide','group-inbox'), **fields)
        self.assertEqual(result['status'], 'connection_required')
        self.card = self.finish()
        return self.card

    def step(self, action, card=None, **fields):
        data = dict(op='setupConnection', id=(card or self.card)['id'], action=action,
                    threadId=self.session.thread_id)
        return workspace(data | fields, self.store, self.session, self.agents, None)

    def authorize(self, action='authorize'):
        self.step(action, consent=True)
        self.access.worker.join(timeout=3)
        state = self.step('status')
        if state['stage'] == 'ready':
            self.account, self.other = [a['id'] for a in state['items']]
            self.selection = dict(account=self.account, group='c-101', senders=['u-01'],
                                  action='todos', condition='both', keywords=['上线', '延期'])
        return state

    def ready(self):
        self.connect()
        self.assertEqual(self.authorize()['stage'], 'ready')
        return self.propose()

    def propose(self, **changes):
        response = self.step('preview', selection=self.selection | changes)
        card = self.reviews.visible(self.session)
        self.assertEqual(response['id'], card['id'])
        self.assertEqual(card['mode'], 'guided')
        self.assertEqual(card['blockers'], [])
        return card

    def test_consent_before_install_and_queries_no_data_in_model(self):
        self.directory_mock.installed = self.directory_mock.logged_in = False
        card = self.connect(prefill=dict(senders=['程诺'], condition='both', keywords=['上线']))
        self.assertFalse(card['access']['installed'])
        self.assertEqual(card['prefill']['senders'], ['程诺'])
        self.assertEqual(self.step('status')['stage'], 'initial')
        for args in ({}, dict(consent=False), dict(consent=1), dict(consent=True, profile='demo:a')):
            with self.assertRaises(ValueError):
                self.step('authorize', **args)
        with self.assertRaises(PermissionError):
            self.step('lookup', directory='groups', parents=dict(accounts='demo:a'))
        with self.assertRaises(ValueError):
            self.decision(card)
        self.assertFalse(self.directory_mock.calls)
        state = self.authorize()
        self.assertEqual(state['stage'], 'ready')
        self.assertEqual(self.directory_mock.calls.count('install'), 1)
        self.assertEqual(self.directory_mock.calls.count('login'), 1)
        self.assertNotIn('demo:a', json.dumps(state))
        self.assertNotIn('stream', self.directory_mock.calls)
        plan = self.propose()
        self.assertNotIn('demo:a', json.dumps(plan))
        recent = self.reviews.recent(self.session.thread_id)
        self.assertEqual(recent['previousRequest'], dict(mode='connect', guide='group-inbox'))
        self.assertFalse(self.store.read()['dingtalk']['accounts'])

    def test_existing_account_group_isolation_and_partial_results(self):
        self.connect()
        self.authorize()
        self.assertNotIn('install', self.directory_mock.calls)
        self.assertNotIn('login', self.directory_mock.calls)
        self.directory_mock.partial = True
        result = self.step('lookup', directory='groups', parents=dict(accounts=self.account))
        self.assertEqual([g['id'] for g in result['items']], ['c-101', 'c-202'])
        self.assertEqual([g['count'] for g in result['items']], [32, 8])
        self.assertFalse(result['complete'])
        people = self.step('lookup', directory='members', parents=dict(accounts=self.account, groups='c-101'))
        self.assertEqual(sum(p['name'] == '陈晨' for p in people['items']), 2)
        self.assertFalse(people['complete'])
        with self.assertRaises(ValueError):
            self.step('lookup', directory='members', parents=dict(accounts=self.other, groups='c-101'))
        with self.assertRaises(ValueError):
            self.propose(group='c-202')
        with self.assertRaises(ValueError):
            self.propose(group='private')
        self.directory_mock.mismatch = True
        with self.assertRaises(RuntimeError):
            self.step('lookup', directory='groups', parents=dict(accounts=self.account))
        self.assertFalse(self.store.read()['dingtalk']['accounts'])

    def test_login_failure_retry_and_safe_errors(self):
        self.directory_mock.logged_in = self.directory_mock.login_result = False
        self.connect()
        self.assertEqual(self.authorize()['stage'], 'error')
        self.directory_mock.login_result = True
        self.assertEqual(self.authorize('login')['stage'], 'ready')
        with patch.object(dingtalk_access, 'conversation_directory', side_effect=RuntimeError('secret-result')):
            with self.assertRaisesRegex(RuntimeError, '无法读取') as caught:
                self.step('lookup', directory='groups', parents=dict(accounts=self.account))
            self.assertNotIn('secret-result', str(caught.exception))
        self.step('stop')
        self.assertEqual(self.step('status')['stage'], 'initial')
        with self.assertRaises(PermissionError):
            self.propose()

    def test_no_parallel_install_cancel_never_opens_login(self):
        self.directory_mock.installed = self.directory_mock.logged_in = False
        self.connect()
        gate = threading.Event()
        with patch.object(dingtalk_access, 'install', side_effect=lambda: gate.wait(3)) as install:
            self.step('authorize', consent=True)
            self.assertEqual(self.step('authorize', consent=True)['stage'], 'installing')
            self.decision(self.card, action='cancel')
            gate.set()
            self.access.worker.join(timeout=3)
            self.assertEqual(install.call_count, 1)
        self.assertNotIn('login', self.directory_mock.calls)
        self.assertEqual(self.reviews.visible(self.session)['state'], 'cancelled')

    def test_invalid_inputs_never_make_a_plan(self):
        self.connect()
        self.authorize()
        for fields in (dict(audience='all'), dict(senders=[]), dict(senders=['u-01', 'u-01']),
                       dict(action='send_to_group'), dict(condition='any'), dict(keywords=['  ']),
                       dict(keywords=['A'*61]), dict(keywords=[]), dict(group='unavailable'),
                       dict(profile='demo:a'), dict(permissions='all'), dict(action={})):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.propose(**fields)
        doc = self.store.read()
        for fields in (dict(mode='guided', connector='dingtalk', selection=self.selection),
                       dict(mode='connect', connector='dingtalk', prefill=dict(profile='demo:a')),
                       dict(mode='connect', connector='dingtalk', prefill=dict(action='external'))):
            with self.assertRaises(ValueError):
                compile_request(doc, dict(baseRevision=doc['revision'], **fields))
        self.assertEqual(self.reviews.visible(self.session)['id'], self.card['id'])

    def test_recheck_permission_scope_before_commit_and_old_card_invalid(self):
        proposal = self.ready()
        self.assertEqual([x['reason'] for x in proposal['cases']], ['', '未 @我', '没有关键词', '未选成员'])
        with self.assertRaises(ConfigurationConflict):
            self.decision(self.card)
        with self.assertRaises(ValueError):
            self.decision(proposal, selection={})
        self.directory_mock.left = True
        with self.assertRaises(ValueError):
            self.decision(proposal)
        self.directory_mock.left = False
        self.directory_mock.alias = '新名称'
        with self.assertRaises(ConfigurationConflict):
            self.decision(proposal)
        self.directory_mock.logged_in = False
        with self.assertRaises(ValueError):
            self.decision(proposal)
        self.assertEqual(self.store.read()['revision'], 2)

    def test_edit_and_double_confirm_restart_duplicate_and_pause(self):
        original = self.ready()
        self.step('edit', original)
        self.card = self.reviews.visible(self.session)
        self.assertEqual(self.card['restore'], self.selection)
        with self.assertRaises(ConfigurationConflict):
            self.decision(original)
        self.selection.pop('keywords')
        changed = self.propose(condition='any', senders='all', action='reply')
        self.assertEqual([case['reason'] for case in changed['cases']], ['', '其他群'])
        self.store = ConfigStore(self.store.path)
        self.addCleanup(self.store.setup.connections.close)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.decision, [changed, changed]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['savedRevision'], 3)
        document = self.store.read()
        self.assertEqual(document['dingtalk']['accounts'][0]['profile'], 'demo:a')
        sub = document['subscriptions'][-1]
        self.assertEqual(sub['delivery'], 'internal')
        self.assertEqual(sub['tools'], ['send_inbox_message'])
        self.assertEqual(sub['autoTools'], sub['tools'])
        self.assertIn('草稿', sub['rules'][-1]['rules'][-1])
        with self.assertRaisesRegex(ValueError, '已有订阅'):
            guide = self.store.setup.connections.library.load('group-inbox')
            values = changed['selection']
            guide.compile(document, values, dingtalk_access.resolve(guide.collect(values)['directory']))
        self.step('pause', changed)
        pause = self.store.setup.visible(self.session)
        self.assertEqual(pause['mode'], 'pause')
        self.assertTrue(self.store.read()['subscriptions'][-1]['enabled'])
        self.decision(pause)
        self.assertFalse(self.store.read()['subscriptions'][-1]['enabled'])

    def test_new_owner_or_config_change_during_lookup_invalidates_selection(self):
        proposal = self.ready()
        resolve = dingtalk_access.resolve

        def change(selection):
            scope = resolve(selection)
            self.store.save(self.store.read())
            return scope

        with patch.object(dingtalk_access, 'resolve', side_effect=change):
            with self.assertRaises(ConfigurationConflict):
                self.decision(proposal)
        self.assertEqual(self.reviews.visible(self.session)['state'], 'stale')
        self.connect()
        self.authorize()
        self.turn()
        with self.assertRaises(ConfigurationConflict):
            self.propose()
        self.assertFalse(self.store.read()['dingtalk']['accounts'])

    def test_only_local_browser_can_start_authorization(self):
        self.connect()
        port = self.server.server_port
        headers = {'Content-Type':'application/json', 'X-Event-Config':'1', 'Origin':f'http://127.0.0.1:{port}',
                   'Sec-Fetch-Site':'same-origin'}
        data = dict(op='setupConnection', id=self.card['id'], threadId=self.session.thread_id,
                    action='authorize', consent=True)
        for extra in ({'Authorization':'Bearer test-bridge'}, {'Sec-Fetch-Site':'cross-site'}, {'Origin':''}):
            client = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                client.request('POST', '/api/workspace', json.dumps(data), headers | extra)
                response = client.getresponse()
                response.read()
                self.assertEqual(response.status, 403)
            finally:
                client.close()
        self.assertFalse(self.directory_mock.calls)

    def test_runtime_matches_actual_scope_deduplicates_and_tracks_first_inbox(self):
        proposal = self.ready()
        self.decision(proposal)
        doc = self.store.read()
        sub = doc['subscriptions'][-1]
        seen = []
        streams = DingTalkStreams()
        streams.apply(doc, DurableBus(self.store, seen.append))
        receiver, = streams.receivers.values()
        when = '2030-01-01T10:00:00Z'
        push = dict(type='user_im_message_receive_at', conversation_id='c-101', message_id='101',
                    event_time=when, sender_open_dingtalk_id='u-01', content='预计延期')
        for change in (dict(sender_open_dingtalk_id='u-03'), dict(type='user_im_message_receive_group_all'),
                       dict(conversation_id='c-202'), dict(message_id='102', content='时间未定')):
            receiver.receive(push | change, when)
        self.assertFalse(seen)
        self.assertEqual(self.reviews.visible(self.session)['progress'], dict(event=None, letter=None))
        receiver.receive(push, when)
        receiver.receive(push, when)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.reviews.visible(self.session)['progress'], dict(event='queued', letter=None))
        args = dict(kind='notice', requestKey=seen[0].id, caseKey=seen[0].id, purpose='group-watch',
                    title='示例群提醒', body='请核对进度。')
        self.store.mailbox.send('unrelated', seen[0].id, seen[0].sourceId, args)
        self.assertIsNone(self.reviews.visible(self.session)['progress']['letter'])
        receipt = self.store.mailbox.send(sub['id'], seen[0].id, seen[0].sourceId, args)
        self.assertEqual(self.reviews.visible(self.session)['progress']['letter'], receipt['messageId'])
        self.step('pause', proposal)
        self.decision(self.reviews.visible(self.session), action='cancel')
        resumed = self.reviews.visible(self.session)
        self.assertEqual(resumed['progress']['letter'], receipt['messageId'])
        self.assertNotEqual(resumed['id'], proposal['id'])
        self.step('pause', resumed)
        self.decision(self.reviews.visible(self.session))
        streams.apply(self.store.read(), DurableBus(self.store, seen.append))
        self.assertFalse(streams.receivers)

    def test_later_receipt_does_not_mask_first_delivery_failure(self):
        proposal = self.ready()
        self.decision(proposal)
        doc = self.store.read()
        sub = doc['subscriptions'][-1]
        streams = DingTalkStreams()
        streams.apply(doc, DurableBus(self.store, lambda event:None))
        receiver, = streams.receivers.values()
        when = '2030-01-01T10:00:00Z'
        def example(mid):
            return receiver.from_push(dict(type='user_im_message_receive_at', conversation_id='c-101',
                message_id=mid, event_time=when, sender_open_dingtalk_id='u-01', content='预计延期'), when)
        def unavailable(event):
            raise RuntimeError('模拟本机入队失败')
        with self.assertRaisesRegex(RuntimeError,'入队失败'):
            self.store.journal.route(doc, example('first'), unavailable)
        second = example('second')
        self.store.journal.route(doc, second, lambda event:None)
        self.assertEqual(self.reviews.visible(self.session)['progress'], dict(event='failed', letter=None))
        args = dict(kind='notice', requestKey=second.id, caseKey=second.id, purpose='group-watch',
                    title='后续消息', body='下一条已处理。')
        receipt = self.store.mailbox.send(sub['id'], second.id, second.sourceId, args)
        self.assertEqual(self.reviews.visible(self.session)['progress'],
                         dict(event='failed', letter=receipt['messageId'], later=True))

    def test_guide_catalog_and_form_never_carry_directory_ids_or_permission_overrides(self):
        library = self.reviews.connections.library
        catalog = library.catalog()
        self.assertEqual(set(catalog), {'group-inbox'})
        self.assertNotIn('account', catalog['group-inbox']['prefill'])
        self.assertNotIn('subscription', catalog['group-inbox'])
        self.assertNotIn('demo:a', json.dumps(catalog))
        guide = library.load('group-inbox')
        option = guide.form()['sections'][1]['fields'][0]['options'][0]
        self.assertEqual(set(option), {'id','label'})
        library.local.mkdir()
        local = library.local / 'group-inbox.json'
        for mutate in ('duplicate','future','tool','source','missing','optional','hidden','command'):
            doc = deepcopy(guide.body)
            fields = doc['sections'][0]['fields']
            if mutate=='duplicate':
                fields[0]['name']='senders'
            elif mutate=='future':
                fields[0]['when']={'condition':['any']}
            elif mutate=='tool':
                doc['sections'][1]['fields'][1]['options'][0]['tools']=['other']
            elif mutate=='source':
                doc['sections'][1]['fields'][0]['options'][0]['source']['accountId']='demo:a'
            elif mutate=='missing':
                fields.pop()
            elif mutate=='optional':
                fields[-1]['optional']=True
            elif mutate=='hidden':
                doc['sections'].reverse()
                fields[-1]['when']={'condition':['any']}
            else:
                doc['command']='invalid'
            local.write_text(json.dumps(doc),encoding='utf-8')
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                library.load('group-inbox')
        self.assertFalse(self.directory_mock.calls)

    def test_all_templates_use_one_source_and_immutable_original(self):
        self.connect()
        self.authorize()
        guide = self.reviews.connections.library.load('group-inbox')
        scope = dingtalk_access.resolve(guide.collect(self.selection)['directory'])
        for condition in ('mention','keyword','both','any'):
            for action in ('notice','todos','reply'):
                selection = self.selection | dict(action=action, condition=condition)
                if condition in ('mention','any'):
                    selection.pop('keywords')
                original = initial_config()
                result, review = guide.compile(original, selection, scope)
                self.assertEqual(original, initial_config())
                self.assertEqual(len(result['sources']), len(original['sources']) + 1)
                self.assertFalse(review['blockers'])
                self.assertIn('命中', result['subscriptions'][-1]['rules'][0]['rules'][0])
                self.assertEqual(bool(result['sources'][-1]['config']['conversations'][0]['onlyAtMe']), condition in ('mention','both'))

    def test_config_only_changes_questions_order_dependencies_matching_and_delivery(self):
        if __package__:
            from .directory_fixture import alternative_guide
        else:
            from directory_fixture import alternative_guide
        library = self.reviews.connections.library
        library.local.mkdir()
        path = library.local / 'digest.json'
        guide = alternative_guide()
        path.write_text(json.dumps(guide), encoding='utf-8')
        self.connect(guide='digest', prefill=dict(layout='detail'))
        self.authorize()
        form = self.card['form']
        self.assertEqual([p['title'] for p in form['sections']], ['整理方式','追问','选群与成员','关键词'])
        values = dict(input_accounts=self.account, input_groups='c-101', input_members=['u-01'],
                      layout='detail', terms=['方案','验收'])
        with self.assertRaisesRegex(ValueError, '关注点'):
            self.step('preview', selection=values)
        with self.assertRaisesRegex(ValueError, '隐藏'):
            self.step('preview', selection=values | dict(layout='short', topic='旧答案'))
        self.step('preview', selection=values | dict(topic='只列出时间。'))
        proposal = self.reviews.visible(self.session)
        self.assertIn('关键词不全', [c['reason'] for c in proposal['cases']])
        self.assertIn('未 @我', proposal['intake'])
        self.assertEqual(proposal['steps'], ['连接钉钉','整理方式','追问','选群与成员','关键词','试配确认'])
        path.write_text(json.dumps(guide | dict(name='重新配置')), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '引导配置已变化'):
            self.decision(proposal)
        path.write_text(json.dumps(guide), encoding='utf-8')
        self.decision(proposal)
        path.write_text('{"enabled":false}', encoding='utf-8')
        self.assertEqual(library.catalog()['digest'], dict(unavailable=True))
        doc = self.store.read()
        sub = doc['subscriptions'][-1]
        self.assertEqual(sub['tools'], [])
        self.assertEqual(sub['autoTools'], [])
        self.assertEqual(sub['rules'][-1]['rules'], ['按关注点整理要点。','只列出时间。'])
        self.assertEqual(sub['match']['data.content'], dict(op='contains_all',keywords=['方案','验收']))
        self.assertEqual(sub['delivery'], 'internal')
        self.assertNotIn('guide', sub)
        seen = []
        streams = DingTalkStreams()
        streams.apply(doc, DurableBus(self.store, seen.append))
        receiver, = streams.receivers.values()
        when = '2030-01-01T10:00:00Z'
        push = dict(type='user_im_message_receive_group_all', conversation_id='c-101', message_id='101',
                    event_time=when, sender_open_dingtalk_id='u-01', content='方案更新')
        receiver.receive(push, when)
        self.assertFalse(seen)
        receiver.receive(push | dict(message_id='102',content='验收方案'), when)
        self.assertEqual(len(seen), 1)

    def test_no_guide_no_business_preset_and_untrusted_inputs(self):
        self.turn()
        self.preview(mode='connect', connector='dingtalk')
        self.card = self.finish()
        self.assertNotIn('form', self.card)
        with self.assertRaises(ValueError):
            self.step('authorize',consent=True)
        self.assertFalse(self.directory_mock.calls)
        library = self.reviews.connections.library
        guide = library.load('group-inbox')
        for name in ('../secrets','..','unknown','C:/files',{},None):
            with self.assertRaises(ValueError):
                library.load(name)
        for hints in (dict(profile='demo:a'),dict(account='demo:a'),dict(condition='both',keywords=['上线、延期']),
                      dict(condition='any',keywords=['上线']),dict(action='group')):
            with self.assertRaises(ValueError):
                guide.collect(hints, hints=True)
        library.local.mkdir()
        for change in (dict(delivery='group'),dict(autoTools=['other']),dict(tools=['reply_dingtalk_message']),
                       dict(match=dict(type='owner.message')),dict(profile='demo:a')):
            altered = deepcopy(guide.body)
            altered['subscription'].update(change)
            (library.local / 'group-inbox.json').write_text(json.dumps(altered), encoding='utf-8')
            with self.assertRaises(ValueError):
                library.load('group-inbox')

    def test_source_reuse_order_nickname_and_all_keyword_conflicts(self):
        self.connect()
        self.authorize()
        guide = self.reviews.connections.library.load('group-inbox')
        s = self.selection | dict(senders=['u-02','u-01'], keywords=['上线'])
        scope = dingtalk_access.resolve(guide.collect(s)['directory'])
        original, _ = guide.compile(self.store.read(), s, scope)
        original['sources'][-1]['config']['conversations'][0]['senders'].reverse()
        original['sources'][-1]['name'] = '已有来源'
        updated = s | dict(senders=['u-01','u-02'],keywords=['延期','上线'])
        scope2 = dingtalk_access.resolve(guide.collect(updated)['directory'])
        merged, review = guide.compile(original, updated, scope2)
        self.assertEqual(merged['sources'], original['sources'])
        self.assertTrue(review['overlaps'])
        self.assertTrue(any(len(s['hits'])==2 for s in review['samples']))
        original['subscriptions'][-1]['delivery'] = 'ask'
        original['subscriptions'][-1]['autoTools'] = []
        for words in (['延期','上线'],['上线','延期'],['延期']):
            with self.assertRaisesRegex(ValueError,'冲突'):
                guide.compile(original,updated | dict(keywords=words),scope2)

    def test_replacing_owner_invalidates_download_before_login(self):
        self.directory_mock.installed = self.directory_mock.logged_in = False
        self.connect()
        started, gate = threading.Event(), threading.Event()
        def install():
            started.set()
            gate.wait(5)
        with patch.object(dingtalk_access, 'install', side_effect=install):
            self.step('authorize', consent=True)
            self.assertTrue(started.wait(2))
            self.connect()
            gate.set()
            self.access.worker.join(3)
        self.assertNotIn('login', self.directory_mock.calls)
        self.assertFalse(self.directory_mock.calls)
        self.assertEqual(self.authorize()['stage'], 'ready')

    def test_changed_or_disabled_guide_stops_pending_authorization(self):
        library = self.reviews.connections.library
        original = library.load('group-inbox').body
        library.local.mkdir()
        path = library.local / 'group-inbox.json'
        for user_stops in (True, False):
            with self.subTest(user_stops=user_stops):
                path.write_text(json.dumps(original), encoding='utf-8')
                self.directory_mock.installed = self.directory_mock.logged_in = False
                self.connect()
                begun, release = threading.Event(), threading.Event()
                def install():
                    begun.set()
                    release.wait(4)
                with patch.object(dingtalk_access, 'install', side_effect=install):
                    self.step('authorize', consent=True)
                    self.assertTrue(begun.wait(2))
                    changed = dict(enabled=False) if user_stops else (original | dict(name='改名'))
                    path.write_text(json.dumps(changed), encoding='utf-8')
                    if user_stops:
                        self.assertEqual(self.step('stop')['stage'], 'initial')
                    release.set()
                    self.access.worker.join(3)
                self.assertFalse(self.directory_mock.calls)
                self.assertEqual(self.step('status')['stage'], 'initial')
                with self.assertRaises(ValueError):
                    self.step('authorize', consent=True)

    def test_edit_restores_directories_only_with_original_login(self):
        proposal = self.ready()
        self.step('edit', proposal)
        self.card = self.reviews.visible(self.session)
        self.assertEqual(self.card['restore'], self.selection)
        self.authorize('login')
        after = self.reviews.visible(self.session)
        self.assertNotIn('restore', after)
        self.assertTrue(after['editing'])
        self.assertEqual(after['prefill'], dict(condition='both', keywords=['上线','延期'], action='todos'))
        self.assertNotEqual(after['access']['session'], self.card['access']['session'])

    def test_manual_subscription_comparison_with_renamed_or_unnamed_rules(self):
        self.connect()
        self.authorize()
        guide = self.reviews.connections.library.load('group-inbox')
        scope = dingtalk_access.resolve(guide.collect(self.selection)['directory'])
        base, _ = guide.compile(self.store.read(),self.selection | dict(keywords=['上线','Done']),scope)
        old = base['subscriptions'][-1]
        old['id'] = 'custom'
        del old['name']
        _, review = guide.compile(base,self.selection,scope)
        self.assertEqual(review['overlaps'], ['custom'])
        for grouped in (False, True):
            if grouped:
                old['match']['$groups'] = [dict(mode='any',rows=[
                    dict(path='data.content',value=old['match'].pop('data.content'))])]
            with self.subTest(grouped=grouped), self.assertRaisesRegex(ValueError,'已有订阅'):
                guide.compile(base,self.selection | dict(keywords=['done','上线','DONE']),scope)
        rows = [dict(path='data.content',value=dict(op='contains_any',keywords=[word])) for word in ['上线','Done']]
        old['match']['$groups'] = [dict(mode='any',rows=rows)]
        requested = self.selection | dict(keywords=['done','上线'])
        with self.assertRaisesRegex(ValueError,'已有订阅'):
            guide.compile(base,requested,scope)
        # 任一和全部不能误合并。同一范围的不同筛选仍然可用，提示可能同时命中。
        old['match']['$groups'][0]['mode'] = 'all'
        _, preview = guide.compile(base,requested,scope)
        self.assertEqual(preview['overlaps'], ['custom'])
        guide.body['sections'][1]['fields'][2]['match']['op'] = 'contains_all'
        with self.assertRaisesRegex(ValueError,'已有订阅'):
            guide.compile(base,requested,scope)
        old['match']['$groups'] = [dict(mode='any',rows=[row]) for row in rows]
        with self.assertRaisesRegex(ValueError,'已有订阅'):
            guide.compile(base,requested,scope)

    def test_mismatched_new_login_does_not_reuse_old_identity(self):
        self.connect()
        with patch.object(dingtalk_access,'_login',return_value='external:unknown'):
            self.assertEqual(self.authorize('login')['stage'],'error')
        self.assertFalse(any(c[0]=='chat' for c in self.directory_mock.calls))

    def test_dws_aliases_missing_records_and_tail_collisions(self):
        from integrations.dingtalk import conversation_directory, list_members
        payload = dict(result=dict(conversationList=[
            dict(openConversationId='room', conversationName='协作', singleChat=False),
            dict(openConversationId='room2', name='发布群', singleChat=False),
            dict(openConversationId='unknown', title='无法区分')],hasMore=False),
            paging=dict(sourceExhausted=True))
        with patch('integrations.dingtalk.run_cli', return_value=payload):
            entries, complete = conversation_directory(None)
            self.assertEqual([c['name'] for c,n in entries],['协作','发布群'])
            self.assertFalse(complete)
            payload['success']=False
            with self.assertRaises(RuntimeError):
                conversation_directory(None)
        people = dict(users=[dict(openDingtalkId='ok',name='同名'), dict(name='同名')],complete=True)
        with patch('integrations.dingtalk.run_cli',return_value=people):
            self.assertFalse(list_members(None,'room')['complete'])
        items = dingtalk_access._labels([dict(id='a999999',name='同名'),dict(id='b999999',name='同名')])
        self.assertNotEqual(items[0]['label'],items[1]['label'])
