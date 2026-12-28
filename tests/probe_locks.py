"""可选本机联调。原生 Codex、临时账户目录、模拟模型、两个独立本机进程。"""
import os
import sys
import time
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from probe_local import Echo
from configuration import ConfigStore
from sessions.agents import AgentSession, AgentTasks
from sessions.codex import CodexSession
from sessions.config import session_defaults
from sessions import task_lifecycle
from web.server import make_server


def wait_for(check, limit=35):
    deadline=time.monotonic()+limit
    while time.monotonic()<deadline:
        value=check()
        if value:
            return value
        time.sleep(.2)
    raise AssertionError('Expected state not reached')


def main():
    with TemporaryDirectory() as tmp, patch.dict(os.environ), ThreadingHTTPServer(('127.0.0.1',0),Echo) as model:
        model.received=[]
        model.calls=[]
        root=Path(tmp).resolve()
        home=root/'home'
        home.mkdir()
        os.environ['CODEX_HOME']=str(home)
        os.environ['NO_PROXY']='127.0.0.1,localhost'
        for key in list(os.environ):
            if key.startswith(('OPENAI_','CODEX_APP_','CYBER_SECRETARY_')):
                os.environ.pop(key)
        cfg=ConfigStore(root/'data'/'config.json')
        doc=cfg.read()
        doc['secretary']['enabled']=True
        doc['secretary']['availableTools'].append('proof')
        doc['agentTools']=[dict(session_defaults(),id='proof',name='proof_child',displayName='模拟委派',
               enabled=True,description='只处理合成文字',projects=[],modelProvider='echo',model='gpt-5.1-codex')]
        cfg.save(doc)
        class Child(AgentSession):
            def thread_params(self, settings, **kwargs):
                params=super().thread_params(settings, **kwargs)
                params['config'].update({'web_search':'disabled','model_providers.echo':dict(
                    name='Echo',base_url=f'http://127.0.0.1:{model.server_port}/v1',
                    wire_api='responses',requires_openai_auth=False,supports_websockets=False)})
                return params
        secretary=CodexSession(cfg,root/'parent')
        secretary.thread_id='test-parent'
        def manager():
            owner=AgentTasks(cfg,cfg.path.parent,session_factory=Child)
            owner.secretary=secretary
            owner.test_server=make_server(cfg,None,0,secretary,owner,'test-control')
            owner.bridge_url=f'http://127.0.0.1:{owner.test_server.server_port}/api/agent-tools/call'
            threading.Thread(target=owner.test_server.serve_forever,daemon=True).start()
            return owner

        def stop(owner):
            owner.close()
            owner.test_server.shutdown()
            owner.test_server.server_close()
        def try_second(child):
            other=Child(child.config,root/'observer')
            other.identity_task_id='observer'
            other.thread_id=child.thread_id
            try:
                other.prepare_thread(other.settings())
                print('Second process accepted thread/resume',flush=True)
                return True
            except RuntimeError as exc:
                if 'active writer' not in str(exc).lower():
                    raise
                print('Second process rejected: active writer',flush=True)
                return False
            finally:
                other.close()
        threading.Thread(target=model.serve_forever,daemon=True).start()
        agents=manager()
        try:
            created=agents.call('proof_child',dict(callerTaskId='secretary',callerThreadId=secretary.thread_id,
                               message='Synthetic task: waiting for another round.',requestKey='isolation-test'))
            ident=created['taskId']
            args={'taskId':ident}
            child=agents.sessions[ident]
            def completed():
                result=agents.call('get_agent_result',args)
                if result['status'] in ('failed','uncertain'):
                    raise AssertionError(result['error'])
                return result['status']=='completed' and child.turn_id is None
            wait_for(completed)
            process=child.process
            tid=child.thread_id
            assert process and tid and len(model.received)==1
            print('After turn: loaded',tid in child.rpc('thread/loaded/list',{})['data'],flush=True)
            assert not try_second(child)
            time.sleep(51)
            assert process.poll() is None and child.process is process and child.active_settings
            assert tid in child.rpc('thread/loaded/list',{})['data'] and len(model.received)==1
            assert not try_second(child)
            print('OK: 51 seconds idle, original writer retained, no model call',flush=True)
            # 只关闭临时子进程的输入管道，验证断线后仍会恢复原会话。
            with child.send_lock:
                process.stdin.close()
            wait_for(lambda: child.process is not process and child.active_settings and child.thread_id==tid)
            assert len(model.received)==1 and not try_second(child)
            print('OK: reconnected the same writer after an unexpected disconnect',flush=True)
            stop(agents)
            agents=manager()
            agents.start()
            child=agents.sessions[ident]
            wait_for(lambda: child.active_settings and child.thread_id==tid)
            assert not try_second(child) and len(model.received)==1
            print('OK: open task recovered after restart without replay',flush=True)
            paused=cfg.read()
            paused['secretary']['enabled']=False
            cfg.save(paused)
            agents.call('send_agent_message',dict(taskId=ident,message='Synthetic follow-up',requestKey='next'))
            wait_for(lambda: agents.call('get_agent_result',args)['status']=='pending')
            assert not try_second(child)
            assert len(model.received)==1 and agents.call('get_agent_result',args)['status']=='pending'
            assert child.thread_id==tid
            resumed=cfg.read()
            resumed['secretary']['enabled']=True
            cfg.save(resumed)
            wait_for(completed)
            assert child.thread_id==tid and len(model.received)==2
            print('OK: paused task kept its writer, resumed the same pending message once',flush=True)
            state=agents.call('get_agent_result',args)
            key={k:state[k] for k in task_lifecycle.KEYS}
            receipt=task_lifecycle.confirm(agents,key)
            assert receipt['confirmedBy']=='owner' and child.process is None
            stop(agents)
            agents=manager()
            agents.start()
            state=agents.call('get_agent_result',args)
            assert not agents.sessions and state['completion']==receipt
            assert state['connection']=='released' and try_second(child)
            print('OK: same thread continued, explicit completion released the writer, restart left it released',flush=True)
            task_lifecycle.reopen(agents,key)
            child=agents.sessions[ident]
            wait_for(lambda: child.active_settings and child.thread_id==tid)
            assert not try_second(child) and len(model.received)==2
            print('OK: explicit reopen reacquired original writer without model call',flush=True)
        finally:
            stop(agents)
            secretary.close()
            model.shutdown()


if __name__=='__main__':
    main()
