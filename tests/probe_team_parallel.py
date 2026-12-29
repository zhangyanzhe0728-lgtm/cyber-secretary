"""本机真实适配器并发验收。各进程只有隔离的用户目录和本机模型响应。"""
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading

from probe_team import (ConfigStore, Conversations, AgentTasks, adapters, cases, CHAT_SOURCE, OWNER_MESSAGE,
                        connect, isolate, make_server, profiles, registered, workspace)
from configuration import ConfigurationConflict


class Requests(list):
    """在本机端点收到每个独立提示后才放行，不能用依次执行冒充并发。"""
    def __init__(self, markers):
        super().__init__()
        self.markers = markers
        self.started = {k: threading.Event() for k in markers}
        self.release = {k: threading.Event() for k in markers}

    def append(self, item):
        super().append(item)
        if not item.get('tools'):
            return
        body = json.dumps(item)
        keys = [key for key in self.markers if key in body]
        if len(keys) == 1:
            k, = keys
            self.started[k].set()
            if not self.release[k].wait(130):
                raise TimeoutError('模拟模型等待中断超时')


def run(mode):
    options = ('codex','codebuddy','api')
    if mode not in (*options, 'mixed'):
        raise ValueError('请指定 codex、codebuddy、api 或 mixed')
    engines = options if mode == 'mixed' else (mode, mode)
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='分工并发 '))).resolve()
        isolate(stack, mode, root)
        cfg = ConfigStore(root/'workspace'/'config.json')
        services = {name:connect(stack, name, cfg) for name in dict.fromkeys(engines)}
        markers = ['parallel-private-' + str(i) for i in range(len(engines))]
        seen = []
        for name, (_, model) in services.items():
            calls = Requests(markers)
            seen.append(calls)
            if name == 'codex':
                model.received = calls
            else:
                model.calls = calls
                model.next_call = lambda p, i, m: ('get_event_definition', dict(type=OWNER_MESSAGE)) if i == 0 else None
            # 被中断的客户会立即断开回环连接。
            on_error = model.handle_error
            def handle_error(request, address, default=on_error):
                if not isinstance(sys.exc_info()[1], ConnectionError):
                    default(request, address)
            model.handle_error = handle_error
        keys = [services[name][0] for name in engines]
        hub = Conversations(cfg, registered())
        doc = cfg.read()
        doc.update(automationProvider=keys[0])
        doc['secretary'].update(enabled=True, cwd=str(root))
        if 'codex' in engines:
            doc['secretary'].update(model='gpt-5.1-codex', modelProvider='echo')
        doc = cfg.save(doc)
        hubs = [hub]
        for i, key in enumerate(keys[1:], 1):
            rid = 'r' + str(i)*16
            doc = cfg.read()
            doc['team'] = dict(roles=profiles(doc) + [dict(id=rid, name='助手'+str(i), instructions='',
                                                         automationProvider=key, paused=False)], assignments={})
            hubs.append(hub.create_role(rid, doc))
        agents = AgentTasks(cfg, cfg.path.parent)
        agents.secretary = hub.primary
        server = cases.serve(stack, make_server(cfg, None, 0, hub.primary, agents, 'simulation'))
        agents.bridge_url = f'http://127.0.0.1:{server.server_port}/api/agent-tools/call'
        hub.primary.agent_bridge = dict(url=agents.bridge_url, token='simulation')
        hub.bind(agents, None)
        stack.callback(cfg.setup.connections.close)
        for component in (hub.primary, hub, agents):
            component.start()
            stack.callback(component.close)
        for requests in seen:
            for release in requests.release.values():
                stack.callback(release.set)
        sessions = [h.session(k) for h, k in zip(hubs, keys)]
        events = []
        for i, session in enumerate(sessions):
            if keys[i] != 'codex':
                session.first_use.check_now()
            now = datetime.now(timezone.utc)
            ev = adapters.make_event(CHAT_SOURCE, OWNER_MESSAGE, markers[i], now.isoformat(), now, {'text':markers[i]})
            events.append(ev)
            assert cfg.journal.route(cfg.read(), ev, session.enqueue, session.target)[1] == 'queued'
        for i, name in enumerate(engines):
            requests = seen[i if mode == 'mixed' else 0]
            if not requests.started[markers[i]].wait(90):
                raise AssertionError((name, '模型未收到独立请求', sessions[i].running_job(), sessions[i].error))
        runs = [s.running_job() for s in sessions]
        assert all(run and run['jobId'] == ev.id and run['turnId'] for run, ev in zip(runs, events)), runs
        assert len(set(s.thread_id for s in sessions)) == len(sessions)
        assert all(sum(m in json.dumps(body) for m in markers) <= 1 for reqs in seen for body in reqs)
        stop = dict(op='stop', id=events[0].id, turnId=runs[0]['turnId'], provider=keys[0])
        try:
            workspace(stop, cfg, hubs[1].primary, agents.for_secretary(hubs[1].primary), None)
        except (ValueError, ConfigurationConflict, PermissionError):
            pass
        else:
            raise AssertionError('其他秘书错误地中断了任务')
        assert all(s.running_job() == run for s, run in zip(sessions, runs))
        result = workspace(stop, cfg, hub.primary, agents, None)
        assert result['status'] in ('interrupting','stopped'), result
        # 等待本机中断回执，再让模拟端返回。直连 API 已经接受了请求，不能声称远端停止。
        status = 'uncertain' if engines[0] == 'api' else 'stopped'
        cases.Workspace.finish(None, events[0].id, status, session=sessions[0])
        if status == 'uncertain':
            sessions[0].resolve_job(events[0].id, 'skip', runs[0]['turnId'], 'uncertain')
            assert sessions[0].history()['items'][0]['status'] == 'skipped'
        assert all(s.running_job() == run for s, run in zip(sessions[1:], runs[1:]))
        for requests in seen:
            for release in requests.release.values():
                release.set()
        for i, session in enumerate(sessions):
            if i:
                cases.Workspace.finish(None, events[i].id, 'completed', session=session)
            assert len(session.history()['items']) == 1
        assert all(sum(m in json.dumps(body) for m in markers) <= 1 for reqs in seen for body in reqs)
        assert not agents.turn_bridges
        print('通过', mode, '所有模型请求同时到达，首个任务中断状态', status, '其他秘书正常完成，会话与历史各自独立')


if __name__ == '__main__':
    run(sys.argv[1])
