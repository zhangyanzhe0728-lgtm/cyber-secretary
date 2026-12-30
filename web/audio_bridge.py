"""可选的本机语音前台 stdio MCP。配对存活期间只交草稿、看本进程上一条收件状态。"""
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from threading import Lock

from mcp.server.fastmcp import FastMCP

mcp = FastMCP('cyber-secretary-voice', log_level='WARNING')


class DraftBridge:
    def __init__(self):
        self.lock = Lock()
        self.token = self.last = self.content = ''

    def call(self, action, **fields):
        port = int(os.environ.get('CYBER_SECRETARY_QWEN_PORT', '8878'))
        if not 1024 <= port <= 65535:
            raise ValueError
        conn = HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            headers = {'Content-Type':'application/json', 'X-Voice-Bridge':'1'}
            if self.token:
                headers['Authorization'] = 'Bearer ' + self.token
            body = json.dumps(dict(action=action, **fields)).encode()
            conn.request('POST', '/api/bridge', body, headers)
            response = conn.getresponse()
            if response.status in (401, 403):
                self.token = self.last = self.content = ''
                raise PermissionError
            if response.status != 200:
                raise OSError
            return json.loads(response.read(32768))
        finally:
            conn.close()

    def execute(self, action, text=''):
        with self.lock:
            try:
                if not self.token:
                    if action != 'connect':
                        return '请先在电脑上开启配对，再调用 voice_connect。'
                    self.token = self.call('pair')['token']
                info = self.call('status')
                if info.get('query') or info.get('cloud') or info.get('announce'):
                    raise PermissionError
                who = '接收秘书为「' + info['roleName'] + '」。'
                if info['phase'] != 'ready':
                    return who + '请本人核对配对码 ' + info['code'] + '，并在电脑上确认。仅可发送草稿。'
                if action == 'connect':
                    return who + '已连接，只能向电脑交草稿。'
                if action == 'draft':
                    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 800:
                        return '草稿需要 1 到 800 字。'
                    digest = sha256(text.strip().encode()).hexdigest()
                    if digest != self.content:
                        prepared = self.call('prepare', text=text)
                        if prepared['kind'] != 'draft':
                            raise PermissionError
                        # 在提交前保留编号。同一内容重试仅查询，不能再次提交。
                        self.last, self.content = prepared['requestId'], digest
                        self.call('confirm', requestId=self.last)
                if not self.last:
                    return '本次连接还没有交过草稿。'
                state = self.call('receipt', requestId=self.last)['state']
                return who + {'draft':'草稿已交电脑，等待本人核对，尚未派单。',
                        'taken':'草稿已由电脑领取，等待本人核对。',
                        'closed':'草稿已由电脑处理，无法据此确认任务是否执行。'
                        }.get(state, '收件结果待核对，请在工作台检查。')
            except PermissionError:
                return '没有有效配对，请本人在电脑上开启 Qwen 配对，然后重新连接。'
            except Exception:
                return '暂时无法核对电脑端收件状态，请检查原工作台，不要重复提交。'


bridge = DraftBridge()


@mcp.tool()
def voice_connect() -> str:
    """本人已在电脑上开启配对时连接赛博秘书，等待本人核对。"""
    return bridge.execute('connect')


@mcp.tool()
def voice_draft(text: str) -> str:
    """仅将本人明确要求转交的文字作为待核对草稿交给电脑，不执行或批准任务。"""
    return bridge.execute('draft', text)


@mcp.tool()
def voice_progress() -> str:
    """只查询本次连接最后一份草稿的收件状态，不查询历史或业务结果。"""
    return bridge.execute('progress')


if __name__ == '__main__':
    mcp.run(transport='stdio')
