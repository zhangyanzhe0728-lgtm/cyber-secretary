"""站内信的本机提醒。只传通用文案和本机链接，不读取标题、正文或附件。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
from .announcements import Announcements


UNAVAILABLE = '无法调用系统通知，站内信仍会保留。请检查本机通知设置。'
BLOCKED = 'Windows 已禁用通知，请检查「设置 → 系统 → 通知」中的总开关和赛博秘书权限。'


def show_windows(port, ident, heading):
    if ident and not re.fullmatch('[0-9a-f]{32}', ident):
        raise ValueError('信件 ID 无效')
    url = f'http://127.0.0.1:{int(port)}/#inbox' + ('/' + ident if ident else '')
    payload = dict(name='赛博秘书', heading=heading, tag=ident[:16] or 'test', url=url,
                   hint='点击查看这封站内信。' if ident else '系统通知已开启，点击打开站内信。')
    executable = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run([str(executable), '-NoLogo', '-NoProfile', '-NonInteractive',
                             '-File', str(Path(__file__).with_name('notify.ps1'))],
                            input=json.dumps(payload).encode('ascii'), capture_output=True,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=15)
    if result.returncode:
        return BLOCKED if result.returncode == 2 else UNAVAILABLE
    return ''


def show_macos(port, ident, heading):
    # 只把通用标题作为独立参数。脚本中不拼接信件标识、URL 或信件内容。
    script = 'on run argv\n display notification (item 1 of argv) with title "赛博秘书"\nend run'
    result = subprocess.run(['/usr/bin/osascript', '-e', script, heading], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15)
    return UNAVAILABLE if result.returncode else ''


def notification_sender(system):
    return {'win32': show_windows, 'darwin': show_macos}.get(system)


class DesktopNotifications:
    def __init__(self, box, port, sender=None):
        self.box, self.port, self.sender = box, port, sender or notification_sender(sys.platform)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='inbox-notify')
        self.lock = Lock()
        self.issue = ''
        with box.db() as db:
            row = db.execute("SELECT value FROM preferences WHERE name='desktop'").fetchone()
        self.enabled = row is not None and bool(row[0])
        self.announcements = Announcements(box)

    def settings(self, *, enabled=None):
        with self.lock:
            if enabled is not None:
                if not isinstance(enabled, bool):
                    raise ValueError('请指定通知开关')
                with self.box.db(True) as db:
                    db.execute("INSERT OR REPLACE INTO preferences VALUES ('desktop',?)", (enabled,))
                self.enabled, self.issue = enabled, ''
            return dict(available=self.sender is not None, enabled=self.enabled, issue=self.issue,
                        opensMessage=self.sender is show_windows)

    def enqueue(self, ident, updated):
        self.announcements.enqueue(ident, updated)
        if self.enabled:
            try:
                self.worker.submit(self._deliver, ident, updated)
            except RuntimeError:  # 服务正在关闭，信件已提交
                self.issue = UNAVAILABLE

    def _deliver(self, ident='', updated=None):
        try:
            heading = '站内信测试通知'
            if ident:
                with self.box.db() as db:
                    row = db.execute('SELECT kind,state FROM letters WHERE id=? AND updated=? AND unread=1',
                                     (ident, updated)).fetchone()
                if not row:  # 排队时已读或已有更新
                    return
                heading = '站内信有新待办' if row['kind'] == 'action' else '站内信有新消息'
                if row['state'] != 'pending':
                    heading = '站内信有新进展'
            if self.enabled:
                self.issue = self.sender(self.port, ident, heading) or ''
        except Exception:  # 系统提醒失败不影响来信和工具调用，也不回传系统异常内容
            self.issue = UNAVAILABLE
        return self.issue

    def test(self):
        if not self.enabled:
            raise ValueError('请先开启系统通知')
        issue = self._deliver()
        if issue:
            raise ValueError(issue)
        return self.settings()

    def close(self):
        self.announcements.close()
        self.worker.shutdown(wait=False, cancel_futures=True)
