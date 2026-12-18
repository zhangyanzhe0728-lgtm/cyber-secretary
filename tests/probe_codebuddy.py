"""可选的官方 CLI 验收。在临时用户目录中连接本机合成模型，不读取个人凭据。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from configuration import ConfigStore
from sessions import codebuddy
from sessions.codex import CodexCLI, CodexSession
from sessions.conversations import Conversations
from sessions.agent_cli import ConnectionIssue
from web.workspace import owner_message


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(request)
        if '等待取消' in str(request):
            self.server.waiting.set()
            self.server.finished.wait(20)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        try:
            for delta in [dict(role='assistant', content='模拟回复。'), {}]:
                data = dict(id='chatcmpl-local', object='chat.completion.chunk', created=int(time.time()),
                            model=request['model'], choices=[dict(index=0, delta=delta,
                            finish_reason=None if delta else 'stop')])
                self.wfile.write(('data: ' + json.dumps(data,ensure_ascii=False) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
        except ConnectionError:
            pass


def probe(folder, server):
    engine = codebuddy.CodeBuddy()
    try:
        engine.check()
    except ConnectionIssue as exc:
        assert exc.phase == 'login', exc.phase
    else:
        raise AssertionError('空白用户目录不应已有官方登录')
    os.environ.update(CODEBUDDY_API_KEY='local-fixture',
                      CODEBUDDY_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1')
    config = ConfigStore(folder / 'workspace' / 'config.json')
    main = CodexSession(config, config.path.parent)
    main.meta('threadId', 'private-codex-thread')
    main.thread_id = main.meta('threadId')
    with main.db() as db:
        db.execute("INSERT INTO jobs(id,event,status,answer,created_at) VALUES ('old','{}','completed','PRIVATE-CODEX-ONLY','0')")
    hub = Conversations(config, [CodexCLI(), engine])
    main = hub.primary
    selection = hub.configure(dict(op='connections', action='select', provider=engine.key,
                                   selection=hub.selection))
    assert selection['current'] == engine.key, selection
    assert not server.calls
    session = hub.text[engine.key]
    hub.start()

    def submit(key, message):
        args = dict(op='ownerMessage', requestKey=key, text=message, selection=hub.selection,
                    threadId=session.thread_id, revision=1, enable=False)
        receipt = owner_message(args, config, main)
        assert receipt == owner_message(args, config, main)
        return receipt['id']

    def wait_for(status):
        for _ in range(600):
            row = session.history()['items'][-1]
            if row['status'] not in ('pending','running'):
                assert row['status'] == status, (row['status'],row['error'])
                if status == 'completed':
                    assert row['answer'] == '模拟回复。'
                return
            time.sleep(.1)
        raise AssertionError('未收到终态')

    try:
        submit('test-chat-1', '只用于本机的合成文本')
        wait_for('completed')
        submit('test-chat-2', '接着整理')
        wait_for('completed')
        primary = [x for x in server.calls if 'handlingRules' in str(x) and
                   '你是赛博秘书' in str(x['messages'][0])]
        assert len(primary)==2, len(primary)
        assert '模拟回复。' in str(primary[1]) and '只用于本机的合成文本' in str(primary[1])
        third=submit('test-chat-3','等待取消')
        assert server.waiting.wait(50)
        assert session.interrupt(third)=='interrupting'
        wait_for('stopped')
        assert len(session.history()['items'])==3
        assert all(not call.get('tools') for call in server.calls)
        assert all(marker not in str(server.calls) for marker in (
            'PRIVATE-CODEX-ONLY', 'private-codex-thread', 'PRIVATE-PARENT-FILE'))
        assert not config.read()['secretary']['enabled']
        print('原生 CodeBuddy Code 通过，检查未登录、连接检测、两轮上下文、重复提交、工具隔离和原生取消回执。')
    finally:
        server.finished.set()
        hub.close()


if __name__=='__main__':
    program = codebuddy.command()
    if not program:
        raise SystemExit('请先安装官方 CodeBuddy Code CLI，本脚本不会自动下载。')
    with tempfile.TemporaryDirectory(prefix='对话验收 ') as root:
        home = Path(root)
        (home/'AGENTS.md').write_text('PRIVATE-PARENT-FILE', 'utf-8')
        env = {k:v for k,v in os.environ.items() if k.upper() in (
            'SYSTEMROOT','PATH','WINDIR','COMSPEC','PATHEXT','TMP','TEMP','TMPDIR')}
        env.update(HOME=root, USERPROFILE=root, APPDATA=root, LOCALAPPDATA=root,
                   CODEBUDDY_CONFIG_DIR=str(home/'.codebuddy'), NO_PROXY='127.0.0.1,localhost',
                   HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1')
        with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
            server.waiting, server.finished, server.calls = threading.Event(), threading.Event(), []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with (patch.dict(os.environ, env, clear=True), patch.object(codebuddy,'command',return_value=program),
                      patch('tempfile.tempdir', root)):
                    probe(home, server)
            finally:
                server.shutdown()
