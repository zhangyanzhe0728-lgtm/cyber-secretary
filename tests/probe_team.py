"""真实 CLI 或本机模型 API 适配器，共用模拟服务、隔离用户目录和合成数据。用参数选择单一连接。"""
from contextlib import ExitStack
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import probe_codebuddy as cases
from probe_local import Echo, completed_job
from probe_model import MemoryVault, serve_model
from configuration import ConfigStore
from events import adapters
from events.impl.chat import CHAT_SOURCE, OWNER_MESSAGE
from events.impl.voice import REQUEST, TOOL
from sessions.agent_cli import registered
from sessions.agents import AgentTasks
from sessions import codex, codebuddy
from sessions.conversations import Conversations
from sessions.model_store import Endpoint, ModelStore
from sessions.roles import DEFAULT, profiles, assigned
from web.server import make_server
from web.workspace import workspace

RID = 'r0123456789abcdef'


def isolate(stack, engine, root):
    codex_cmd = codex.codex_command() if engine in ('codex','mixed') else None
    buddy_cmd = codebuddy.command() if engine in ('codebuddy','mixed') else None
    if engine in ('codebuddy','mixed') and not buddy_cmd:
        raise ValueError('未安装 CodeBuddy CLI')
    env = {k:v for k,v in os.environ.items() if k.upper() in (
        'SYSTEMROOT','WINDIR','COMSPEC','PATHEXT','PATH','LANG','LC_ALL','PYTHONUTF8','PYTHONDONTWRITEBYTECODE')}
    env.update(HOME=str(root), USERPROFILE=str(root), LOCALAPPDATA=str(root), APPDATA=str(root),
               TEMP=str(root), TMP=str(root), TMPDIR=str(root), CODEX_HOME=str(root / 'codex-home'),
               CODEBUDDY_CONFIG_DIR=str(root / 'codebuddy-home'), NO_PROXY='127.0.0.1,localhost',
               HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1')
    (root / 'codex-home').mkdir()
    stack.enter_context(patch.dict(os.environ, env, clear=True))
    stack.enter_context(patch('tempfile.tempdir', str(root)))
    stack.enter_context(patch.object(codebuddy, 'command', return_value=buddy_cmd))
    if codex_cmd:
        stack.enter_context(patch.object(codex, 'codex_command', return_value=codex_cmd))
    else:
        stack.enter_context(patch.object(codex, 'codex_command', side_effect=RuntimeError('不可用')))
    stack.enter_context(patch('sessions.model_store.SystemVault', return_value=MemoryVault()))


def connect(stack, engine, config):
    if engine == 'api':
        model = serve_model(stack)
        store = ModelStore(config.path.with_suffix('.models.sqlite3'))
        key = store.save(Endpoint('custom', model.base, model.model), model.secret, False, 100, 100)
        return key, model
    if engine == 'codebuddy':
        model = cases.serve(stack, ThreadingHTTPServer(('127.0.0.1', 0), cases.Model))
        os.environ.update(CODEBUDDY_API_KEY='local-fixture',
                          CODEBUDDY_BASE_URL=f'http://127.0.0.1:{model.server_port}/v1')
        model.turns, model.calls, model.results = [], [], []
        return engine, model
    model = cases.serve(stack, ThreadingHTTPServer(('127.0.0.1', 0), Echo))
    model.received, model.calls = [], []
    thread_params = codex.CodexSession.thread_params

    def local(self, settings, **options):
        args = thread_params(self, settings, **options)
        args['config']['model_providers.echo'] = dict(name='Echo', base_url=f'http://127.0.0.1:{model.server_port}/v1',
            wire_api='responses', requires_openai_auth=False, supports_websockets=False)
        args['cwd'] = str(config.path.parent.parent)
        return args

    stack.enter_context(patch.object(codex.CodexSession, 'thread_params', local))
    return engine, model


def phone_query(cfg, model, engine, finish, first, second, trigger, role):
    first_count = len(first.history()['items'])
    start = len(model.received) if engine == 'codex' else len(model.calls)
    portal = cfg.voice
    portal.port = 0
    origin = 'https://mobile.example.test'
    portal.desktop(role, dict(action='addQuery', revision=cfg.published_revision,
                             targetId='weekly-reminder', name='提醒进度', phrases='提醒处理了吗'))
    invitation = portal.desktop(role, dict(action='invite', origin=origin))
    pair = portal.mobile(origin, '', dict(action='pair', invite=invitation['url'].split('#pair=')[1], name='演示手机'))
    status = portal.desktop(role, dict(action='status'))
    portal.desktop(role, dict(action='approve', revision=status['revision'], id=status['pending'][0]['id'],
                             code=pair['code'], queryId=status['queries'][0]['id'], announce=True))

    def mobile(action, **body):
        return portal.mobile(origin, pair['token'], dict(action=action, **body))

    prepared = mobile('prepare', text='提醒处理了吗')
    assert prepared['kind'] == 'query'
    rid = prepared['requestId']
    calls = [('get_event_definition', dict(type=REQUEST)), (TOOL, {})]
    if engine == 'codex':
        model.calls = calls[:]
    else:
        model.next_call = lambda p, index, m: calls[index] if index < len(calls) else None
    for _ in range(2):
        mobile('confirm', requestId=rid)
    req = portal.requests[rid]
    assert req.target == second.target and req.reference['id'] == trigger.id
    finish(second, req.event.id)
    result = mobile('receipt', requestId=rid)
    assert result['state'] == 'done' and '已收到站内通知' in result['hint'] and '本周小结' not in str(result), result
    assert mobile('cue', requestId=rid)['text'] and not mobile('cue', requestId=rid)['text']
    with cfg.journal.db() as db:
        assert db.execute("SELECT count(*) FROM attempts WHERE id=? AND name=? AND state='ok'",
                          (req.event.id, TOOL)).fetchone()[0] == 1
    assert len(first.history()['items']) == first_count + int(first is second)
    assert len(second.history()['items']) == 3
    if engine == 'codex':
        for reply in model.received[start:]:
            names = {t.get('name') or t['type'] for t in reply['tools']}
            assert not names.intersection({'shell','shell_command','exec_command','apply_patch','view_image',
                                          'spawn_agent','web_search','image_generation','goals',
                                          'multi_agent_v1','multi_agent_v2'}), names
            available = set()
            namespace = 'mcp__secretary_events'
            for item in reply['tools']:
                if item.get('name') == namespace:
                    available.update(t['name'] for t in item['tools'])
                if item.get('name','').startswith(namespace+'__'):
                    available.add(item['name'].split('__')[-1])
            assert available == {'get_event_definition', TOOL}, available
    assert len(portal.desktop(role, dict(action='status'))['devices']) == 1
    portal.desktop(role, dict(action='revoke', id=status['pending'][0]['id']))
    print('通过', engine, '配对、授权查询、原事项权限、真实工具取证、单次提示、撤权', flush=True)


def run(engine, *, single=False):
    if engine not in ('codex','codebuddy','api'):
        raise ValueError('请选择 codex、codebuddy 或 api')
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='双秘书验收 '))).resolve()
        isolate(stack, engine, root)
        cfg = ConfigStore(root / 'workspace' / 'config.json')
        key, model = connect(stack, engine, cfg)
        hub = Conversations(cfg, registered())
        doc = cfg.read()
        doc.update(automationProvider=key)
        doc['secretary'].update(enabled=True, cwd=str(root))
        if engine == 'codex':
            doc['secretary'].update(model='gpt-5.1-codex', modelProvider='echo')
        doc = cfg.save(doc)
        role = DEFAULT if single else RID
        if single:
            child = hub
        else:
            doc['team'] = dict(roles=profiles(doc)+[
                dict(id=RID, name='助手乙', paused=False, instructions='第二位秘书的独立偏好', automationProvider=key)],
                assignments={})
            child = hub.create_role(RID, doc)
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
        first, second = hub.session(key), child.session(key)
        plan = json.loads((ROOT/'examples/weekly.json').read_text('utf-8'))
        def finish(session, ident):
            if engine == 'codex':
                completed_job(session, ident)
                assert not model.calls
                # 所有工具调用必须经本工作台授权。真实进程上核对提交给模型的原生能力。
                names = {t.get('name') or t['type'] for t in model.received[-1]['tools']}
                if not single:
                    assert not names.intersection({'shell','shell_command','exec_command','apply_patch','view_image',
                                                   'spawn_agent','web_search','image_generation'}), names
            else:
                cases.Workspace.finish(None, ident, session=session)

        def owner(session, text):
            now = datetime.now(timezone.utc)
            ev = adapters.make_event(CHAT_SOURCE, OWNER_MESSAGE, text, now.isoformat(), now, {'text':text})
            assert cfg.journal.route(cfg.read(), ev, session.enqueue, session.target)[1] == 'queued'
            finish(session, ev.id)

        for session in (first, second):
            if key != 'codex':
                session.first_use.check_now()
        lookup = ('get_event_definition', dict(type=OWNER_MESSAGE))
        if engine == 'codex':
            model.calls = [lookup]
        else:
            model.next_call = lambda p, i, m: lookup if i == 0 else None
        if not single:
            owner(first, 'isolated-first-only')
        first_history = first.history()['items']
        count = len(model.received) if engine == 'codex' else len(model.calls)
        before = cfg.read()
        if engine == 'codex':
            model.calls = [lookup, ('inspect_setup', dict(example='weekly')),
                           ('propose_setup', dict(mode='create', baseRevision=before['revision'], plan=plan))]
        else:
            model.next_call = cases.weekly_decision()
        owner(second, 'isolated-second-only')
        assert first.thread_id and (single or first.thread_id != second.thread_id)
        body = cases.dump((model.received if engine=='codex' else model.calls)[count:])
        assert 'isolated-first-only' not in body
        card = cfg.setup.visible(second)
        assert card and card['state'] == 'ready' and not card['blockers'], card
        assert (single or not cfg.setup.visible(first)) and cfg.read() == before
        decision = dict(op='setupDecision', id=card['id'], action='apply', threadId=second.thread_id,
                        assistantSelection=child.selection)
        workspace(decision, cfg, child.primary, agents.for_secretary(child.primary), None)
        saved = cfg.read()
        assert assigned(saved, 'weekly-reminder') == role
        trigger, = adapters.timer(saved['sources'][-1], None, datetime(2030,1,4,8,30,15,tzinfo=timezone.utc))
        if engine == 'codex':
            model.calls = [('get_event_definition', dict(type=trigger.type)), ('send_inbox_message', dict(
                kind='notice', purpose='weekly', caseKey=trigger.id, requestKey=trigger.id,
                title='本周小结', body='合成业务提醒'))]
        for _ in range(2):
            assert cfg.journal.route(saved, trigger, hub.primary.enqueue) == (['weekly-reminder'], 'queued')
        finish(second, trigger.id)
        with cfg.mailbox.db() as db:
            rows = db.execute("SELECT l.origin,t.role_id,t.target FROM letters l JOIN letter_targets t ON l.id=t.letter").fetchall()
        assert [tuple(row) for row in rows] == [(trigger.id, role, second.target)]
        assert (single or first.history()['items'] == first_history) and len(second.history()['items']) == 2
        thread_id = second.thread_id
        original_settings = second.settings()
        phone_query(cfg, model, engine, finish, first, second, trigger, role)
        if single:
            if engine == 'codex':
                model.calls = [lookup]
            else:
                model.next_call = lambda p, i, m: lookup if i == 0 else None
            owner(second, 'ordinary-follow-up')
            assert second.thread_id == thread_id and len(second.history()['items']) == 4
            assert second.settings()['sandbox'] == original_settings['sandbox']
            if engine == 'codex':
                assert 'inspect_setup' in cases.dump(model.received[-1]['tools'])
            print('通过', engine, '单秘书受限查询后续用本人会话和原工具', flush=True)
        else:
            assert first.history()['items'] == first_history
            print('通过', engine, '同连接双秘书、独立上文、工具试配、确认分工、定时业务和去重、唯一站内信', flush=True)
        assert not agents.turn_bridges


if __name__ == '__main__':
    run(sys.argv[1], single='--single' in sys.argv)
