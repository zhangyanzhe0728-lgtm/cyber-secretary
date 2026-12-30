"""自愿使用的单次通义转写。浏览器本地识别不经过此入口。"""
import base64
import binascii
import json
import os
import re
import struct
from threading import BoundedSemaphore
from time import monotonic

import httpx

# 只接收本机录音器输出的规范 PCM，不解析任意媒体、路径或远程地址。
_HEADER = struct.Struct('<4sI4s4sIHHIIHH4sI')
_RATE = 16000
_MAX_BYTES = _HEADER.size + _RATE * 2 * 20
_MAX_RESPONSE = 64 * 1024
_SLOTS = BoundedSemaphore(2)
_connection = None
_BAD_AUDIO = '请重新录制不超过 20 秒的语音。'
_NO_RESULT = '未收到完整的转写结果，录音未重发。请重说或打字。'


def load_environment():
    """只在本机服务启动时读取，之后启动的助手和工具均不继承这两项。"""
    global _connection
    workspace = os.environ.pop('CYBER_SECRETARY_ASR_WORKSPACE', '').strip()
    key = os.environ.pop('CYBER_SECRETARY_ASR_KEY', '').strip()
    _connection = None
    if (re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', workspace)
            and re.fullmatch('[!-~]{1,512}', key)):
        _connection = f'https://{workspace}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions', key


def _validate_audio(value):
    if not isinstance(value, str) or len(value) > ((_MAX_BYTES + 2) // 3) * 4:
        raise ValueError(_BAD_AUDIO)
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError(_BAD_AUDIO) from None
    size = len(raw) - _HEADER.size
    if (size <= 0 or size % 2 or len(raw) > _MAX_BYTES
            or _HEADER.unpack_from(raw) != (b'RIFF', len(raw)-8, b'WAVE', b'fmt ', 16, 1, 1,
                                             _RATE, _RATE * 2, 2, 16, b'data', size)):
        raise ValueError(_BAD_AUDIO)


def _request(url, key, wav):
    data = {'model': 'qwen3-asr-flash', 'stream': False,
            'messages': [{'role': 'user', 'content': [
                {'type': 'input_audio', 'input_audio': {'data': 'data:audio/wav;base64,' + wav}}]}]}
    headers = {'Authorization': 'Bearer ' + key, 'Accept-Encoding': 'identity'}
    deadline = monotonic() + 30
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(20, connect=5)) as client:
            with client.stream('POST', url, json=data, headers=headers) as reply:
                if reply.status_code != 200:
                    raise ValueError()
                result = bytearray()
                for chunk in reply.iter_bytes():
                    if len(result) + len(chunk) > _MAX_RESPONSE or monotonic() > deadline:
                        raise ValueError()
                    result.extend(chunk)
        choice = json.loads(result)['choices'][0]
        text = choice['message']['content']
        if (choice['finish_reason'] != 'stop' or not isinstance(text, str) or not text.strip()
                or len(text) > 8000 or '\0' in text):
            raise ValueError()
        # 不把不能安全编码的内容传给工作台的响应处理器。
        text.encode('utf-8')
        return {'text': text.strip()}
    except (httpx.HTTPError, httpx.StreamError, OSError, LookupError, ValueError, TypeError, RecursionError):
        # 远端响应或异常详情可能含音频、地址和认证信息。
        raise ValueError(_NO_RESULT) from None


def handle(document):
    connection = _connection
    if document == {'action': 'status'}:
        return {'available': bool(connection)}
    if (not isinstance(document, dict) or set(document) != {'action', 'wav', 'consent'}
            or document['action'] != 'transcribe' or document['consent'] is not True):
        raise ValueError('请先确认将本次录音交给通义转写。')
    if not connection:
        raise ValueError('工作台未配置通义语音识别，请使用本机识别或打字。')
    _validate_audio(document['wav'])
    if not _SLOTS.acquire(blocking=False):
        raise ValueError('转写正在进行，请稍后重新口述。')
    try:
        return _request(*connection, document['wav'])
    finally:
        _SLOTS.release()
