"""工作台本机的语音提示。只消费已提交的来信标识，不把信件内容交给语音程序。"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
import json
import os
from pathlib import Path
import re
from threading import Event, Lock
import time

from desktop.lease import plain
from sessions.roles import DEFAULT, profiles, target_role, valid_role
from . import ownership
from .listing import classify
from .speech import local_speaker
from .storage import digest, stamp, uid


UNAVAILABLE = '本机未能播放中文提示。请检查系统语音和输出设备，原信仍会保留。'
PLAYBACK_LIMIT = 8
OFF = dict(enabled=False, muted=False, roles=[DEFAULT], quiet=None, style='standard', pendingOnly=False)
TIME = re.compile('(?:[01][0-9]|2[0-3]):[0-5][0-9]')


@lru_cache(maxsize=1)
def _phrases():
    return json.loads(Path(__file__).with_name('announcements.json').read_text('utf-8'))


def prompt(kind, style='standard'):
    return _phrases()[style][kind]


def _binding(box):
    # 安装版更新会复制工作台。同一安装的版本共用授权，来源迁入或迁到别处则重新开启。
    root = box.path.parent
    managed = (root / '.managed').exists() and root.parent.name == 'workspaces'
    directory = root.parent if managed else root
    identity = plain(directory)
    return digest([os.path.normcase(str(directory.resolve())), identity.st_dev, identity.st_ino,
                   'installed' if managed else plain(box.path).st_ino])


def _validate(prefs):
    if (not isinstance(prefs, dict) or prefs.keys() != OFF.keys()
            or any(type(prefs[k]) is not bool for k in ('enabled', 'muted', 'pendingOnly'))
            or not isinstance(prefs['style'], str) or prefs['style'] not in _phrases()
            or not isinstance(prefs['roles'], list) or not all(map(valid_role, prefs['roles']))
            or len(set(prefs['roles'])) != len(prefs['roles'])
            or prefs['enabled'] and not prefs['roles']):
        raise ValueError('请核对播报设置，启用时至少选择一位秘书')
    quiet = prefs['quiet']
    if quiet is not None and (not isinstance(quiet, list) or len(quiet) != 2 or quiet[0] == quiet[1]
                              or not all(isinstance(t, str) and TIME.fullmatch(t) for t in quiet)):
        raise ValueError('请设置不同的勿扰开始和结束时间')


def _quiet(prefs):
    if not prefs['quiet']:
        return False
    start, end = prefs['quiet']
    now = datetime.now().strftime('%H:%M')
    return start <= now < end if start < end else now >= start or now < end


class Announcements:
    def __init__(self, box):
        self.box = box
        self.speaker = local_speaker()
        self.lock = Lock()
        self.screen = ThreadPoolExecutor(max_workers=1, thread_name_prefix='inbox-voice-check')
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='inbox-voice')
        self.generation = self.checking = 0
        self.waiting = deque()
        self.running = False
        self.recent = deque(maxlen=128)
        self.closed = False
        self.active = None
        self.recording = ''
        self.expires = 0
        self.version = uid()
        self.prefs = OFF.copy()
        self.issue = ''
        with box.db() as db:
            saved = db.execute("SELECT value FROM preferences WHERE name='voice'").fetchone()
        if saved:
            try:
                value = json.loads(saved[0])
                _validate(value['prefs'])
                if value.get('device') != _binding(box):
                    value['prefs']['enabled'] = False
                    self.issue = '工作台位置已变化，请重新确认播报范围。'
                self.prefs = value['prefs']
            except (KeyError, ValueError, TypeError, OSError):
                self.issue = '未能恢复播报设置，已关闭播报。'

    def _roles(self):
        return profiles(self.box.config.read()) if hasattr(self.box.config, 'read') else profiles({})

    def _save(self, prefs):
        with self.box.db(True) as db:
            value = json.dumps(dict(device=_binding(self.box), prefs=prefs))
            db.execute("INSERT OR REPLACE INTO preferences(name,value) VALUES ('voice',?)", (value,))
        self._stop()
        self.prefs = prefs
        self.issue = ''
        self.version = uid()

    def _stop(self):
        # 按暂停、录音或修改权限时，尚在排队的旧提示也必须失效。
        self.generation += 1
        self.waiting.clear()
        if self.active:
            cancel, finished = self.active
            cancel.set()
            return finished

    def _recording(self):
        return bool(self.recording and time.monotonic() < self.expires)

    def capture(self, args):
        """只在内存中登记一次口述，窗口意外关闭后自动过期。"""
        with self.lock:
            action = args.get('phase')
            if action == 'begin':
                if self.closed or self._recording():
                    raise ValueError('已有窗口正在口述，请先结束后再试')
                self.recording = token = uid()
                self.expires = time.monotonic() + 45
                finished = self._stop()
            elif action in ('renew', 'end') and self._recording() and self.recording == args.get('token'):
                self.expires = time.monotonic() + 45 if action == 'renew' else 0
                return {}
            else:
                raise ValueError('本次口述保护已结束，请重试')
        if finished and not finished.wait(timeout=3):
            with self.lock:
                if self.recording == token:
                    self.expires = 0
            raise ValueError('播放尚未停止，请稍后重试')
        return dict(token=token)

    def handle(self, args):
        roles = self._roles()
        names = {r['id']: r['name'] for r in roles}
        op = args.get('action')
        with self.lock:
            if self.closed:
                raise ValueError('工作台正在关闭')
            if not self.speaker:
                if op == 'announcements':
                    return dict(available=False, issue='当前系统不支持本机播报。')
                raise ValueError('当前系统不支持本机播报')
            if op == 'saveAnnouncements':
                if args.get('version') != self.version:
                    raise ValueError('播报设置已有变化，请重新打开核对')
                prefs = args.get('prefs')
                _validate(prefs)
                if not names.keys() >= set(prefs['roles']):
                    raise ValueError('秘书已变化，请重新核对播报范围')
                self._save(deepcopy(prefs))
            elif op == 'stopAnnouncements':
                self._stop()
            elif op == 'testAnnouncement':
                if self._blocked():
                    raise ValueError('当前正在口述、静音或处于勿扰时段，请稍后试听')
                if self.waiting or self.active:
                    raise ValueError('正在播放提示，请先停止或稍后试听')
                if (args.keys() - {'op', 'action', 'style', 'kind'}
                        or not isinstance(args.get('style'), str) or args['style'] not in _phrases()
                        or args.get('kind') not in ('pending', 'progress')):
                    raise ValueError('请核对试听类型')
                self._queue(None, None, prompt(args['kind'], args['style']), time.monotonic() + 30)
            elif op != 'announcements':
                raise ValueError('未知播报请求')
            return dict(available=True, version=self.version, issue=self.issue,
                        prefs=deepcopy(self.prefs), names=names, playing=bool(self.waiting or self.active),
                        quiet=_quiet(self.prefs),
                        recording=self._recording(),
                        styles={key: {k: p[k] for k in ('label', 'pending', 'progress')}
                                for key, p in _phrases().items()})

    def _blocked(self):
        return self.closed or not self.speaker or self.prefs['muted'] or _quiet(self.prefs) or self._recording()

    def enqueue(self, ident, updated):
        # 投递线程只登记有限个信件版本，核对归属和配置不占用播放线程或持有播报锁。
        with self.lock:
            if (not self.prefs['enabled'] or self._blocked() or self.checking >= self.recent.maxlen
                    or (ident, updated) in self.recent):
                return
            self.recent.append((ident, updated))
            self.checking += 1
            try:
                self.screen.submit(self._admit, self.generation, self.prefs, time.monotonic() + 30, ident, updated)
            except RuntimeError:
                self.checking -= 1
                self.issue = UNAVAILABLE

    def _allowed(self, generation, deadline):
        return self.generation == generation and not self._blocked() and time.monotonic() < deadline

    def _admit(self, generation, prefs, deadline, ident, updated):
        try:
            with self.lock:
                if not self._allowed(generation, deadline):
                    return
                batch = tuple(self.waiting) if len(self.waiting) >= PLAYBACK_LIMIT else ()
            if not self._eligible(prefs, ident, updated):
                return
            # 拥塞时才在锁外复查最多八项。复查期间播放线程仍会出队，不能按位置删除。
            stale = {id(item) for item in batch if self._stale(item)}
            with self.lock:
                if not self._allowed(generation, deadline):
                    return
                if stale:
                    self.waiting = deque(item for item in self.waiting if id(item) not in stale)
                # 仅符合播报范围的信件占用待播名额。期限仍从投递起算，合成和播放前继续复核。
                if len(self.waiting) < PLAYBACK_LIMIT:
                    self._queue(ident, updated, None, deadline)
        except Exception:
            with self.lock:
                if generation == self.generation:
                    self.issue = UNAVAILABLE
        finally:
            with self.lock:
                self.checking -= 1

    def _stale(self, item):
        _, prefs, deadline, ident, updated, preview = item
        return time.monotonic() >= deadline or (not preview and not self._eligible(prefs, ident, updated))

    def _queue(self, ident, updated, preview, deadline):
        self.waiting.append((self.generation, self.prefs, deadline, ident, updated, preview))
        self.issue = ''
        if self.running:
            return
        try:
            self.worker.submit(self._play)
            self.running = True
        except RuntimeError:
            self.waiting.clear()
            self.issue = UNAVAILABLE

    def _play(self):
        # 当前提示也占一个名额。更改授权可立即清空旧队列，不必等待正在停止的扬声器。
        while True:
            with self.lock:
                if not self.waiting:
                    self.running = False
                    return
                item = self.waiting[0]
            self._deliver(item)

    def _eligible(self, prefs, ident, updated):
        # 只读归属和状态。原路由与原信必须一致，不从后来改派的订阅或信件文字推断身份。
        with self.box.db() as db:
            db.execute('BEGIN')
            row = db.execute("""SELECT id,origin,kind,state,expires,
                             (SELECT label!='' FROM thread_versions WHERE letter=l.id AND l.kind='thread'
                              ORDER BY seq DESC LIMIT 1) AS asks
                             FROM letters l WHERE id=? AND updated=? AND unread=1""", (ident, updated)).fetchone()
            if not row or row['expires'] and row['expires'] <= stamp():
                return
            if row['kind'] == 'thread' and row['asks'] is None:
                return
            owner = ownership.original(self.box, db, row)
            if not owner or target_role(owner) not in prefs['roles']:
                return
        if not any(r['id'] == target_role(owner) and not r['paused'] for r in self._roles()):
            return
        # 与站内信「待我处理」共享判断。标签只取是否存在，不读取按钮文字。
        section, _ = classify(dict(kind=row['kind'], state=row['state'], expired=False,
                                   confirmLabel=bool(row['asks']), canConfirm=row['asks'] and row['state'] == 'attention'))
        if section == 'mine':
            return prompt('pending', prefs['style'])
        if not prefs['pendingOnly']:
            return prompt('progress', prefs['style'])

    def _deliver(self, item):
        generation, prefs, deadline, ident, updated, preview = item
        cancel, finished = Event(), Event()

        def at_head():
            return generation == self.generation and bool(self.waiting) and self.waiting[0] is item

        def current():
            if ident and self._eligible(prefs, ident, updated) != text:
                return False
            with self.lock:
                return at_head() and self._allowed(generation, deadline)

        try:
            with self.lock:
                if not at_head() or not self._allowed(generation, deadline):
                    return
            text = preview or self._eligible(prefs, ident, updated)
            with self.lock:
                if not text or not at_head() or not self._allowed(generation, deadline):
                    return
                self.active = cancel, finished
            self.speaker(text, cancel, current)
        except Exception:  # 播放失败不回传系统信息，也不重发信件。
            with self.lock:
                if generation == self.generation:
                    self.issue = UNAVAILABLE
        finally:
            with self.lock:
                # 播放期间旧版本可能已失效并让位给新版本，只能移除本次持有的那一项。
                if at_head():
                    self.waiting.popleft()
                self.active = None
                finished.set()

    def close(self):
        with self.lock:
            self.closed = True
            self._stop()
        self.screen.shutdown(wait=True, cancel_futures=True)
        self.worker.shutdown(wait=True, cancel_futures=True)
