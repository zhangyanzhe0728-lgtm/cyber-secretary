"""用合成业务验证四层边界。工具调用由测试代替模型发起，不需要真实账户。"""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch

from configuration import ConfigStore, initial_config, missing_tools
from events import adapters
from events.catalog import event_definition
from events.models import Event
from guide import inspect_plan, prepare
from integrations.setup_plan import compile_request
from sessions.dispatch import invoke
from web.workspace import simulate, workspace

if __package__:
    from .test_starter import WorkspaceCase, example
else:
    from test_starter import WorkspaceCase, example


def equipment_plan(accepted='已归还'):
    source = dict(id='equipment', kind='manual', name='借用登记', config={})
    initial = dict(id='return-request', name='请核对借用记录', delivery='internal',
                   match={'sourceId': source['id'], 'type': 'manual.request'},
                   tools=['send_inbox_message'],
                   rules=[dict(title='处理', rules=['发送归还待办。以登记事件 ID 去重，回执用途为 return。未送达先核实。'])])
    feedback = dict(id='return-feedback', name='核实归还', delivery='internal',
                    match={'sourceId': 'inbox', 'type': 'inbox.responded',
                           'data.originSubscriptionId': initial['id'], 'data.purpose': 'return',
                           'data.action': 'reply', 'data.choice': accepted},
                    tools=['send_inbox_message'],
                    rules=[dict(title='结束', rules=['收到“' + accepted + '”才在原信标记完成。其余保留原记录。'])])
    fields = dict(originSubscriptionId=initial['id'], purpose='return', action='reply', choice=accepted)
    return dict(sources=[source], local=initial['tools'], subscriptions=[initial, feedback], samples=[
        dict(event=dict(sourceId=source['id'], type='manual.request', data=dict(text='借用投影仪')), hits=[initial['id']]),
        dict(event=dict(sourceId='other', type='manual.request', data=dict(text='借用投影仪')), hits=[]),
        dict(event=dict(sourceId='inbox', type='inbox.responded', data=fields), hits=[feedback['id']]),
        dict(event=dict(sourceId='inbox', type='inbox.responded', data=dict(fields, choice='仍在用')), hits=[]),
    ])


class ArchitectureTests(WorkspaceCase):
    def tool(self, name, **args):
        return invoke(self.store, self.agents, self.session, None, 'secretary', name, args)

    def test_only_configuration_changes_a_workflow_and_its_completion_condition(self):
        base = self.store.read()
        plan = equipment_plan()
        doc = prepare(base, plan)
        self.assertEqual(len(inspect_plan(doc, plan)['samples']), 4)
        self.assertEqual(doc['secretary'], base['secretary'])
        self.assertEqual(doc['agentTools'], base['agentTools'])
        self.store.save(doc)
        submission = dict(op='manualRequest', sourceId='equipment', text='借用投影仪', requestKey='sample-request')
        def submit():
            return workspace(submission, self.store, self.session, self.agents, None)
        first = submit()
        self.assertEqual(first, submit())
        self.assertEqual(first['matches'], ['return-request'])
        self.assertEqual(self.session.snapshot()['counts'], {'pending': 1})
        with self.session.db() as db:
            body = json.loads(db.execute('SELECT event FROM jobs WHERE id=?', (first['id'],)).fetchone()[0])
        self.assertEqual(body['data'], {'text': submission['text']})
        self.running(first['id'])
        rules = self.tool('get_event_definition', type='manual.request')
        self.assertIn(plan['subscriptions'][0]['rules'][0]['rules'][0], str(rules['handlingRules']))
        request = dict(kind='action', purpose='return', requestKey=first['id'], caseKey=first['id'],
                       title='设备归还提醒', body='请核对投影仪状态', choices=['已归还', '已验收', '仍在用'])
        letter = self.tool('send_inbox_message', **request)
        self.assertEqual(letter['status'], 'sent')
        self.assertEqual(self.tool('send_inbox_message', **request)['status'], 'existing')

        def reply(choice):
            return self.store.mailbox.submit(dict(id=letter['messageId'], choice=choice, requestKey=choice),
                                             self.session.enqueue)
        self.assertEqual(reply('仍在用')['delivery'], 'unmatched')
        # 只改接收回执的订阅。重启后不还原旧规则，旧条件不再投递。
        change = equipment_plan('已验收')['subscriptions'][1]
        doc = self.store.read()
        old = next(s for s in doc['subscriptions'] if s['id'] == change['id'])
        old.update(change)
        saved = self.store.save(doc)
        self.assertEqual(ConfigStore(self.store.path).read(), saved)
        self.assertEqual(reply('已归还')['delivery'], 'unmatched')
        accepted = reply('已验收')
        self.assertEqual(accepted['delivery'], 'queued')
        self.assertEqual(reply('已验收'), accepted)
        self.running(accepted['eventId'])
        definition = self.tool('get_event_definition', type='inbox.responded')
        self.assertEqual([s['id'] for s in definition['subscriptions']], [change['id']])
        self.assertIn(change['rules'][0]['rules'][0], str(definition['handlingRules']))
        update = dict(requestKey=accepted['responseId'], body='归还状态已核实', state='done')
        self.assertEqual(self.tool('send_inbox_message', **update)['status'], 'done')
        self.assertEqual(self.store.mailbox.detail(letter['messageId'])['state'], 'done')
        changed = self.store.read()
        next(s for s in changed['subscriptions'] if s['id'] == change['id'])['tools'] = []
        self.store.save(changed)
        with self.assertRaises(PermissionError):
            self.tool('send_inbox_message', **update)

    def test_every_entry_checks_the_same_event_contract(self):
        for path, value in [('data.unavailable', 'x'), ('data.text', 1), ('data.text', True)]:
            with self.subTest(path=path, value=value):
                plan = example()
                sub = plan['subscriptions'][0]
                sub['match'][path] = value
                sample = plan['samples'][0]['event']
                sample['data'][path.split('.')[-1]] = value
                doc = initial_config()
                doc['sources'] += plan['sources']
                doc['extensions']['local'] = plan['local']
                with self.assertRaisesRegex(ValueError, '字段'):
                    prepare(initial_config(), plan)
                with self.assertRaisesRegex(ValueError, '字段'):
                    simulate(SimpleNamespace(read=lambda: deepcopy(doc)), dict(subscription=sub, sample=sample))
                with self.assertRaisesRegex(ValueError, '字段'):
                    compile_request(initial_config(), dict(mode='create', baseRevision=1, plan=plan))

    def test_declared_open_dictionary_preserves_old_exact_filter(self):
        if __package__:
            from .test_stream import document
        else:
            from test_stream import document
        source = document()
        doc = self.store.read()
        doc['dingtalk'] = source['dingtalk']
        doc['sources'] += source['sources']
        sub = source['subscriptions'][0]
        sub['match']['data.raw.text'] = '示例内容'
        doc['subscriptions'].append(sub)
        self.store.save(doc)
        restored = ConfigStore(self.store.path)
        sample = dict(sourceId='source', type='dingtalk.message.received',
                      data=dict(conversation=dict(id='chat'), raw=dict(text='示例内容')))
        self.assertTrue(simulate(restored, dict(subscription=sub, sample=sample))['hit'])
        sample['data']['raw']['text'] = '无关内容'
        self.assertFalse(simulate(restored, dict(subscription=sub, sample=sample))['hit'])

    def test_nested_tools_are_checked_in_their_own_scope(self):
        plan = example()
        plan['availableTools'] = ['parent']
        plan['agentTools'] = [
            dict(id='parent', name='check_parent', displayName='核对', description='核对',
                 enabled=True, availableTools=['child']),
            dict(id='child', name='check_child', displayName='读取', description='读取',
                 enabled=False, availableTools=['download_dingtalk_image'])]
        plan['subscriptions'][0]['tools'].append('check_parent')
        doc = prepare(initial_config(), plan)
        sub = plan['subscriptions'][0]
        self.assertEqual(missing_tools(doc, sub), {'check_child'})
        child = doc['agentTools'][1]
        child['enabled'] = True
        self.assertEqual(missing_tools(doc, sub), {'download_dingtalk_image'})
        child['availableTools'] = ['get_event_definition']
        self.assertEqual(missing_tools(doc, sub), set())
        child['subscriptionOnly'] = True
        self.assertEqual(missing_tools(doc, sub), {'check_child'})

    def test_delegated_local_tool_uses_actual_public_name(self):
        with patch.dict(adapters.tools):
            adapters.register_tool(dict(type='function', name='source_reader', description='读取示例',
                readOnlyHint=True, inputSchema=dict(type='object', properties={})),
                lambda args: {}, public_name='query_source')
            plan = example()
            plan['agentTools'] = [dict(id='worker', name='read_record', displayName='读取记录',
                                      enabled=True, description='读取记录', availableTools=['query_source'])]
            plan['availableTools'] = ['worker']
            plan['subscriptions'][0]['tools'].append('read_record')
            doc = prepare(initial_config(), plan)
            with self.assertRaisesRegex(ValueError, 'query_source'):
                inspect_plan(doc, plan)
            plan['local'].append('source_reader')
            doc = prepare(initial_config(), plan)
            self.assertEqual(len(inspect_plan(doc, plan)['samples']), len(plan['samples']))

    def test_registered_event_and_tool_reuse_normal_routing_without_special_dispatch(self):
        kind, event_type = 'sample-box', 'sample-box.updated'
        with patch.dict(adapters.sources), patch.dict(adapters.tools):
            adapters.register_source(kind, adapters.Adapter('示例来源', {},
                {event_type: ('状态更新', {'state': '状态', 'content': '正文'})}, lambda cfg: None, None))
            adapters.register_tool(dict(type='function', name='read_sample', description='查询本次状态',
                readOnlyHint=True, inputSchema=dict(type='object', properties={})),
                lambda ctx, args: dict(state=ctx.event['data']['state']), contextual=True, scoped=True)
            source = dict(kind=kind, id='sample', name='示例', config={})
            sub = dict(id='sample-sub', match={'type': event_type, 'sourceId': 'sample', 'data.state': 'ready'},
                       delivery='internal', tools=['ext_local_read_sample'],
                       rules=[dict(title='核对', rules=['读取本次状态，核对后结束。'])])
            def sample(state):
                return dict(sourceId='sample', type=event_type, data=dict(state=state, content='文字'))
            plan = dict(sources=[source], subscriptions=[sub], local=['read_sample'],
                        samples=[dict(event=sample('ready'), hits=['sample-sub']), dict(event=sample('waiting'), hits=[])])
            sub['match']['data.content'] = dict(op='contains_any', keywords=['文字'])
            with self.assertRaisesRegex(ValueError, '文本片段数组'):
                prepare(self.store.read(), plan)
            sub['match']['data.content'] = '文字'
            doc = prepare(self.store.read(), plan)
            self.assertEqual(len(inspect_plan(doc, plan)['samples']), 2)
            self.assertIn('data.state', {f['path'] for f in event_definition(event_type)['fields']})
            self.store.save(doc)
            for state, expected in [('waiting', 'unmatched'), ('ready', 'queued')]:
                event = Event(id=state, occurredAt='t', receivedAt='t', **sample(state))
                self.assertEqual(self.store.journal.route(self.store.read(), event, self.session.enqueue)[1], expected)
            self.running('ready')
            self.tool('get_event_definition', type=event_type)
            self.assertEqual(self.tool('ext_local_read_sample'), dict(state='ready'))
            changed = self.store.read()
            changed['extensions']['local'].remove('read_sample')
            self.store.save(changed)
            with self.assertRaises(PermissionError):
                self.tool('ext_local_read_sample')
