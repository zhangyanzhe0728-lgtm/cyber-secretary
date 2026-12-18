"""用临时目录、合成的发行包和本机进程替身检查跨平台行为。"""
import hashlib
from io import BytesIO
from pathlib import Path
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from inbox.notifications import notification_sender, show_macos, show_windows, UNAVAILABLE
from sessions.codex import codex_command
from vendor.dingtalk.install import asset, install_archive, PACKAGES
from web.workspace import records


class PlatformTests(unittest.TestCase):
    def test_platform_selection(self):
        self.assertEqual(asset('win32', 'AMD64'), 'dws-windows-amd64.zip')
        self.assertEqual(asset('darwin', 'x86_64'), 'dws-darwin-amd64.tar.gz')
        for cpu in ('arm64', 'aarch64'):
            self.assertEqual(asset('darwin', cpu), 'dws-darwin-arm64.tar.gz')
        with self.assertRaises(RuntimeError):
            asset('unknown', 'arm64')
        self.assertIs(notification_sender('win32'), show_windows)
        self.assertIs(notification_sender('darwin'), show_macos)
        self.assertIsNone(notification_sender('unknown'))

    def test_mac_codex_uses_path_and_no_windows_overrides(self):
        with patch('sessions.codex.os.name', 'posix'), patch('sessions.codex.shutil.which',
                                                              return_value='/opt/homebrew/bin/codex') as which:
            self.assertEqual(codex_command(), ['/opt/homebrew/bin/codex', 'app-server', '--stdio'])
            which.assert_called_once_with('codex')

    @patch('inbox.notifications.subprocess.run')
    def test_macos_uses_fixed_script(self, run):
        run.return_value.returncode = 0
        self.assertEqual(show_macos(9876, 'message-id', '站内信有新消息'), '')
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ['/usr/bin/osascript', '-e'])
        self.assertNotIn('message-id', str(argv))
        self.assertNotIn('站内信有新消息', argv[2])
        self.assertEqual(argv[3:], ['站内信有新消息'])
        self.assertFalse(run.call_args.kwargs.get('shell'))
        run.return_value.returncode = 1
        self.assertEqual(show_macos(9876, '', '站内信测试通知'), UNAVAILABLE)

    @staticmethod
    def archive(system, symlink=False):
        buffer = BytesIO()
        if system == 'darwin':
            with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
                for key in ('./dws', './LICENSE', './NOTICE', '../outside', './README.md'):
                    info = tarfile.TarInfo(key)
                    if symlink and key == './dws':
                        info.type = tarfile.SYMTYPE
                        info.linkname = '../outside'
                        tar.addfile(info)
                    else:
                        info.size = 4
                        tar.addfile(info, BytesIO(b'test'))
        else:
            with ZipFile(buffer, 'w') as archive:
                for key in ('dws.exe', 'LICENSE', 'NOTICE', '../outside', 'README.md'):
                    archive.writestr(key, b'test')
        return buffer.getvalue()

    def test_binary_installation_and_hash_verification(self):
        for system in ('darwin', 'win32'):
            name = asset(system, 'x86_64')
            raw = self.archive(system)
            with TemporaryDirectory() as tmp, patch.dict(PACKAGES, {name: hashlib.sha256(raw).hexdigest()}):
                dest = Path(tmp) / 'vendor' / ('dws' if system == 'darwin' else 'dws.exe')
                dest.parent.mkdir()
                install_archive(raw, name, dest)
                self.assertEqual(dest.read_bytes(), b'test')
                self.assertEqual({p.name for p in dest.parent.iterdir()}, {dest.name,'NOTICE','LICENSE'})
                self.assertFalse((Path(tmp)/'outside').exists())
                with self.assertRaisesRegex(ValueError,'校验'):
                    install_archive(raw+b'x', name, dest)
                self.assertEqual(dest.read_bytes(), b'test')
                if system == 'darwin':
                    raw = self.archive(system, symlink=True)
                    PACKAGES[name] = hashlib.sha256(raw).hexdigest()
                    with self.assertRaisesRegex(ValueError, '无效文件'):
                        install_archive(raw, name, dest)

    def test_record_search_on_sqlite_without_trigram(self):
        class WithoutTrigram(sqlite3.Connection):
            def execute(self, statement, *args, **kwargs):
                if 'USING fts5' in statement:
                    raise sqlite3.OperationalError('no such tokenizer: trigram')
                return super().execute(statement, *args, **kwargs)
        connect = sqlite3.connect
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            root = directory/'records'
            root.mkdir()
            (root/'示例.md').write_text('一个搜索示例', encoding='utf-8')
            with patch('web.workspace.sqlite3.connect', lambda *a, **kw: connect(*a, factory=WithoutTrigram, **kw)):
                self.assertEqual(len(records(directory, dict(q='搜索示例'))), 1)
                self.assertEqual(records(directory, dict(q='另一个')), [])
                self.assertEqual(len(records(directory, dict(q='示例', rebuild=True))), 1)
