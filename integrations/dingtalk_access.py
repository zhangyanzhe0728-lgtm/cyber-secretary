"""本机显式授权的钉钉目录。只返回选择需要的字段，不传递 CLI 原文或登录链接。"""
from dataclasses import asdict
from hashlib import sha256
import json
import os
import subprocess
import threading
import time

from events.impl.dingtalk import DingTalkAccount, MESSAGE_RECEIVED
from vendor.dingtalk import EXECUTABLE, installed
from vendor.dingtalk.install import install
from .dingtalk import run_cli, conversation_directory, list_members
from . import dingtalk_selection


def _field(value):
    return value.strip() if isinstance(value, str) else ''


def _key(value):
    return sha256(value.encode()).hexdigest()[:24]


def _profiles():
    try:
        data = run_cli(['profile', 'list', '--format', 'json'])
        if data.get('success') is not True or not isinstance(data.get('profiles'), list):
            raise ValueError()
        result = {}
        for row in data['profiles']:
            corp, user = _field(row.get('corpId')), _field(row.get('userId'))
            profile = _field(row.get('profile'))
            # 组织别名、默认项和单独的组织 ID 都不能用于绑定一个人。
            if not corp or not user or profile != f'{corp}:{user}':
                continue
            name = (_field(row.get('userName')) or '钉钉用户') + ' · ' + (_field(row.get('corpName')) or '组织')
            ident = _key(profile)
            result[ident] = DingTalkAccount(ident, name, profile)
        if data['profiles'] and not result:
            raise ValueError()
        return result
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError('无法核对钉钉账号。请检查本机 CLI 和登录状态后重试。') from None


def _labels(items, *, always=False):
    """重复名称显示标识尾号，尾号相同时展示完整标识。"""
    from collections import Counter
    names = Counter(row['name'] for row in items)
    suffixes = Counter((row['name'],row['id'][-6:]) for row in items)
    for row in items:
        name, ident = row['name'], row['id']
        label = name
        if row.get('count'):
            label += f" · {row['count']} 人"
        if always or names[name] > 1:
            code = ident if suffixes[name, ident[-6:]]>1 else ident[-6:]
            label += ' · ' + code
        row['label'] = label
    return items


def _options(profiles):
    return _labels([dict(id=a.id, name=a.name) for a in profiles.values()])


def _identity(receipt):
    if not isinstance(receipt, dict) or receipt.get('success') is not True:
        return None
    corp, user = _field(receipt.get('corp_id')), _field(receipt.get('user_id'))
    if corp and user:
        return corp + ':' + user
    return None


def _account(key):
    profiles = _profiles()
    account = profiles.get(key)
    if not account:
        raise ValueError('所选账号已变化，请重新连接钉钉。')
    try:
        state = run_cli(['auth', 'status', '--format', 'json'], account)
        if _identity(state)==account.profile and state.get('authenticated') is True:
            label = next(choice['label'] for choice in _options(profiles) if choice['id']==key)
            return account, label
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    raise RuntimeError('无法确认所选组织和账号的登录状态。请重新授权后再试。')


def _directory(account):
    try:
        entries, complete = conversation_directory(account)
        items = [dict(id=c['id'], name=_field(c['name']) or c['id'], count=n)
                 for c,n in entries if c['type']=='group']
        return dict(items=_labels(items, always=True), complete=complete)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, OverflowError, subprocess.SubprocessError):
        raise RuntimeError('无法读取这个账号的群列表。请核对企业权限和网络后重试。') from None


def _members(account, group_id):
    groups = _directory(account)
    group = next((g for g in groups['items'] if g['id']==group_id), None)
    if not group:
        raise ValueError('当前账号下找不到所选群，请重新选择。')
    try:
        data = list_members(account, group_id)
        if not data['members']:
            raise ValueError()
        people = [dict(id=m['id'], name=_field(m['name']) or m['id']) for m in data['members']]
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError('无法核对群成员。请确认有读取该群成员的权限后重试。') from None
    return group, dict(items=_labels(people, always=not data['complete']), complete=data['complete'])


def resolve(selection):
    """试配和确认时重新核对指定身份。名称和 profile 不能由浏览器指定。"""
    account, label = _account(selection['accounts'])
    group, data = _members(account, selection['groups'])
    people = {m['id']: m for m in data['items']}
    ids = [] if selection['members']=='all' else selection['members']
    if not all(ident in people for ident in ids):
        raise ValueError('所选成员不在这个群的可见范围内，请重新选择。')
    def entity(item):
        return dict(id=item['id'], name=item['name'])
    return dict(account=asdict(account), group=entity(group), senders=[entity(people[i]) for i in ids],
                summary=[label, group['label'], '、'.join(people[i]['label'] for i in ids) or '全部成员'])


def _login(stop, active):
    """由 CLI 打开官方登录。仅读取本次认证的组织与人员，绝不退回默认组织。"""
    if stop.is_set() or not active():
        return None
    with subprocess.Popen([str(EXECUTABLE), 'auth', 'login', '--format', 'json'],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0) as proc:
        deadline = time.monotonic() + 180
        try:
            while not stop.is_set() and time.monotonic()<deadline and active():
                try:
                    output, _ = proc.communicate(timeout=.75)
                except subprocess.TimeoutExpired:
                    continue
                if proc.returncode == 0:
                    return _identity(json.loads(output))
                break
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return None


class DingTalkAccess:
    """只定义登录与目录能力。授权文本和访问约束不能由模板覆盖。"""
    event_type = MESSAGE_RECEIVED
    keyword_paths = ('data.content',)
    directories = {'accounts': dict(parents=[]),
                   'groups': dict(parents=['accounts']),
                   'members': dict(parents=['accounts','groups'], multiple=True)}
    presentation = dict(name='钉钉', title='连接钉钉账号',
        consent='我已获企业管理员授权，组织允许将匹配的消息交给当前模型处理。',
        scope='确认启用前只查询账号、群和成员，不监听消息。')
    validate_options = staticmethod(dingtalk_selection.validate_options)
    describe_source = staticmethod(dingtalk_selection.describe_source)
    bind = staticmethod(dingtalk_selection.bind)
    samples = staticmethod(dingtalk_selection.samples)

    @staticmethod
    def available():
        return installed()

    @staticmethod
    def resume_accounts(doc):
        """只检查在用的来源和交付目标，不读取聊天、成员或订阅内容。"""
        active = [s for s in doc['subscriptions'] if s['enabled']]
        sources = {s['match']['sourceId'] for s in active}
        required = {s['config']['accountId'] for s in doc['sources']
                    if s['kind'] == 'dingtalk' and s['id'] in sources}
        for subscription in active:
            for key in ('groupTarget', 'selfTarget'):
                if subscription.get(key):
                    required.add(subscription[key]['accountId'])
            required.update(grant['accountId'] for grant in subscription.get('grants', []))
        return [DingTalkAccount(**entry) for entry in doc['dingtalk']['accounts'] if entry['id'] in required]

    @staticmethod
    def verify_resume(accounts):
        if not installed():
            raise ValueError('需要先安装钉钉 CLI 并核对原账号。')
        for expected in accounts:
            try:
                account, _ = _account(_key(expected.profile))
                if account.profile != expected.profile:
                    raise ValueError()
            except (ValueError, RuntimeError):
                raise ValueError('未能核实原钉钉账号「' + expected.name + '」，请重新授权同一组织和账号。') from None

    @staticmethod
    def verify(directory):
        return resolve(directory)

    def check(self, owner, parents):
        state = self.status(owner)
        if state['stage']!='ready' or not any(a['id']==parents.get('accounts') for a in state['items']):
            raise PermissionError('请先确认企业授权并选择当前账号。')

    def lookup(self, owner, role, parents):
        self.check(owner, parents)
        account, _ = _account(parents['accounts'])
        if role=='groups':
            return _directory(account)
        if role=='members':
            return _members(account, parents['groups'])[1]
        raise ValueError('目录类型无效。')

    def query(self, owner, action, fields, *, active):
        if action=='status' and not fields:
            return self.status(owner)
        if action in ('authorize','login') and fields.keys()=={'consent'} and fields['consent'] is True:
            return self.start(owner, active, login=action=='login')
        if action=='stop' and not fields:
            self.cancel(owner)
            return self.status(owner)
        raise ValueError('请先确认企业授权，并按当前步骤选择账号和群。')

    def transfer(self, owner, new_owner):
        with self.lock:
            if self.owner == owner:
                self.owner = new_owner

    def __init__(self):
        self.lock = threading.Lock()
        self.owner = None
        self.worker = None
        self.stop = threading.Event()
        self.state = {}

    def status(self, owner):
        with self.lock:
            if self.owner == owner and not self.stop.is_set():
                return dict(self.state)
            return dict(stage='initial', installed=installed())

    def session(self, owner):
        with self.lock:
            if self.owner!=owner or self.stop.is_set():
                raise PermissionError('请先重新连接。')
            return self.stop

    def start(self, owner, active, *, login=False):
        with self.lock:
            if self.worker and self.worker.is_alive():
                if self.owner == owner and not self.stop.is_set():
                    return dict(self.state)
                self.stop.set()
                raise ValueError('上一轮授权还在结束，请稍后重试。')
            self.owner = owner
            self.stop = threading.Event()
            self.state = dict(stage='checking' if installed() else 'installing')
            self.worker = threading.Thread(target=self._run, args=(login,active), daemon=True)
            self.worker.start()
            return dict(self.state)

    def _show(self, stage, **fields):
        with self.lock:
            if self.stop.is_set():
                return False
            self.state = dict(stage=stage, **fields)
            return True

    def _run(self, login, active):
        problem = '安装未完成。请检查网络、系统架构和目录写入权限后重试。'
        try:
            if not installed():
                install()
            if not active() or not self._show('checking'):
                return
            problem = '未能核对钉钉账号。请重试，或使用官方授权重新登录。'
            profiles = {} if login else _profiles()
            if not profiles:
                if not active() or not self._show('authorizing'):
                    return
                problem = '授权未完成或已超时。请重试并在钉钉页面完成授权。'
                profile = _login(self.stop, active)
                if not profile or self.stop.is_set() or not active():
                    raise ValueError()
                problem = '未能核对本次授权的组织与人员。请重新登录，不会自动选择其他账号。'
                profiles = _profiles()
                selected = _key(profile)
                if selected not in profiles or profiles[selected].profile != profile:
                    raise ValueError()
            else:
                selected = ''
            if active():
                self._show('ready', items=_options(profiles), selected=selected, session=str(time.monotonic_ns()))
        except Exception:
            # 上游异常可能带有临时授权地址。只公开本阶段固定的可操作提示。
            self._show('error', message=problem, installed=installed())

    def cancel(self, owner):
        with self.lock:
            if self.owner == owner:
                self.stop.set()
                self.state = {}
                self.owner = None

    def close(self):
        with self.lock:
            self.stop.set()
            worker = self.worker
        if worker:
            worker.join(timeout=4)
