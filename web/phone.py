"""配对、草稿与单次确认。只保存在当前持有数据目录锁的工作台进程里。"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os
import secrets
from threading import RLock
import time
import unicodedata

from events.impl.voice import REQUEST, phrases
from events.registry import make_event
from events.routing import evaluate
from integrations import voice_queries as queries
from sessions.conversations import browser_tab
from sessions.roles import profile
from web import transcribe
from web.phone_transport import BRIDGE, DeviceServer, qr, trusted_origin


_DRAFT_STATES = ('draft', 'taken', 'transferring')


class DeviceError(ValueError):
    """可以展示给设备的受控说明。"""


def _key(value):
    return sha256(value.encode()).hexdigest()


def _text(value, limit, multiline=False):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or any(unicodedata.category(c) in ('Cc', 'Cs') and not (multiline and c in '\t\r\n')
                   or unicodedata.bidirectional(c) in ('RLO','LRO','RLE','LRE','PDF','LRI','RLI','FSI','PDI')
                   for c in value)):
        raise DeviceError('请核对输入内容和字数')
    return value.strip()


@dataclass
class Invitation:
    id: str
    origin: str
    digest: str
    expires: float


@dataclass
class Device:
    id: str
    name: str
    role: str
    origin: str
    code: str
    expires: float
    ready: bool = False
    grant: dict | None = None
    announce: bool = False
    cloud: bool = False
    invalid: bool = False
    revision: int = 0
    last_audio: float = 0

    @property
    def bridge(self):
        return self.origin == BRIDGE


@dataclass
class Request:
    id: str
    device: Device
    revision: int
    text: str
    label: str
    expires: float
    reference: dict | None = None
    state: str = 'pending'
    event: object = None
    target: str = ''
    evidence: str = ''
    played: bool = False
    holder: str = ''
    confirmed: float = 0
    expires_at: int = 0


class VoicePortal:
    """所有权在服务端绑定。持有设备锁时不等待配置、事件库、会话锁或外部 I/O。"""
    def __init__(self, config, hub, maintenance=None, *, port=None):
        self.config, self.hub, self.maintenance = config, hub, maintenance
        self.lock = RLock()
        self.invites, self.devices, self.requests = {}, {}, {}
        self.closed = False
        self.listener = None
        self.bridge_listener = None
        self.origin = ''

        def listen_port(variable, fallback):
            try:
                value = int(os.environ.get(variable, fallback))
            except ValueError:
                return -1
            return value if 1024 <= value <= 65535 else -1

        self.port = port if port is not None else listen_port('CYBER_SECRETARY_PHONE_PORT', 8877)
        self.bridge_port = 0 if port == 0 else listen_port('CYBER_SECRETARY_QWEN_PORT', 8878)

    def close(self):
        with self.lock:
            self.closed = True
            self.devices.clear()
            self.invites.clear()
            self.requests.clear()
            listener, self.listener = self.listener, None
            bridge, self.bridge_listener = self.bridge_listener, None
        if listener:
            listener.close()
        if bridge:
            bridge.close()

    def accepts(self, origin):
        with self.lock:
            return not self.closed and (any(i.origin == origin for i in self.invites.values())
                                        or any(d.origin == origin for d in self.devices.values()))

    def _prune(self):
        if self.closed:
            raise PermissionError('工作台正在关闭')
        now = time.monotonic()
        for role, invite in list(self.invites.items()):
            if now >= invite.expires:
                del self.invites[role]
        for key, device in list(self.devices.items()):
            if now >= device.expires:
                del self.devices[key]
        live = {d.id for d in self.devices.values()}
        for rid, req in list(self.requests.items()):
            if (req.device.id not in live or now >= req.expires
                    or req.device.invalid and req.state in _DRAFT_STATES):
                del self.requests[rid]

    def _invite(self, role, origin):
        origin = trusted_origin(origin, self.port)
        secret = secrets.token_urlsafe(32)
        with self.lock:
            self._prune()
            try:
                if origin == BRIDGE and not self.bridge_listener:
                    self.bridge_listener = DeviceServer(self, bridge=True)
                    self.bridge_port = self.bridge_listener.server_port
                elif origin != BRIDGE and not self.listener:
                    self.listener = DeviceServer(self)
                    self.port = self.listener.server_port
            except (OSError, OverflowError):
                raise ValueError('配对入口未能启动，请检查专用端口是否有效或被占用') from None
            if origin == BRIDGE:
                if any(d.bridge for d in self.devices.values()):
                    raise DeviceError('本机语音前台已有连接。请到原秘书的配对设备中解除或拒绝，再发起新配对。')
                if any(i.origin == BRIDGE and owner != role for owner, i in self.invites.items()):
                    raise DeviceError('本机语音前台已有其他秘书的邀请，请先撤销或等待到期。')
            elif origin.startswith('https://'):
                self.origin = origin
            invite = self.invites[role] = Invitation(secrets.token_hex(12), origin, _key(secret), time.monotonic()+180)
        url = '' if origin == BRIDGE else origin + '/#pair=' + secret
        return dict(id=invite.id, url=url, expiresIn=180, bridge=origin == BRIDGE, qr=qr(url) if url else '')

    def _pair(self, origin, data, doc):
        bridge = origin == BRIDGE
        name = 'Qwen Audio Agent' if bridge else _text(data.get('name'), 24)
        digest = '' if bridge else _key(_text(data.get('invite'), 80))
        with self.lock:
            self._prune()
            if len(self.devices) >= 24:
                raise DeviceError('连接数量已达上限，请在工作台移除不再使用的设备')
            role = next((role for role, entry in self.invites.items() if entry.origin == origin
                         and (bridge or secrets.compare_digest(entry.digest, digest))), None)
            if role is None or profile(doc, role)['paused']:
                raise PermissionError
            del self.invites[role]
            token = secrets.token_urlsafe(32)
            device = self.devices[_key(token)] = Device(secrets.token_hex(12), name, role, origin,
                f'{secrets.randbelow(1000000):06d}', time.monotonic()+180)
            return dict(token=token, code=device.code, roleName=profile(doc, role)['name'])

    def draft_count(self, role):
        return sum(self._visible_draft(r, role) for r in self._drafts(role))

    def _drafts(self, role=None):
        """核对暂存中及尚未完成领取的草稿，不把配对撤销前的请求带入新权限。"""
        with self.lock:
            if self.closed:
                return ()
            self._prune()
            pending = [r for r in self.requests.values() if r.state in _DRAFT_STATES
                       and (role is None or r.device.role == role)]
        if not pending:
            return ()
        with self.config.lock:
            revision = self.config.published_revision
            changed = {r.device.id: r.device for r in pending if r.device.revision != revision}
            if changed:
                doc = self.config.published_snapshot()
                for device in changed.values():
                    try:
                        self._current(device, doc)
                    except PermissionError:
                        pass
            with self.lock:
                self._prune()
                return tuple(r for r in pending if self.requests.get(r.id) is r and r.state in _DRAFT_STATES)

    def maintenance_drafts(self, role=None):
        # 调用方在最终停机检查时已封闭提交。所有秘书都能阻止重启，
        # 只有可领取的原页面可以看到自己的截止时间。维护接口不返回设备、标识或正文。
        pending = self._drafts()
        if not pending:
            return None
        deadline = min((r.expires_at for r in pending if self._visible_draft(r, role)), default=None)
        return dict(blocked=True, expiresAt=deadline) if deadline else dict(blocked=True)

    @staticmethod
    def _visible_draft(req, role):
        return req.device.role == role and (req.state == 'draft' or
            req.state in ('taken', 'transferring') and bool(req.holder) and req.holder == browser_tab.get())

    def _desktop_status(self, role, doc):
        who = profile(doc, role)
        enabled = doc['secretary']['enabled']
        choices = queries.choices(doc, role) if enabled else []
        with self.lock:
            devices = [d for d in self.devices.values() if d.role == role and d.ready]
        for device in devices:
            try:
                self._current(device, doc)
            except PermissionError:
                pass
        with self.lock:
            self._prune()
            drafts = [dict(id=r.id, text=r.text, deviceName=r.device.name, taken=r.state != 'draft',
                           expiresAt=r.expires_at)
                      for r in self.requests.values() if self._visible_draft(r, role)]
            pending, devices = [], []
            for d in self.devices.values():
                if d.role != role:
                    continue
                fields = dict(id=d.id, name=d.name, bridge=d.bridge)
                if d.ready:
                    devices.append(dict(**fields, queryId=d.grant['subscription']['id'] if d.grant else '',
                                        invalid=d.invalid, announce=d.announce, cloud=d.cloud))
                else:
                    pending.append(dict(**fields, code=d.code))
            return dict(roleId=role, roleName=who['name'], origin=self.origin, port=self.port,
                        active=bool(self.listener or self.bridge_listener),
                        asr=transcribe.handle({'action':'status'})['available'],
                        queryEnabled=enabled, queries=choices, targets=queries.targets(doc, role), devices=devices,
                        pending=pending, drafts=drafts, revision=doc['revision'])

    def desktop(self, role, data):
        from configuration import ConfigurationConflict
        action, ident = data.get('action'), data.get('id')
        if action == 'status':
            return self._desktop_status(role, self.config.published_snapshot())
        if action == 'maintenanceDrafts':
            return dict(phoneDraft=self.maintenance_drafts(role))
        with self.config.lock:
            doc = self.config.read()
            who = profile(doc, role)
            if action in ('addQuery', 'approve', 'invite', 'take') and who['paused']:
                raise ValueError('请先恢复这位秘书')
            if action in ('addQuery', 'approve') and (type(data.get('revision')) is not int
                                                    or doc['revision'] != data['revision']):
                raise ConfigurationConflict('分工或授权已变化，请重新核对')
            if action == 'addQuery':
                queries.add_query(self.config, doc, role, data)
                return dict(ok=True)
            if action == 'invite':
                return self._invite(role, data.get('origin'))
            if not isinstance(ident, str):
                raise ValueError('请选择设备或请求')
            draft_action = action in ('take', 'finishTake', 'ackTake', 'dismiss')
            if draft_action:
                self._drafts(role)
            with self.lock:
                self._prune()
                if action == 'cancel':
                    if role in self.invites and self.invites[role].id == ident:
                        del self.invites[role]
                    return dict(ok=True)
                if draft_action:
                    req = self.requests.get(ident)
                    if not req or not self._visible_draft(req, role):
                        raise ConfigurationConflict('草稿已撤回、已失效或由另一个页面领取')
                    if action == 'take':
                        tab = browser_tab.get()
                        if not tab:
                            raise DeviceError('请从原工作台页面领取草稿')
                        # 独占领取后仅原页面仍可核对同一份，响应丢失时刷新或重试也不丢失正文。
                        if req.state == 'draft':
                            req.holder, req.state = tab, 'taken'
                        return dict(id=ident, text=req.text, deviceName=req.device.name)
                    if action == 'finishTake':
                        if req.state == 'draft':
                            raise ConfigurationConflict('请先核对原草稿')
                        if data.get('awaitImport') is True:
                            # 与解除配对串行。先确认的这一次允许转入，回执中断仍限原页面核对。
                            # 旧版页面在转入之后才发 finishTake，沿用原有清理语义。
                            req.state = 'transferring'
                            return dict(ok=True, id=ident)
                    if action == 'ackTake' and req.state != 'transferring':
                        raise ConfigurationConflict('请先核对原草稿')
                    req.text, req.state, req.holder = '', 'closed', ''
                    return dict(ok=True)
                key = next((k for k, d in self.devices.items() if d.role == role and d.id == ident), None)
                if not key:
                    raise ConfigurationConflict('设备不可用或已撤销')
                if action == 'revoke':
                    del self.devices[key]
                    self._prune()
                    return dict(ok=True)
                d = self.devices[key]
                if action != 'approve' or d.ready or data.get('code') != d.code:
                    raise ConfigurationConflict('设备或配对码已变化，请在两端重新核对')
                qid, cloud, announce = data.get('queryId', ''), data.get('cloud', False), data.get('announce', False)
                if (not isinstance(qid, str) or type(cloud) is not bool or type(announce) is not bool
                        or (d.bridge and (qid or cloud or announce)) or (announce and not qid)
                        or (cloud and not transcribe.handle({'action':'status'})['available'])):
                    raise ValueError('该设备未获得所需语音能力')
                if qid and not doc['secretary']['enabled']:
                    raise ConfigurationConflict('请先在工作台启用秘书，再授权手机查询')
                grant = queries.bindings(doc, role).get(qid) if qid else None
                if qid and not grant:
                    raise ConfigurationConflict('请重新核对只读订阅和工具授权')
                d.ready, d.grant, d.cloud, d.announce = True, grant, cloud, announce
                d.revision = doc['revision']
                d.code, d.expires = '', time.monotonic()+12*3600
                return dict(ok=True)

    def _device(self, origin, token):
        with self.lock:
            self._prune()
            d = self.devices.get(_key(token))
            if not d or d.origin != origin:
                raise PermissionError
            return d

    def _current(self, d, doc):
        with self._verified(d, doc) as live:
            return profile(live, d.role)

    @contextmanager
    def _verified(self, d, doc=None):
        """先在锁外核对经过的配置版本，再用同一份有效授权完成最后一步。"""
        def allowed(snapshot):
            if profile(snapshot, d.role)['paused']:
                return False
            if not d.grant:
                return True
            return (snapshot['secretary']['enabled'] and
                    queries.bindings(snapshot, d.role).get(d.grant['subscription']['id']) == d.grant)

        for _ in range(3):
            if doc is None:
                doc = self.config.published_snapshot()
            with self.lock:
                previous, ready = d.revision, d.ready
                if d.invalid:
                    raise PermissionError
            # 两次请求之间即使停用后又恢复、改派后又改回，也不能沿用旧授权。
            valid = previous <= doc['revision'] and allowed(doc)
            if valid and previous and doc['revision'] > previous + 1:
                valid = (doc['revision'] - previous <= 64 and
                         all(allowed(self.config.journal.revision(n))
                             for n in range(previous+1, doc['revision'])))
            with self.config.lock, self.lock:
                self._prune()
                if d.invalid or not any(entry is d for entry in self.devices.values()):
                    raise PermissionError
                if self.config.published_revision != doc['revision'] or ready != d.ready:
                    doc = None
                    continue
                if not valid:
                    if d.ready:
                        d.invalid = True
                    raise PermissionError
                if d.ready:
                    d.revision = doc['revision']
                yield doc
                return
        raise DeviceError('配置正在变化，请稍后重新核对')

    def mobile(self, origin, token, data):
        if self.closed:
            raise PermissionError
        maintenance = self.maintenance
        if maintenance:
            maintenance.admit('/api/mobile', {}, maintenance.instance)
        try:
            return self._mobile(origin, token, data)
        finally:
            if maintenance:
                maintenance.leave()

    def _mobile(self, origin, token, data):
        action = data.get('action')
        if action == 'pair':
            return self._pair(origin, data, self.config.published_snapshot())
        d = self._device(origin, token)
        doc = self.config.published_snapshot()
        who = self._current(d, doc)
        if action == 'status':
            grant = d.grant
            q = (dict(name=grant['subscription'].get('name') or grant['subscription']['id'],
                      phrases=phrases(grant['source']['config'])) if grant else None)
            return dict(phase='ready' if d.ready else 'waiting', code=d.code, roleName=who['name'],
                        query=q, announce=d.announce,
                        cloud=d.cloud and transcribe.handle({'action':'status'})['available'])
        if not d.ready:
            raise PermissionError
        if action == 'transcribe':
            with self.lock:
                if not d.cloud or d.bridge or data.get('consent') is not True:
                    raise PermissionError
                if time.monotonic() - d.last_audio < 2:
                    raise DeviceError('上一段语音正在处理，请稍后再试')
                d.last_audio = time.monotonic()
            try:
                result = transcribe.handle(data)
            except ValueError as exc:
                raise DeviceError('本次转写未完成，可改为输入文字') from exc
            self._current(d, self.config.published_snapshot())
            return result
        if action == 'prepare':
            return self._prepare(d, doc, _text(data.get('text'), 800, True))
        if action not in ('confirm', 'receipt', 'withdraw', 'cue') or set(data) != {'action', 'requestId'}:
            raise DeviceError('此操作不适用于配对设备')
        ident = data.get('requestId')
        with self.lock:
            req = self.requests.get(ident) if isinstance(ident, str) else None
            if not req or req.device is not d:
                if action == 'receipt':
                    return dict(state='expired', label='无法核实原请求', hint='请在电脑上核对原结果。')
                raise DeviceError('找不到本设备的请求，请在电脑上核对')
            if action == 'withdraw':
                if req.state != 'draft':
                    raise DeviceError('这份草稿已被领取或处理，不能再撤回')
                req.state, req.text = 'closed', ''
                return dict(ok=True)
        if action == 'confirm':
            self._confirm(req)
        return self._receipt(req, action == 'cue')

    def _prepare(self, d, doc, text):
        label, ref = '只将草稿交给电脑核对', None
        if d.grant and text in phrases(d.grant['source']['config']):
            if not doc['secretary']['enabled']:
                raise DeviceError('秘书尚未启用，请在电脑上核对')
            ref = queries.latest(self.config, self.hub, d.role, d.grant)
            if not ref:
                raise DeviceError('尚无可核对的原事项，请先在电脑上确认订阅和进度')
            sub = d.grant['original']
            number = ' #' + ref['number'] if ref['number'] else ''
            label = f"只查进度 · {sub.get('name') or sub['id']}{number} · {ref['stamp']} · {ref['id'][:8]}"
        # 等原队列期间可能已经改派或停用。核对后再登记，并在同一授权下返回有限预览。
        with self._verified(d) as live:
            if live['revision'] != doc['revision']:
                raise DeviceError('分工或配置已变化，请重新核对')
            # 同一设备新核对的内容替代未确认版本，旧页面的确认不能生效。
            for old in self.requests.values():
                if old.device is d and old.state == 'pending':
                    old.state, old.text = 'expired', ''
            if sum(r.device is d and r.state in _DRAFT_STATES for r in self.requests.values()) >= 8:
                raise DeviceError('请在电脑上先处理已有草稿')
            if sum(r.device is d for r in self.requests.values()) >= 96:
                raise DeviceError('本设备请求过多，请稍后再试')
            req = Request(secrets.token_hex(16), d, doc['revision'], text, label, time.monotonic()+120, ref)
            self.requests[req.id] = req
            return dict(requestId=req.id, kind='query' if ref else 'draft', text=text, label=label,
                        roleName=profile(live, d.role)['name'], expiresIn=120)

    def _confirm(self, req):
        d = req.device
        with self.config.lock:
            doc = self.config.published_snapshot()
            self._current(d, doc)
            with self.lock:
                if self.requests.get(req.id) is not req:
                    raise DeviceError('请求已失效')
                if req.state != 'pending':
                    return
                if req.revision != doc['revision']:
                    req.state, req.text = 'expired', ''
                    raise DeviceError('分工或配置已变化，请重新核对')
                req.confirmed = time.monotonic()
                req.expires = min(req.confirmed + 1800, d.expires)
                if not req.reference:
                    # 单调时钟负责失效。两端只展示工作台给出的同一个绝对时间。
                    req.expires_at = int((time.time() + req.expires - req.confirmed) * 1000)
                    req.state = 'draft'
                    return
                if not d.grant or d.bridge or not doc['secretary']['enabled']:
                    raise PermissionError
                now = datetime.now(timezone.utc)
                event = make_event(d.grant['source'], REQUEST, req.id, now.isoformat(), now,
                                   dict(requestId=req.id, reference=req.reference['id']))
                req.event, req.text, req.state = event, '', 'submitting'
        journal = self.config.journal

        @contextmanager
        def snapshot():
            # 路由锁 → 配置锁 → 授权锁。收件事务完成后再等待秘书队列。
            with self.config.lock:
                live = self.config.published_snapshot()
                self._current(d, live)
                with self.lock:
                    if (live['revision'] != req.revision or self.requests.get(req.id) is not req
                            or getattr(journal, 'draining', False)):
                        raise DeviceError('工作台状态已变化，请重新核对')
                    matches = evaluate(live, vars(event))[1]
                    if matches != [d.grant['subscription']]:
                        raise DeviceError('没有命中唯一的已授权订阅')
                    req.target = self.hub.for_role(d.role).processor(live).target
                    yield live

        try:
            ids, state = journal.route(doc, event, self.hub.primary.enqueue, snapshot=snapshot())
            ok = (state == 'queued' and ids == [d.grant['subscription']['id']]
                  and journal.target_for(event.id) == req.target)
        except Exception:
            with self.lock:
                req.state = 'check'
            raise
        with self.lock:
            req.state = 'queued' if ok else 'check'

    def _active(self, role, event, target=None):
        """会话提交前和只读工具调用时重新核对，失去本机授权的旧请求不能重新执行。"""
        with self.lock:
            self._prune()
            req = self.requests.get(event['data']['requestId'])
            if (not req or req.device.role != role or req.state not in ('submitting', 'queued', 'check')
                    or not req.target or (target is not None and req.target != target)
                    or vars(req.event) != event):
                raise PermissionError('配对请求已失效，无法继续执行')
            return req

    def _routed(self, req, *, queued=False):
        """投递回执丢失或工作台按原事件恢复时，查原收件记录，不发第二个请求。"""
        if not req.target or not req.event or not req.device.grant:
            return False
        journal = self.config.journal
        with journal.db() as db:
            row = db.execute('SELECT state,revision,target,source,type FROM inbox WHERE id=?',
                             (req.event.id,)).fetchone()
        return bool(row and (row['state'] == 'queued' or not queued and row['state'] in ('pending','failed'))
                    and row['revision'] == req.revision and row['target'] == req.target
                    and row['type'] == REQUEST and row['source'] == req.event.sourceId
                    and journal.matched(req.event.id, role_id=req.device.role) == [req.device.grant['subscription']])

    def check_job(self, role, target, event):
        req = self._active(role, event, target)
        if not self._routed(req):
            raise PermissionError('本次收件记录与授权不符')
        with self._verified(req.device):
            self._active(role, event, target)

    def read_status(self, role, event, subscription):
        req = self._active(role, event)
        d = req.device
        self._current(d, self.config.published_snapshot())
        if d.grant['subscription']['id'] != subscription or not self._routed(req):
            raise PermissionError('原请求与本次授权不匹配')
        status = queries.progress(self.config, self.hub, role, req.reference)
        with self._verified(d):
            self._active(role, event)
            req.evidence = status
        return dict(status=status)

    def _receipt(self, req, cue):
        with self.lock:
            state, hint = req.state, ''
        if state in ('submitting', 'check') and not self._routed(req, queued=True):
            state = 'check'
        elif state in ('queued', 'submitting', 'check'):
            from sessions.roles import target_provider
            session = self.hub.for_role(req.device.role).session(target_provider(req.target))
            with session.db() as db:
                row = db.execute('SELECT status FROM jobs WHERE id=?', (req.event.id,)).fetchone()
            status = row['status'] if row else ''
            if status == 'completed' and req.evidence:
                state, hint = 'done', req.evidence
            else:
                state = {'running': 'running', 'pending': 'queued'}.get(status, 'check')
        with self._verified(req.device):
            if self.requests.get(req.id) is not req:
                raise PermissionError
            if not cue:
                if req.state in _DRAFT_STATES:
                    return dict(state='draft' if req.state == 'draft' else 'taken',
                                label=req.label, hint='', expiresAt=req.expires_at)
                return dict(state=state if req.reference else req.state, label=req.label, hint=hint)
            if state != 'done' or req.played or not req.device.announce:
                return dict(text='')
            from inbox.announcements import prompt
            req.played = True
            return dict(text=prompt('mobile'))
