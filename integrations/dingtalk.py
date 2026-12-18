"""通过项目内钉钉 CLI 查询会话、接收消息并发布事件。"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import subprocess
import sys
import time
import threading
from collections import OrderedDict, deque

from events import EventBus
from events.impl.dingtalk import (
    MESSAGE_RECEIVED,
    REACTION_STREAM,
    DingTalkAccount,
    DingTalkGlobalConfig,
    DingTalkConversation,
    DingTalkConversationConfig,
    DingTalkMessageData,
    DingTalkMessageReceived,
    DingTalkSource,
    TextContent,
)
from vendor.dingtalk import EXECUTABLE

SHANGHAI = timezone(timedelta(hours=8))


def run_cli(arguments: list[str], account: DingTalkAccount | None = None) -> dict:
    result = subprocess.run(
        [str(EXECUTABLE), *arguments, *(['--profile', account.profile] if account else [])],
        capture_output=True, encoding='utf-8', errors='replace', timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    if result.returncode:
        raise RuntimeError(f'钉钉查询失败：{(result.stderr or result.stdout)[-800:]}')
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise ValueError('钉钉返回的数据格式不正确')
    return payload


def account_nicknames() -> dict[str, str]:
    """从本机已登录身份读取昵称，按完整 Profile 区分账号。"""
    payload = run_cli(['profile', 'list'])
    if payload.get('success') is not True or not isinstance(payload.get('profiles'), list):
        raise RuntimeError('无法读取钉钉账号昵称')
    return {item['profile']: item['userName'].strip() for item in payload['profiles']
            if isinstance(item, dict) and isinstance(item.get('profile'), str)
            and isinstance(item.get('userName'), str) and item['userName'].strip()}


def conversation_directory(account: DingTalkAccount):
    """读取有界目录。仅保留标识、名称、会话类型和可用的人数，不返回消息。"""
    # Shortcut 不保留单聊类型等原始字段，此处使用原子接口。
    payload = run_cli(['chat', 'list-all-conversations', '--limit', '100',
                      '--page-all', '--page-limit', '10', '--page-delay', '0'], account)
    # CLI 聚合多页时允许省略 success；显式失败或错误仍然拒绝。
    if payload.get('success', True) is not True or payload.get('error') or payload.get('errorMsg'):
        raise RuntimeError(payload.get('errorMsg') or '钉钉会话查询失败')
    result = payload.get('result', {})
    items = result.get('conversationList') if isinstance(result, dict) else None
    if not isinstance(items, list):
        raise ValueError('钉钉未返回会话列表')
    conversations = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = item.get('openConversationId')
        if not isinstance(cid, str) or not cid.strip() or cid != cid.strip():
            continue
        single = item.get('singleChat')
        if type(single) is not bool:
            continue
        conversation: DingTalkConversation = {
            'id': cid, 'name': next((item[k].strip() for k in ('conversationName','name','title')
                                    if isinstance(item.get(k), str) and item[k].strip()), cid),
            'type': 'direct' if single else 'group',
        }
        value = item.get('lastMsgCreateAt')
        try:
            recent = parse_time(value).timestamp() if value else 0
        except (ValueError, TypeError, OverflowError, OSError):
            recent = 0
        if cid in conversations and conversations[cid][1]['type'] != conversation['type']:
            raise ValueError('钉钉返回的会话类型不一致')
        count = item.get('memberCount')
        conversations[cid] = (recent, conversation, count if type(count) is int and count > 0 else None)
    paging = payload.get('paging', {})
    complete = (len(conversations)==len(items) and paging.get('sourceExhausted') is True
                and not any(paging.get(k) for k in ('truncated','hasMore','partial','error'))
                and paging.get('requestSatisfied', True) is True and not result.get('hasMore'))
    return [(c, n) for _, c, n in sorted(conversations.values(), key=lambda pair: pair[0], reverse=True)], complete


def list_conversations(account: DingTalkAccount, query: str = '', page: int = 1) -> dict:
    """按最近消息排序，查询时匹配名称或会话 ID。"""
    if type(page) is not int or page < 1:
        raise ValueError('页码必须为正整数')
    directory, complete = conversation_directory(account)
    keyword = query.casefold().strip()
    ordered = [conversation for conversation, _ in directory
               if not keyword or keyword in conversation['name'].casefold() or keyword in conversation['id'].casefold()]
    page_count = max(1, (len(ordered) + 9) // 10)
    page = min(page, page_count)
    return {'conversations': ordered[(page - 1) * 10:page * 10], 'total': len(ordered),
            'page': page, 'pageCount': page_count,
            'complete': complete}


def list_members(account: DingTalkAccount, conversation_id: str) -> dict:
    payload = run_cli(['chat', '+chat-members-list', '--conversation-id', conversation_id,
                       '--member-types', 'user', '--page-limit', '10'], account)
    if (payload.get('success', True) is not True or payload.get('error')
            or not isinstance(payload.get('users'), list)):
        raise ValueError('钉钉未返回群成员列表')
    members = {item['openDingtalkId']: {'id': item['openDingtalkId'],
               'name': item.get('memberGroupNick') or item.get('name') or item.get('nick') or item['openDingtalkId']}
               for item in payload['users'] if isinstance(item, dict)
               and isinstance(item.get('openDingtalkId'), str) and item['openDingtalkId'].strip()
               and item['openDingtalkId'] == item['openDingtalkId'].strip()}
    return {'members': list(members.values()), 'complete': (len(members)==len(payload['users'])
            and payload.get('complete') is True and not payload.get('hasMore') and not payload.get('failures'))}


def parse_time(value: str | int | float) -> datetime:
    """CLI 的无时区时间按北京时间解释，数字时间支持秒和毫秒。"""
    if type(value) in (int, float):
        return datetime.fromtimestamp(value / 1000 if value > 100000000000 else value, timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return (parsed.replace(tzinfo=SHANGHAI) if parsed.tzinfo is None else parsed).astimezone(timezone.utc)


def message_event_id(source_id, conversation_id, message_id):
    identity = json.dumps([source_id, MESSAGE_RECEIVED, conversation_id, str(message_id)])
    return 'evt_' + hashlib.sha256(identity.encode()).hexdigest()


class DingTalkReceiver:
    """单会话事件转换与筛选；由账号级实时通道提供消息。"""

    def __init__(self, source: DingTalkSource, bus: EventBus,
                 account: DingTalkAccount, global_config: DingTalkGlobalConfig,
                 conversation: DingTalkConversationConfig):
        if source.kind != 'dingtalk':
            raise ValueError('钉钉接入器需要 kind=dingtalk 的来源')
        for key in ('accountId',):
            if not isinstance(source.config.get(key), str) or not source.config[key].strip():
                raise ValueError(f'钉钉来源配置缺少 {key}')
        if source.config['accountId'] != account.id or not isinstance(account.profile, str) or not account.profile.strip():
            raise ValueError('钉钉聊天需要有效账号')
        interval = global_config['reconnectSeconds']
        if type(interval) not in (int, float) or not 1 <= interval <= 300:
            raise ValueError('reconnectSeconds 必须在 1–300 秒之间')
        if not isinstance(conversation, dict) or not {'id', 'name', 'type'} <= set(conversation) or set(conversation) - {'id', 'name', 'type', 'senders', 'onlyAtMe'}:
            raise ValueError('会话需要 id、name、type')
        if not isinstance(conversation['id'], str) or not conversation['id'].strip():
            raise ValueError('会话 ID 不能为空')
        if conversation['type'] not in ('group', 'direct'):
            raise ValueError('会话类型必须为 group 或 direct')
        if not isinstance(conversation['name'], str):
            raise ValueError('会话名称必须为字符串')
        if any(key in conversation for key in ('senders', 'onlyAtMe')) and conversation['type'] != 'group':
            raise ValueError('发送人和 @我 筛选仅用于群聊')
        senders = conversation.get('senders', [])
        if not isinstance(senders, list):
            raise ValueError('发送人必须为数组')
        sender_ids = set()
        for sender in senders:
            if not isinstance(sender, dict) or set(sender) != {'id', 'name'}:
                raise ValueError('发送人需要 id 和 name')
            if not isinstance(sender['id'], str) or not sender['id'].strip() or not isinstance(sender['name'], str):
                raise ValueError('发送人需要有效 ID 和名称')
            if sender['id'] in sender_ids:
                raise ValueError('不能重复选择发送人')
            sender_ids.add(sender['id'])
        if 'onlyAtMe' in conversation and type(conversation['onlyAtMe']) is not bool:
            raise ValueError('onlyAtMe 必须为布尔值')
        self.source = source
        self.account = account
        self.bus = bus
        self.conversation = {**conversation, 'name': conversation['name'] or conversation['id']}
        self._seen = OrderedDict()

    def to_event(self, message: dict) -> DingTalkMessageReceived:
        """将原始消息转换为钉钉消息事件；保留原始内容供后续读取。"""
        if not isinstance(message, dict) or message.get('conversationId') != self.conversation['id']:
            raise ValueError('消息所属会话与接入配置不一致')
        if not message.get('messageId') or message.get('createTime') is None:
            raise ValueError('消息缺少 messageId 或 createTime')
        content: list[TextContent] = []
        if isinstance(message.get('text'), str) and message['text']:
            content.append({'type': 'text', 'text': message['text']})
        data: DingTalkMessageData = {
            'messageId': str(message['messageId']),
            'conversation': {key: self.conversation[key] for key in ('id', 'name', 'type')},
            'sender': {
                'id': str(message['senderId']) if message.get('senderId') is not None else None,
                'name': str(message['sender']) if message.get('sender') is not None else None,
            },
            'content': content,
            'raw': message,
        }
        quote = message.get('quotedMessage')
        if isinstance(quote, dict):
            data['quote'] = quote
        reply_id = message.get('replyToMessageId') or (quote.get('messageId') if isinstance(quote, dict) else None)
        if reply_id:
            data['replyToMessageId'] = str(reply_id)
        return DingTalkMessageReceived(
            id=message_event_id(self.source.id, self.conversation['id'], message['messageId']),
            sourceId=self.source.id,
            occurredAt=parse_time(message['createTime']).isoformat(),
            receivedAt=datetime.now(timezone.utc).isoformat(),
            data=data,
        )

    @property
    def stream_type(self):
        if self.conversation['type'] == 'direct':
            return 'user_im_message_receive_o2o_all'
        if self.conversation.get('onlyAtMe'):
            return 'user_im_message_receive_at'
        return 'user_im_message_receive_group_all'

    def from_push(self, payload: dict, received_at: str) -> DingTalkMessageReceived | None:
        """来自真实通道和本机试配的输入使用同一个接收范围，不在此处发布。"""
        if payload.get('type') != self.stream_type or payload.get('conversation_id') != self.conversation['id']:
            return None
        if payload.get('projection_error'):
            raise ValueError('钉钉推送字段转换失败')
        senders = {item['id'] for item in self.conversation.get('senders', [])}
        if senders and payload.get('sender_open_dingtalk_id') not in senders:
            return None
        message = {'conversationId': payload.get('conversation_id'),
                   'messageId': payload.get('message_id'),
                   'createTime': payload.get('event_time') or payload.get('create_time') or payload.get('timestamp'),
                   'senderId': payload.get('sender_open_dingtalk_id'),
                   'sender': payload.get('sender'), 'text': payload.get('content')}
        quote = payload.get('quoted_message')
        if isinstance(quote, dict):
            message['quotedMessage'] = quote
            message['replyToMessageId'] = quote.get('message_id')
        event = self.to_event(message)
        event.receivedAt = received_at
        event.data['raw'] = payload
        return event

    def receive(self, payload: dict, received_at: str) -> bool:
        event = self.from_push(payload, received_at)
        return self.publish(event) if event is not None else False

    def publish(self, event):
        now = time.monotonic()
        while self._seen and (next(iter(self._seen.values())) < now - 86400 or len(self._seen) > 10000):
            self._seen.popitem(last=False)
        if event.id in self._seen:
            return False
        results = self.bus.publish(event)
        if not any(results.values()):
            self._seen[event.id] = now
        for subscription_id, error in results.items():
            if error is not None:
                print(f'订阅 {subscription_id} 处理失败：{error}', file=sys.stderr, flush=True)
        return True


class DingTalkStream:
    """一个账号的一类实时消息通道；CLI 复用该账号的底层 Stream 连接。

    只读线程将事件放入队列，总线仍由主工作线程串行调用。
    关闭 stdin 请求 CLI 退订并正常退出，不强杀共享 bus。
    """

    def __init__(self, profile, event_type, conversation_ids, inbox):
        self.profile = profile
        self.event_type = event_type
        self.conversation_ids = tuple(sorted(set(conversation_ids)))
        self.inbox = inbox
        self.process = None
        self.thread = None
        self.ready = False
        self.transport_connected = False
        self.state = 'starting'
        self.error = ''
        self.retry_at = 0
        self.failures = 0
        self.stopping = threading.Event()
        self.lock = threading.Lock()

    def command(self):
        if self.event_type == REACTION_STREAM:
            group, = self.conversation_ids
            return [str(EXECUTABLE), 'event', 'consume', self.event_type, '--group', group,
                    '--flatten', '-f', 'ndjson', '--profile', self.profile]
        scope = {'field': 'conversation_id', 'op': 'in', 'value': list(self.conversation_ids)}
        return [str(EXECUTABLE), 'event', 'consume', self.event_type,
                '--filter-json', json.dumps(scope), '--flatten', '-f', 'ndjson', '--profile', self.profile]

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.ready = False
        self.transport_connected = False
        self.state = 'starting'
        self.error = ''
        self.stopping.clear()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        tail = deque(maxlen=30)
        try:
            with self.lock:
                if self.stopping.is_set():
                    return
                self.process = subprocess.Popen(self.command(), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    encoding='utf-8', errors='replace', bufsize=1,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                process = self.process
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                if line.startswith('[event] ready'):
                    self.inbox.put((self, 'ready', None))
                elif line.startswith('[event] transport '):
                    try:
                        self.inbox.put((self, 'transport', json.loads(line[len('[event] transport '):])))
                    except ValueError:
                        tail.append(line)
                elif line.startswith('{') and line.endswith('}'):
                    try:
                        payload = json.loads(line)
                        received_at = datetime.now(timezone.utc).isoformat()
                        if payload.get('type') == self.event_type:
                            self.inbox.put((self, 'message', (payload, received_at)))
                        else:
                            tail.append(line)
                    except (ValueError, AttributeError):
                        self.inbox.put((self, 'error', '无法解析钉钉推送事件'))
                else:
                    tail.append(line)
            process.wait()
        except (OSError, ValueError) as exc:
            tail.append(str(exc))
        finally:
            with self.lock:
                if self.process:
                    self.process.stdout.close()
                    if self.process.stdin and not self.process.stdin.closed:
                        self.process.stdin.close()
            if not self.stopping.is_set():
                self.inbox.put((self, 'exit', '\n'.join(tail)[-2000:] or '实时接收进程已退出'))

    def stop(self):
        self.stopping.set()
        with self.lock:
            if self.process and self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()

    def join(self):
        if self.thread:
            self.thread.join(timeout=35)
            if self.thread.is_alive():
                raise RuntimeError('实时接收进程未完成退订，已停止自动重建以避免重复监听')
