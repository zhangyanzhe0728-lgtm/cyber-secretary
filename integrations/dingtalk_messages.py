"""钉钉普通引用回复，按账号路由并持久化发送幂等状态。"""
from contextlib import contextmanager
import hashlib
from functools import partial
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from datetime import datetime, timezone

from events.impl.dingtalk import DingTalkAccount
from . import dingtalk_digest
from vendor.dingtalk import EXECUTABLE
from sessions.roles import assigned, role_of
from sessions.transparency import DINGTALK_RATE_LIMIT_SECONDS, DINGTALK_SECONDS

TOOL_NAME = 'reply_dingtalk_message'


class DingTalkRateLimit(RuntimeError):
    """IM 明确拒绝发送。超时、回执缺失和非结构化错误不得推断为限流。"""


def _check_rate_limit(payload):
    if not isinstance(payload, dict) or payload.get('success') is True:
        return
    error = payload.get('error')
    if not isinstance(error, dict) or any(
            obj.get(k) for obj in (payload, error)
            for k in ('messageId', 'openMessageId', 'deliveryStatus', 'result', 'data')):
        return
    if (error.get('category') == 'api' and error.get('reason') == 'business_error'
            and error.get('server_key') == 'im' and str(error.get('server_error_code')) == '430104'):
        raise DingTalkRateLimit('钉钉限流（430104），本次发送被拒绝。')


def reply_message(account, conversation_id, message_id, content, key, *, dry_run=False):
    args = [str(EXECUTABLE), 'chat', '+messages-reply', '--as=user',
            '--group=' + conversation_id, '--message-id=' + message_id,
            '--content=-', '--body-stdin', '--idempotency-key=' + key,
            '--wait-delivery', '--yes', '--profile=' + account.profile, '-f', 'json']
    return _invoke(args, content, dry_run)


def group_message(account, conversation_id, at_all, content, key, *, dry_run=False):
    args = [str(EXECUTABLE), 'chat', '+messages-send', '--as=user',
            '--group=' + conversation_id, '--text=-', '--body-stdin', '--idempotency-key=' + key,
            '--wait-delivery', '--yes', '--profile=' + account.profile, '-f', 'json']
    if at_all:
        args.append('--at-all')
    return _invoke(args, content, dry_run)


def self_identity(account):
    """从指定组织的登录身份解析本人，拒绝昵称匹配和 CLI 默认账号回退。"""
    from .dingtalk import run_cli
    data = run_cli(['contact', 'user', 'get-self'], account)
    rows = data.get('result')
    if (data.get('success') is not True or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], dict)):
        raise ValueError('无法唯一核实当前钉钉身份')
    user = rows[0].get('orgEmployeeModel')
    if (not isinstance(user, dict)
            or not all(isinstance(user.get(k), str) and user[k].strip() and ',' not in user[k]
                       for k in ('corpId', 'userId', 'openDingTalkId'))
            or account.profile != user['corpId'] + ':' + user['userId']):
        raise ValueError('钉钉登录组织或用户与授权账号不一致')
    return user['openDingTalkId'], user.get('orgUserName') or account.name


def self_message(account, recipient, at_all, content, key, *, dry_run=False, body_format='text', link_hosts=()):
    if at_all is not False or recipient != account.profile:
        raise ValueError('本人通知不能指定其他收件人或提醒所有人')
    if body_format not in ('text', 'markdown'):
        raise ValueError('不支持的本人通知格式')
    if body_format == 'markdown':
        dingtalk_digest.validate_markdown(content, link_hosts)
    # 身份核对和发送共用原通知超时，避免桥接请求已超时后才开始发送。
    deadline = time.monotonic() + DINGTALK_SECONDS
    open_id, _ = self_identity(account)
    remaining = deadline - time.monotonic()
    if remaining < 1:
        raise ValueError('本人身份核对超时，未执行发送')
    return _invoke([str(EXECUTABLE), 'chat', '+messages-send', '--as=user',
                    '--open-dingtalk-id=' + open_id, '--' + body_format + '=-', '--body-stdin',
                    '--idempotency-key=' + key, '--wait-delivery', '--yes',
                    '--profile=' + account.profile, '-f', 'json'], content, dry_run, timeout=remaining)


def _invoke(args, content, dry_run, *, timeout=DINGTALK_SECONDS):
    if dry_run:
        args.append('--dry-run')
    result = subprocess.run(args, input=content, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode:
        # 仅在 CLI 返回完整错误对象时允许后续人工重试。不能按 stderr 片段匹配。
        try:
            # stdout 中已有回执时，不能把 stderr 的错误判成明确未发送。
            _check_rate_limit(json.loads((result.stdout or '').strip() or result.stderr))
        except (TypeError, ValueError):
            pass
        raise RuntimeError('钉钉发送未确认成功，请核对原会话和 CLI 登录状态')
    payload = json.loads(result.stdout)
    _check_rate_limit(payload)
    if not isinstance(payload, dict):
        raise ValueError('钉钉返回的数据格式不正确')
    if payload.get('success') is False:
        raise RuntimeError('钉钉发送未确认成功')
    return payload


class DingTalkMessages:
    def __init__(self, config, directory, sender=reply_message):
        self.config, self.sender = config, sender
        self.path = Path(directory) / 'dingtalk-messages.sqlite3'
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS replies (caller TEXT, request_key TEXT, '
                       'fingerprint TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(caller,request_key))')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def reply_origin(self, arguments, agents, retry=False):
        if set(arguments) != {'reportId'} or not isinstance(arguments['reportId'],str):
            raise ValueError('仅接受 reportId')
        ident = arguments['reportId']
        origin, message_id, parts = agents.verified_origin(ident, retry)
        # 按原派单命中的订阅快照排版。重试不能因设置变更而改变正文或重发已送达的部分。
        subscription = next(s for s in self.config.journal.matched(origin['eventId'])
                            if s['id'] == origin['subscription'])
        if subscription.get('replyMode') == 'single':
            parts = ['\n\n'.join(parts)]
        receipts = []
        if retry:
            self.config.journal.check_delivery(ident)
            with self.config.journal.db() as db:
                previous = db.execute('SELECT detail FROM receipts WHERE id=? ORDER BY part DESC LIMIT 1',(ident,)).fetchone()
            if not previous or json.loads(previous[0])['status'] not in ('failed','rejected'):
                raise ValueError('仅明确未发送的分条可以人工重试')
        for index, part in enumerate(parts, 1):
            agents.verified_origin(ident, retry)
            with self.config.lock:
                doc = self.config.read()
                if 'team' in doc and assigned(doc, origin['subscription']) != role_of(agents.secretary):
                    raise PermissionError('原消息的负责秘书已变化，不能继续回复')
                result = self._send(doc, dict(sourceId=origin['sourceId'],conversationId=origin['conversationId'],
                    messageId=message_id,content=part,requestKey=f"origin:{origin['eventId']}:{index}"),
                    'secretary', doc['secretary']['availableTools'], origin['accountId'], retry=retry)
            receipts.append(result)
            self.config.journal.receipt(ident,index,result,total_parts=len(parts))
            if result['status'] not in ('delivered','sent','success'):
                break
        return dict(total=len(parts),receipts=receipts)

    def call(self, arguments, caller_id='secretary', available_tools=()):
        document = self.config.read()
        # 普通回复重试仍走原工具审批，只有明确限流且已过冷却时间才能重新提交。
        return self._send(document, arguments, caller_id, available_tools, retry_limited=True)

    def _send(self, document, arguments, caller_id, available_tools, expected_account=None,
              retry=False, retry_limited=False):
        configured = document['secretary']['mcpServers']['events']
        if (TOOL_NAME not in available_tools or not configured['enabled'] or
                TOOL_NAME not in {t['name'] for t in configured['tools']}):
            raise PermissionError('钉钉回复工具未对当前会话启用')
        required = {'conversationId', 'messageId', 'content', 'requestKey'}
        if not isinstance(arguments, dict) or not required <= arguments.keys() or arguments.keys() - required - {'sourceId'}:
            raise ValueError('请提供 conversationId、messageId、content、requestKey，可选 sourceId')
        if any(not isinstance(value, str) or not value.strip() for value in arguments.values()):
            raise ValueError('回复参数必须为非空字符串')
        if len(arguments['content'].encode('utf-8')) > 256 * 1024:
            raise ValueError('回复正文不能超过 256 KiB')
        sources = [source for source in document['sources'] if source['kind'] == 'dingtalk'
                   and any(c['id'] == arguments['conversationId'] for c in source['config']['conversations'])
                   and (not arguments.get('sourceId') or source['id'] == arguments['sourceId'])]
        accounts = {source['config']['accountId'] for source in sources}
        if not accounts:
            raise ValueError('目标会话不在所选钉钉事件源中，请核对 conversationId/sourceId')
        if len(accounts) != 1:
            raise ValueError('该会话配置了多个钉钉账号，请用 sourceId 明确发送账号')
        if expected_account is not None and accounts != {expected_account}:
            raise PermissionError('原始派单账号与当前配置不一致')
        account = DingTalkAccount(**next(a for a in document['dingtalk']['accounts'] if a['id'] in accounts))
        return self._deliver(account, arguments, caller_id, self.sender, arguments['messageId'],
                             retry=retry, retry_limited=retry_limited)

    def notify(self, account, target, event_id, content):
        # 独立于引用回复的幂等空间。一个事件只能发送一条，目标和 @ 范围来自订阅。
        args = dict(conversationId=target['conversationId'], messageId=None, content=content,
                    requestKey='notice:' + event_id)
        return self._deliver(account, args, 'group-notice', group_message, target['atAll'])

    def notify_self(self, account, event_id, content, *, body_format='text', link_hosts=()):
        args = dict(conversationId=account.profile, messageId=None, content=content,
                    requestKey='notice:' + event_id)
        sender = partial(self_message, body_format=body_format, link_hosts=link_hosts)
        return self._deliver(account, args, 'self-notice', sender, False)

    def _deliver(self, account, arguments, caller_id, sender, reference, *, retry=False, retry_limited=False):
        fingerprint = hashlib.sha256(json.dumps([account.profile, arguments['conversationId'],
            reference, arguments['content']], ensure_ascii=False).encode()).hexdigest()
        key = 'cs-' + hashlib.sha256((caller_id + '\0' + arguments['requestKey']).encode()).hexdigest()
        result = {'status': 'unknown', 'conversationId': arguments['conversationId'],
                  'replyToMessageId': arguments['messageId'], 'requestKey': arguments['requestKey'],
                  'idempotencyKey': key, 'messageId': None,
                  'notice': '发送中或结果未确认，请勿换 requestKey 重发；先核对原会话和发送回执。'}
        if arguments['messageId'] is None:
            result['atAll'] = reference
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT fingerprint,result FROM replies WHERE caller=? AND request_key=?',
                             (caller_id, arguments['requestKey'])).fetchone()
            if old:
                if old[0] != fingerprint:
                    raise ValueError('相同 requestKey 不能用于不同的回复内容、消息或账号')
                previous = json.loads(old[1])
                # 兼容旧版记录。原始诊断信息和完整回包不再进入会话。
                previous.pop('receipt', None)
                if previous.get('error'):
                    previous['error'] = '请在原会话核对发送结果'
                limited = previous.get('errorCode') == '430104' and previous['status'] == 'rejected'
                if (previous['status'] not in ('failed','rejected')
                        or not (retry or (limited and retry_limited))):
                    return {**previous, 'deduplicated': True}
                if limited and time.time() < previous['retryAt']:
                    if retry:
                        raise ValueError(previous['notice'])
                    return {**previous, 'deduplicated': True}
                db.execute('DELETE FROM replies WHERE caller=? AND request_key=?',(caller_id,arguments['requestKey']))
            # 先落盘再发送；进程中断、并发或 HTTP 超时重试均不会再发一次。
            # 真实重试可能得到完全相同的错误。回放沿用这次发起时间，便于核对相同的交付凭据。
            result['attemptedAt'] = datetime.now(timezone.utc).isoformat()
            db.execute('INSERT INTO replies VALUES (?,?,?,?)',
                       (caller_id, arguments['requestKey'], fingerprint, json.dumps(result, ensure_ascii=False)))
        try:
            sent_at = datetime.now(timezone.utc).isoformat()
            payload = sender(account, arguments['conversationId'], reference, arguments['content'], key)
            delivery = payload.get('deliveryStatus', 'unknown')
            if delivery not in ('sent','delivered','success','failed','rejected'):
                delivery = 'unknown'
            mid = payload.get('messageId') or payload.get('openMessageId')
            if type(mid) not in (str,int) or len(str(mid))>1024:
                mid = None
            result.update(status=delivery, messageId=mid)
            if delivery in ('delivered', 'sent', 'success'):
                result['sentAt'] = sent_at
                result.pop('notice', None)
            else:
                result['notice'] = '请核对原会话的送达回执，不要更换 requestKey 重发。'
        except DingTalkRateLimit as exc:
            retry_at = math.ceil(time.time()) + DINGTALK_RATE_LIMIT_SECONDS
            after = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(retry_at))
            result.update(status='rejected', errorCode='430104', error=str(exc), retryAt=retry_at,
                          notice=f'钉钉限流。请先核对原会话，{after} 后可按原文和原 requestKey 重试。')
        except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
            result['error'] = '发送结果未确认，请在原会话核对。' + type(exc).__name__
        with self.db() as db:
            db.execute('UPDATE replies SET result=? WHERE caller=? AND request_key=?',
                       (json.dumps(result, ensure_ascii=False), caller_id, arguments['requestKey']))
        return result
