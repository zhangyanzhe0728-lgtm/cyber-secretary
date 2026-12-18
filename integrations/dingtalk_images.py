"""按需读取已接收的钉钉图片，原文件仅在本次工具调用期间存在。"""
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from sessions.transparency import DINGTALK_SECONDS
from vendor.dingtalk import EXECUTABLE


IMAGE_MARKER = re.compile(r'\[图片消息\]\(mediaId=([^\s()]+)\)')
MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 32_000_000


def image_event(secretary, agents, caller):
    """秘书只能读当前事件。获授权的子任务只能读派单事件。"""
    if not secretary:
        raise PermissionError('没有可核对的秘书会话')
    if caller == 'secretary':
        with secretary.db() as db:
            row = db.execute("SELECT event FROM jobs WHERE status='running'").fetchone()
    else:
        task = agents.owned_task(caller, 'secretary')
        if task['caller_thread_id'] != secretary.thread_id:
            raise PermissionError('派单会话已变化')
        with agents.session(task).db() as db:
            current = db.execute("SELECT event FROM jobs WHERE status='running'").fetchone()
        dispatch = json.loads(current['event']) if current else {}
        if dispatch.get('type') != 'agent.message':
            raise PermissionError('请在处理派单时读取图片')
        origin = dispatch['data'].get('imageEventId')
        with secretary.db() as db:
            row = db.execute('SELECT event FROM jobs WHERE id=?', (origin,)).fetchone()
    event = json.loads(row['event']) if row else {}
    if event.get('type') != 'dingtalk.message.received':
        raise PermissionError('当前任务未关联钉钉消息')
    return event


def image_account(document, event, args):
    required = {'conversationId', 'messageId', 'mediaId'}
    if (not isinstance(args, dict) or not required <= args.keys() <= required | {'sourceId'}
            or any(not isinstance(v, str) or not v.strip() or len(v) > 1024 or '\0' in v for v in args.values())):
        raise ValueError('请提供 conversationId、图片所属 messageId、mediaId，可选 sourceId')
    data = event['data']
    cid = args['conversationId']
    if args.get('sourceId', event['sourceId']) != event['sourceId'] or cid != data['conversation']['id']:
        raise PermissionError('图片不属于当前消息的来源或会话')
    if args['messageId'] == data['messageId']:
        texts = [item['text'] for item in data['content'] if item['type'] == 'text']
    else:
        quote = data.get('quote') or {}
        quoted_id = quote.get('message_id') or quote.get('messageId') or data.get('replyToMessageId')
        if (args['messageId'] != quoted_id or data.get('replyToMessageId', quoted_id) != quoted_id
                or (quote.get('conversation_id') or quote.get('conversationId') or cid) != cid):
            raise PermissionError('图片消息 ID 与正文及引用均不匹配')
        texts = [quote.get('content') or quote.get('text')]
    if not any(isinstance(t, str) and args['mediaId'] in IMAGE_MARKER.findall(t) for t in texts):
        raise PermissionError('在指定消息中未找到该图片标识，请核对图片所属消息')
    source = next((s for s in document['sources'] if s['kind'] == 'dingtalk' and s['id'] == event['sourceId']
                   and any(c['id'] == cid for c in s['config']['conversations'])), None)
    if not source:
        raise PermissionError('该会话已不在当前钉钉事件源内')
    return next(a['profile'] for a in document['dingtalk']['accounts'] if a['id'] == source['config']['accountId'])


def read_image(path):
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError('图片校验需要安装 Pillow') from exc
    if path.is_symlink() or not path.is_file():
        raise ValueError('钉钉未返回图片文件')
    with path.open('rb') as src:
        raw = src.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('图片超过 8 MiB，请提供较小的图片')
    try:
        with Image.open(BytesIO(raw), formats=('PNG', 'JPEG', 'WEBP', 'GIF')) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError('图片分辨率过高，请提供较小的图片')
            mime = Image.MIME[image.format]
            image.verify()
    except (Image.DecompressionBombError, OSError, SyntaxError, EOFError) as exc:
        raise ValueError('图片损坏或不支持，仅可读取 PNG、JPEG、WebP、GIF') from exc
    return {'type': 'image', 'mimeType': mime, 'data': base64.b64encode(raw).decode('ascii')}


def verified_download(config, event, args):
    """工作台与模型都只能使用原来收件的身份和仍有效的接收范围。"""
    if event.get('type') != 'dingtalk.message.received':
        raise PermissionError('只允许读取原始钉钉消息中的图片')
    with config.journal.db() as db:
        row = db.execute("SELECT revision FROM inbox WHERE id=? AND source=? AND type=?",
                         (event['id'], event['sourceId'], event['type'])).fetchone()
    if not row or row[0] is None:
        raise PermissionError('找不到原始收件配置，不能下载图片')

    def identity(doc):
        profile = image_account(doc, event, args)
        source = next(s for s in doc['sources'] if s['id']==event['sourceId'])
        chat = next(c for c in source['config']['conversations'] if c['id']==args['conversationId'])
        return (source['config']['accountId'], profile, chat.get('type'), bool(chat.get('onlyAtMe')),
                {member['id'] for member in chat.get('senders', [])})

    original = config.journal.revision(row[0])
    current = config.read()
    if identity(original) != identity(current):
        raise PermissionError('钉钉账号或接收范围已变化，不能用新配置读取旧消息')
    return download_image(current, event, args)


def download_image(document, event, args):
    profile = image_account(document, event, args)
    command = [str(EXECUTABLE.resolve()), 'chat', '+messages-resource-download', '--type=mediaId',
               '--message-id=' + args['messageId'], '--open-conversation-id=' + args['conversationId'],
               '--resource-id=' + args['mediaId'], '--output=./received.img', '--profile=' + profile, '-f', 'json']
    try:
        with TemporaryDirectory(prefix='secretary-image-') as directory:
            result = subprocess.run(command, cwd=directory, timeout=DINGTALK_SECONDS, stdin=subprocess.DEVNULL,
                                    capture_output=True, encoding='utf-8', errors='replace',
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            if result.returncode:
                # 原始错误可能带有临时下载地址、身份信息等，不回传给模型。
                raise RuntimeError(f'钉钉图片下载失败（退出码 {result.returncode}），请核对账号权限及资源有效期')
            return read_image(Path(directory) / 'received.img')
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('钉钉图片下载超时，未读取到图片') from exc
    except OSError as exc:
        raise RuntimeError('无法运行钉钉下载工具或读取临时文件') from exc
