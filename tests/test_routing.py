"""独立订阅、来源试配和接入边界。使用合成配置和本机临时数据库。"""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event as Signal, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import initial_config
from events import adapters
from events.models import Event
from events.routing import Journal
from guide import prepare, inspect_plan
from integrations.dingtalk_messages import DingTalkMessages
from integrations.setup_plan import safe_source
from sessions.dispatch import invoke
from web.workspace import simulate, workspace

if __package__:
    from .test_stream import document
    from .test_starter import example, WorkspaceCase
else:
    from test_stream import document
    from test_starter import example, WorkspaceCase


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.journal=Journal(self.root/'journal.sqlite3')

    def test_chat_reference_does_not_suppress_separate_subscription_or_conflict(self):
        doc=document()
        doc['subscriptions'].append(dict(id='inspect',enabled=True,delivery='internal',
                                         match={'sourceId':'git','type':'gitlab.mr'}))
        for order in ('chat-first','git-first','conflict'):
            url='https://git.example.invalid/team/'+order+'/-/merge_requests/1'
            chat=Event(order+'-chat','source','dingtalk.message.received','t','t',
                       {'content':[{'type':'text','text':url}]})
            change=Event(order+'-change','git','gitlab.mr','t','t',{'url':url,'sha':'abc'})
            received=[]
            if order=='conflict':
                doc['subscriptions'].append(dict(doc['subscriptions'][-1],id='alternative',delivery='ask'))
            first,second=(change,chat) if order=='git-first' else (chat,change)
            for msg,expected in ((first,'queued'),(second,'held' if order=='conflict' else 'queued')):
                for _ in range(2):
                    self.assertEqual(self.journal.route(doc,msg,received.append)[1],expected)
            with self.journal.db() as db:
                self.assertEqual(db.execute('SELECT origin FROM inbox WHERE id=?',(second.id,)).fetchone()[0],first.id)
            if order=='conflict':
                self.assertEqual(len(received),1)
                self.journal.recover(received.append,second.id,'internal')
            self.assertEqual([v.id for v in received],[first.id,second.id])

    def test_positive_samples_must_be_possible_for_the_source(self):
        for name,field,value in [('weekly','schedule','其他计划'),('weekly','zone','UTC'),
                                 ('weekly','slot','2030-01-04T16:31:00+08:00'),('pipeline','project','other/demo')]:
            plan=example(name)
            plan['samples'][0]['event']['data'][field]=value
            plan['subscriptions'][0]['match']['data.'+field]=value
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'来源|计划'):
                inspect_plan(prepare(initial_config(),plan),plan)
        doc=initial_config()
        demo=document()
        doc['dingtalk']=demo['dingtalk']
        source=demo['sources'][0]
        doc['sources'].append(source)
        group=source['config']['conversations'][0]
        group['senders']=[dict(id='allowed',name='示例成员')]
        summary=safe_source(source)
        self.assertTrue(summary['conversations'][0]['senderRestricted'])
        self.assertNotIn('allowed',str(summary))
        sub=dict(demo['subscriptions'][0],delivery='internal')
        sample=dict(sourceId=source['id'],type=sub['match']['type'],data=dict(conversation={'id':'chat'},sender={'id':'other'}))
        test=dict(subscription=sub,sample=sample)
        store=SimpleNamespace(read=lambda:deepcopy(doc))
        with self.assertRaisesRegex(ValueError,'接收范围'):
            simulate(store,test)
        sample['data']['sender']['id']='allowed'
        self.assertTrue(simulate(store,test)['hit'])
        sample['sourceId']='unrelated'
        self.assertFalse(simulate(store,test)['hit'])

    def test_slow_gitlab_does_not_delay_timer(self):
        # 冻结时钟并阻塞 GitLab 响应，直到定时消息实际到达才放行。
        doc=prepare(prepare(initial_config(),example('pipeline')),example('weekly'))
        waiting, fired, stopping = Signal(), Signal(), Signal()
        def response(*args,**kwargs):
            waiting.set()
            stopping.wait(6)
            return SimpleNamespace(status_code=200,headers={},json=lambda:[])
        class Bus:
            def publish(self,event):
                if event.type=='timer.tick':
                    fired.set()
                return {}
        poller=adapters.Poller(SimpleNamespace(read=lambda:doc),self.journal)
        instant=datetime(2030,1,4,8,30,20,tzinfo=timezone.utc)
        with patch('events.adapters.datetime') as dt,patch('httpx.get',side_effect=response), \
                patch.dict('os.environ',{'DEMO_GITLAB_READ_TOKEN':'example-only'}):
            dt.now.return_value=instant
            worker=Thread(target=poller.run,args=(stopping,Bus()),daemon=True)
            worker.start()
            try:
                self.assertTrue(waiting.wait(4))
                self.assertTrue(fired.wait(2))
            finally:
                stopping.set()
                worker.join(timeout=4)

    def test_message_receipts_do_not_store_raw_cli_output(self):
        sender=DingTalkMessages(None,self.root)
        account=SimpleNamespace(profile='sample:test')
        marker='synthetic-private-marker'
        for i,(code,body,state) in enumerate([
                (1,{},'unknown'),(0,dict(success=False,errorMsg=marker),'unknown'),
                (0,dict(deliveryStatus='sent',openMessageId='mid',debug=marker),'sent'),
                (0,dict(deliveryStatus=marker),'unknown'),
                (1,dict(error=dict(category='api',reason='business_error',server_key='im',
                                   server_error_code=430104,detail=marker)),'rejected')]):
            args=dict(requestKey=str(i),content='测试',conversationId='target',messageId='quote')
            fake=subprocess.CompletedProcess([],code,json.dumps(body) if body else '',marker)
            with patch('integrations.dingtalk_messages.subprocess.run',return_value=fake) as run:
                for _ in range(2):
                    result=sender._deliver(account,args,'secretary',sender.sender,'quote')
                    self.assertEqual(result['status'],state)
                    if state=='sent':
                        self.assertEqual(result['messageId'],'mid')
                    self.assertNotIn(marker,str(result))
                run.assert_called_once()
        with sender.db() as db:
            self.assertNotIn(marker,str(db.execute('SELECT result FROM replies').fetchall()))


class DingTalkSourceTests(WorkspaceCase):
    @patch('integrations.dingtalk_messages.group_message')
    def test_returned_notice_does_not_trigger_another_notice(self,send):
        demo=document()
        doc=self.store.read()
        doc['dingtalk']=demo['dingtalk']
        doc['sources'].extend(demo['sources'])
        doc['extensions']['local']=['group_notice']
        target=dict(sourceId='source',accountId='account',profile='corp:user',
                    conversationId='chat',atAll=False,evidenceTool='')
        tool='ext_local_group_notice'
        doc['subscriptions'].append(dict(demo['subscriptions'][0],delivery='group',tools=[tool],groupTarget=target))
        # 保存不得根据特定来源隐式重写订阅，确认卡需逐字段核对保存结果。
        self.assertEqual(self.store.save(doc), dict(doc, revision=doc['revision']+1))
        send.side_effect=[dict(deliveryStatus='sent',messageId=101),
                          dict(deliveryStatus='delivered',openMessageId='m3')]
        def handle(mid):
            data=dict(conversation=dict(id='chat',type='group'),messageId=mid,content=[dict(type='text',text='提醒')])
            event=Event('in-'+mid,'source','dingtalk.message.received','t','t',data)
            self.store.journal.route(self.store.read(),event,self.session.enqueue)
            self.running(event.id)
            def call(name,args):
                return invoke(self.store,self.agents,self.session,None,'secretary',name,args)
            call('get_event_definition',{'type':event.type})
            return call(tool,{'content':'提醒'})
        self.assertEqual(handle('m0')['messageId'],101)
        with self.assertRaisesRegex(PermissionError,'回流'):
            handle('101')
        self.assertEqual(handle('m2')['messageId'],'m3')
        with self.assertRaisesRegex(PermissionError,'回流'):
            handle('m3')
        self.assertEqual(send.call_count,2)

    @patch('integrations.dingtalk_images.subprocess.run')
    def test_workspace_revalidates_account_and_chat_scope(self,run):
        demo=document()
        doc=self.store.read()
        doc['dingtalk']=demo['dingtalk']
        doc['sources'].extend(demo['sources'])
        doc['subscriptions'].extend(demo['subscriptions'])
        self.store.save(doc)
        data=dict(conversation=dict(id='chat'),messageId='msg',content=[dict(type='text',text='[图片消息](mediaId=@one)')])
        event=Event('image','source','dingtalk.message.received','t','t',data)
        self.store.journal.route(self.store.read(),event,self.session.enqueue)
        for issue in ('account','profile','scope'):
            doc=self.store.read()
            doc['dingtalk']=deepcopy(demo['dingtalk'])
            doc['sources'][-1]=deepcopy(demo['sources'][0])
            cfg=doc['sources'][-1]['config']
            if issue=='account':
                doc['dingtalk']['accounts'].append(dict(id='b',name='测试',profile='other:sample'))
                cfg['accountId']='b'
            elif issue=='profile':
                doc['dingtalk']['accounts'][0]['profile']='other:sample'
            else:
                cfg['conversations'][0]['onlyAtMe']=True
            self.store.save(doc)
            with self.subTest(issue=issue),self.assertRaises(PermissionError):
                workspace(dict(op='image',id='image',messageId='msg',mediaId='@one'),self.store,self.session,self.agents,None)
        run.assert_not_called()
