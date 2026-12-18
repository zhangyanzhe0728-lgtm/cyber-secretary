"""用临时配置走真实的本人消息、工具授权、提问、试配和入队路径。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
from unittest.mock import patch

from configuration import ConfigStore, ConfigurationConflict
from events.impl.chat import OWNER_MESSAGE
from events.routing import DeliveryExpired
from main import main
from sessions.codex import CodexSession, PREVIOUS_SECRETARY_INSTRUCTIONS, SECRETARY_INSTRUCTIONS
from web.workspace import workspace

if __package__:
    from .test_setup import ConversationCase
else:
    from test_setup import ConversationCase


class Guidance(ConversationCase):
    choices = dict(mode='ask', question='纪要里想保留哪些内容？',
                   options=['待办','结论','负责人'], multiple=True)

    def ask(self, **extra):
        return self.call('propose_setup', baseRevision=self.store.read()['revision'], **(self.choices | extra))

    def question(self):
        self.turn()
        self.assertEqual(self.ask()['status'], 'awaiting_answer')
        self.assertIsNone(self.reviews.visible(self.session))
        return self.finish()

    def reply(self, card, **extra):
        request = dict(answerTo=card['id'], text='结论、负责人，注明截止时间', enable=False,
                       requestKey='choice-reply', threadId=self.session.thread_id,
                       revision=self.store.read()['revision'])
        with patch('sessions.codex.codex_command'):
            return self.owner(**(request | extra))

    def test_owner_rules_are_the_only_policy(self):
        self.turn(lookup=False)
        with self.assertRaises(PermissionError):
            self.call('inspect_setup',topic='weekly')
        with self.assertRaises(PermissionError):
            self.ask()
        rules = self.call('get_event_definition',type=OWNER_MESSAGE)['handlingRules']
        self.assertIn('接入事件源',str(rules))
        policy = ' '.join(next(x['rules'] for x in rules if x['title']=='配置向导'))
        self.assertIn('不重复创建',policy)
        self.assertIn('不追问、不弹卡、不试配',policy)
        self.assertIn('mode=ask',policy)
        self.assertIsNone(self.finish())
        doc = self.store.read()
        custom = dict(title='自定义',rules=['本次仅提供建议。'])
        doc.setdefault('eventHandlingRules',{})[OWNER_MESSAGE] = [custom]
        self.store.save(doc)
        self.turn(lookup=False)
        rules = self.call('get_event_definition',type=OWNER_MESSAGE)['handlingRules']
        self.assertEqual(rules[0],custom)
        self.assertNotIn('配置向导',[x['title'] for x in rules])
        instructions = self.session.thread_params(self.session.settings())['developerInstructions']
        self.assertNotIn('关键信息不足时向主人澄清',instructions)
        self.assertNotIn('结合引导更新后再试配',instructions)
        self.assertIn('按本轮事件处理规则决定是否澄清',instructions)
        self.assertIn('只有按本轮规则仍需配置时',instructions)
        state = self.call('inspect_setup')
        self.assertNotIn('instructions',state)
        self.assertNotIn('不适用时按实际需求澄清',str(state))
        self.assertIsNone(self.finish())

    def test_only_the_exact_old_default_is_upgraded_once(self):
        for suffix in ('','\n保留我的通用要求。'):
            with self.subTest(suffix=suffix):
                path = self.directory/('custom.json' if suffix else 'default.json')
                before = self.store.read()
                before['secretary']['developerInstructions'] = PREVIOUS_SECRETARY_INSTRUCTIONS+suffix
                before['eventHandlingRules'] = {OWNER_MESSAGE:[dict(title='个人要求',rules=['只给建议。'])]}
                path.write_text(json.dumps(before),'utf-8')
                store = ConfigStore(path)
                after = store.read()
                self.assertEqual(store.journal.revision(1),before)
                if not suffix:
                    before['secretary']['developerInstructions'] = SECRETARY_INSTRUCTIONS
                    before['revision'] += 1
                self.assertEqual(after,before)
                self.assertEqual(ConfigStore(path).read(),after)

    def test_occupied_port_does_not_upgrade_or_open_old_workspace(self):
        path = self.directory/'occupied'/'config.json'
        path.parent.mkdir()
        previous = self.store.read()
        previous['secretary']['developerInstructions'] = PREVIOUS_SECRETARY_INSTRUCTIONS
        original = json.dumps(previous).encode()
        path.write_bytes(original)
        argv = ['main.py','--config',str(path),'--port',str(self.server.server_port)]
        errors = io.StringIO()
        with patch('sys.argv',argv), patch('main.serve') as serve, redirect_stderr(errors):
            with self.assertRaises(SystemExit):
                main()
        serve.assert_not_called()
        self.assertIn('无法监听本机端口',errors.getvalue())
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(list(path.parent.iterdir()),[path])

    def test_local_note_is_discoverable_without_a_new_adapter_or_business_subscription(self):
        self.turn()
        before = self.store.read()
        folder = self.directory/'guides'/'knowledge'
        folder.mkdir(parents=True)
        note = folder/'equipment.md'
        note.write_text('# 设备归还\n只记录借用日期和归还日期。',encoding='utf-8')
        found = self.call('inspect_setup')
        self.assertEqual(found['knowledge']['equipment'],'设备归还')
        self.assertNotIn('借用日期',str(found))
        self.assertNotIn('equipment',found['connectionGuides'])
        self.assertIn('借用日期',self.call('inspect_setup',topic='equipment')['reference'])
        self.assertIn('设备归还',str(self.call('inspect_setup',example='guide')['knowledge']))
        for topic in ('weekly','minutes','pipeline','group-inbox'):
            self.assertIn(topic,found['knowledge'])
            self.assertEqual(set(self.call('inspect_setup',topic=topic)),{'topic','reference'})
        (folder/'weekly.md').write_text('# 自定义提醒\n先核对时区。',encoding='utf-8-sig')
        self.assertEqual(self.call('inspect_setup')['knowledge']['weekly'],'自定义提醒')
        self.assertIn('subscriptions',self.call('inspect_setup',example='weekly')['example'])
        self.assertIsNone(self.finish())
        self.assertEqual(before,self.store.read())

    def test_only_valid_notes_take_slots_and_builtins_are_reserved(self):
        self.turn()
        folder = self.directory/'guides'/'knowledge'
        folder.mkdir(parents=True)
        for i in range(36):
            (folder/f'aa{i}.md').write_bytes(b'# empty')
        (folder/'travel.md').write_text('# 出差\n核对行程。',encoding='utf-8')
        self.assertEqual(self.call('inspect_setup')['knowledge']['travel'],'出差')
        for i in range(135):
            (folder/f'ab{i:03}.md').write_text(f'# 资料 {i}\n正文',encoding='utf-8')
        (folder/'weekly.md').write_text('# 本地提醒\n检查时间。',encoding='utf-8')
        catalog = self.call('inspect_setup')['knowledge']
        self.assertEqual(len(catalog),32)
        self.assertEqual(catalog['weekly'],'本地提醒')
        self.assertTrue({'minutes','pipeline','group-inbox','ab000'}<=catalog.keys())
        self.assertIn('检查时间',self.call('inspect_setup',topic='weekly')['reference'])
        (folder/'weekly.md').write_bytes(b'')
        self.assertNotIn('weekly',self.call('inspect_setup')['knowledge'])
        with self.assertRaises(ValueError):
            self.call('inspect_setup',topic='weekly')

    def test_weekly_samples_follow_the_schedule_and_vary_the_source(self):
        self.turn()
        self.assertIn('另一个 sourceId',self.call('inspect_setup',topic='weekly')['reference'])
        plan = self.call('inspect_setup',example='weekly')['example']
        hit, miss = plan['samples']
        self.assertTrue(hit['hits'])
        self.assertFalse(miss['hits'])
        self.assertEqual(hit['event']['data']['slot'],miss['event']['data']['slot'])
        self.assertNotEqual(hit['event']['sourceId'],miss['event']['sourceId'])
        self.assertEqual(self.preview(plan=plan)['status'],'awaiting_confirmation')

    def test_no_scenario_no_fabricated_card_or_implicit_tool_use(self):
        self.turn()
        before = self.store.read()
        folder = self.directory/'guides'/'knowledge'
        folder.mkdir(parents=True)
        (folder.parent/'group-inbox.json').write_text('{"enabled":false}',encoding='utf-8')
        (folder/'huge.md').write_text('# 超长\n'+'x'*17000,encoding='utf-8')
        (folder/'invalid.md').write_bytes(b'\xff')
        (folder/'readme.txt').write_text('# 其他文件\n无效。',encoding='utf-8')
        state = self.call('inspect_setup')
        self.assertEqual(state['connectionGuides']['group-inbox'],{'unavailable':True})
        for topic in ('missing','../config','..','/weekly','weekly.md','huge','readme','invalid',1,{},None):
            with self.subTest(topic=topic), self.assertRaises(ValueError):
                self.call('inspect_setup',topic=topic)
        with self.assertRaises(ValueError):
            self.call('inspect_setup',topic='weekly',example='weekly')
        self.assertIsNone(self.finish())
        self.assertEqual(before,self.store.read())

    def test_answer_is_one_plain_message_and_never_apply(self):
        card = self.question()
        before = self.store.read()
        self.assertEqual(card['options'],self.choices['options'])
        self.assertTrue(card['multiple'])
        with self.assertRaisesRegex(ValueError,'问题不能'):
            self.decision(card)
        with self.assertRaises(ValueError):
            workspace(dict(op='setupConnection',threadId=self.session.thread_id,id=card['id'],
                           action='authorize',consent=True),self.store,self.session,self.agents,None)
        reply = self.reply(card)
        self.assertEqual(reply,self.reply(card))
        self.assertEqual(reply['matches'],['owner-chat-reply'])
        self.assertIsNone(self.reviews.visible(self.session))
        self.running(reply['id'])
        self.call('get_event_definition',type=OWNER_MESSAGE)
        prior = self.call('inspect_setup')['recent']['previousRequest']
        self.assertEqual(prior['question'],self.choices['question'])
        item = next(j for j in self.session.history()['items'] if j['id']==reply['id'])
        self.assertEqual(item['event']['data'],{'text':'结论、负责人，注明截止时间'})
        self.assertEqual(before,self.store.read())
        self.assertEqual(self.preview('minutes')['status'],'awaiting_confirmation')
        self.assertEqual(before,self.store.read())
        self.decision(self.finish())
        self.assertEqual(self.store.read()['revision'],before['revision']+1)

    def fail_reply(self, card, *, after_insert=False, key='choice-reply', **extra):
        enqueue = self.session.enqueue
        def fail(*args, **kwargs):
            if after_insert:
                enqueue(*args, **kwargs)
            raise OSError('模拟写入中断')
        with patch.object(self.session,'enqueue',side_effect=fail), self.assertRaises(OSError):
            self.reply(card,requestKey=key,**extra)
        with self.store.journal.db() as db:
            row = db.execute("SELECT id FROM inbox WHERE state='failed'").fetchone()
        return row['id']

    def restart(self):
        self.session.meta('threadId', self.session.thread_id)
        store = ConfigStore(self.store.path)
        session = CodexSession(store,self.directory)
        store.journal.recover(session.enqueue)
        return session

    def test_restart_rechecks_the_question_and_does_not_replace_a_later_answer(self):
        card = self.question()
        failed = self.fail_reply(card)
        with self.assertRaisesRegex(ValueError,'不能更换'):
            self.reply(card,answerTo='0'*64)
        with self.assertRaisesRegex(ValueError,'不能更换'):
            self.owner(requestKey='choice-reply',text='结论、负责人，注明截止时间',enable=False,
                       revision=self.store.read()['revision'],threadId=self.session.thread_id)
        later = self.reply(card,requestKey='choice-later',text='只要结论')
        self.running(later['id'])
        self.call('get_event_definition',type=OWNER_MESSAGE)
        self.ask(question='何时提醒？',options=['上午','下午'])
        following = self.finish()
        restarted = self.restart()
        self.assertEqual(restarted.config.setup.visible(restarted)['id'],following['id'])
        self.assertNotIn(failed,[job['id'] for job in restarted.history()['items']])
        with self.store.journal.db() as db:
            row = db.execute('SELECT state,payload FROM inbox WHERE id=?',(failed,)).fetchone()
        self.assertEqual(tuple(row),('dismissed',None))
        self.assertEqual(self.reply(following,requestKey='choice-next')['state'],'queued')

    def test_manual_recovery_rejects_cancellation_revision_or_thread_change(self):
        for change in ('cancel','revision','thread'):
            with self.subTest(change=change):
                card = self.question()
                ident = self.fail_reply(card,key='choice-'+change)
                if change=='cancel':
                    self.decision(card,action='cancel')
                elif change=='revision':
                    self.store.save(self.store.read())
                else:
                    self.session.thread_id='other-thread'
                with self.assertRaises(DeliveryExpired):
                    workspace(dict(op='resolve',action='retry',id=ident),self.store,self.session,self.agents,None)
                self.assertNotIn(ident,[job['id'] for job in self.session.history()['items']])
                self.store.journal.recover(self.session.enqueue)
                with self.assertRaisesRegex(ValueError,'无需恢复'):
                    self.store.journal.recover(self.session.enqueue,ident)

    def test_last_unsent_revision_wins_before_manual_or_automatic_recovery(self):
        for manual in (True,False):
            with self.subTest(manual=manual):
                card = self.question()
                old = self.fail_reply(card,key=f'old-{manual}-msg',text='列出所有内容')
                last = self.fail_reply(card,key=f'new-{manual}-msg',text='仅保留结论')
                self.assertNotEqual(old,last)
                with self.assertRaisesRegex(ValueError,'无需恢复'):
                    self.store.journal.recover(self.session.enqueue,old)
                if manual:
                    self.store.journal.recover(self.session.enqueue,last)
                restarted = self.restart()
                jobs = [j for j in restarted.history()['items'] if j['id'] in (old,last)]
                self.assertEqual([j['id'] for j in jobs],[last])
                self.assertEqual(jobs[0]['event']['data'],{'text':'仅保留结论'})
                self.running(last)
                self.finish()

    def test_valid_answer_recovers_once_without_leaking_the_binding(self):
        card = self.question()
        ident = self.fail_reply(card)
        restarted = self.restart()
        self.assertEqual(self.reply(card)['state'],'queued')
        matching = [job for job in restarted.history()['items'] if job['id']==ident]
        self.assertEqual(len(matching),1)
        self.assertNotIn(card['id'],str(matching[0]['event']))
        with self.assertRaisesRegex(ValueError,'不能更换'):
            self.reply(card,answerTo='1'*64)

    def test_lost_receipt_after_insertion_only_repairs_the_receipt(self):
        card = self.question()
        ident = self.fail_reply(card,after_insert=True)
        self.store.save(self.store.read())
        self.assertEqual(self.reply(card)['state'],'queued')
        restarted = self.restart()
        self.assertEqual([job['id'] for job in restarted.history()['items']].count(ident),1)

    def test_only_one_tab_can_send_a_bound_answer(self):
        card = self.question()
        def attempt(key):
            try:
                return self.reply(card,requestKey=key)['state']
            except ConfigurationConflict:
                return 'superseded'
        with patch('sessions.codex.codex_command'), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt,['option-tab-1','option-tab-2']),['queued','superseded'])

    def test_questions_expire_on_change_and_do_not_enable(self):
        card = self.question()
        with self.assertRaises(ValueError):
            self.reply(card,enable=True)
        self.store.save(self.store.read())
        self.assertEqual(self.reviews.visible(self.session)['state'],'stale')
        with self.assertRaises(ConfigurationConflict):
            self.reply(card)
        self.turn()
        self.preview('weekly')
        proposal = self.finish()
        with self.assertRaises(ValueError):
            self.reply(proposal)
        with self.assertRaises(ConfigurationConflict):
            self.reply(card)
        self.assertEqual(self.reviews.visible(self.session)['id'],proposal['id'])

    def test_cancelled_failed_or_malformed_question_leaves_no_active_controls(self):
        card = self.question()
        self.assertEqual(self.decision(card,action='cancel')['state'],'cancelled')
        with self.assertRaises(ConfigurationConflict):
            self.reply(card)
        self.turn()
        self.ask()
        self.assertIsNone(self.finish('failed'))
        self.turn()
        before = self.store.read()
        self.preview()
        for change in (dict(options=[]),dict(options=['仅一项']),dict(options=['重复']*2),
                       dict(options=['a','b']*4),dict(options=['文字',{}]),dict(question=''),
                       dict(question='换\n行'),dict(question='a\u202eb'),dict(options=['a','b'*61]),
                       dict(multiple=1),dict(guide='group-inbox'),dict(approval=True),dict(plan={})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.ask(**change)
        self.assertIsNone(self.finish())
        self.assertEqual(self.store.read(),before)

    def test_latest_card_wins_without_reviving_an_earlier_confirm(self):
        self.turn()
        self.preview()
        self.ask(multiple=False)
        card = self.finish()
        self.assertEqual(card['mode'],'ask')
        self.assertFalse(card['multiple'])
        self.turn()
        self.ask()
        self.preview()
        self.assertEqual(self.finish()['mode'],'create')
        with self.assertRaises(ConfigurationConflict):
            self.reply(card)
