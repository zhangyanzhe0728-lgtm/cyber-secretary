"""模型连接只用临时账本和替身凭据库，绝不接触本机账号。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sessions.agent_cli import ConnectionIssue
from sessions import model_store
from sessions.model_store import Endpoint, ModelStore, SystemVault, check_limit, check_secret


ENDPOINT = Endpoint('custom', 'https://model.example/v1', 'demo')


class StorageCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'models.sqlite3'
        self.secret = secrets.token_urlsafe(24)
        self.vault = Mock(spec=SystemVault)
        self.store = ModelStore(self.path, self.vault)
        clock = patch.object(ModelStore, 'today', return_value='2030-01-01')
        self.today = clock.start()
        self.addCleanup(clock.stop)

    def test_imported_credential_can_be_detached_and_replaced_without_modifying_original(self):
        vault = {}
        self.vault.write.side_effect = vault.__setitem__
        self.vault.read.side_effect = vault.__getitem__
        self.vault.forget.side_effect = vault.__delitem__
        key = self.store.save(ENDPOINT, self.secret, False, 100, 100)
        original = ENDPOINT.target(key)
        # 模拟 v0.13 结构，并保留一条绝不能由另一份工作台执行的清理请求。
        with self.store.db(write=True) as db:
            db.execute('ALTER TABLE profiles DROP COLUMN credential_id')
            db.execute('INSERT INTO retired VALUES (?)', (original,))

        def migrate(name):
            path = self.path.with_name(name)
            path.write_bytes(self.path.read_bytes())
            copy = ModelStore(path, self.vault)
            copy.inherit()
            self.assertTrue(copy.snapshot()[1][key]['inherited'])
            self.assertEqual(copy.read_key(ENDPOINT, key, 1), self.secret)
            return copy

        detached = migrate('detached.sqlite3')
        detached.unavailable(key, 1, forget=ENDPOINT)
        self.vault.forget.assert_not_called()
        imported = migrate('imported.sqlite3')
        new = secrets.token_urlsafe(24)
        imported.save(ENDPOINT, new, False, 100, 100, replace=key, version=1)
        self.vault.forget.assert_not_called()
        owner = ModelStore(self.path, self.vault)
        self.assertEqual(owner.read_key(ENDPOINT, key, 1), self.secret)
        self.assertEqual(owner.save(ENDPOINT, self.secret, False, 100, 100, replace=key, version=1), key)
        # 两边均为第二个版本，独立更新、重启、移除均不可影响对方。
        reopened = ModelStore(imported.path, self.vault)
        self.assertEqual(reopened.read_key(ENDPOINT, key, 2), new)
        self.assertNotIn('inherited', reopened.snapshot()[1][key])
        reopened.unavailable(key, 2, forget=ENDPOINT)
        self.assertEqual(owner.read_key(ENDPOINT, key, 2), self.secret)
        self.assertEqual(len(vault), 1)

    def test_presets_and_custom_address_validation(self):
        for base in ['http://127.0.0.1:8020/v1', 'http://[::1]:8020/v1', 'https://model.example:443']:
            self.assertEqual(Endpoint('custom', base, 'org/text:latest').base, base)
        for base in ['http://model.example', 'https://user@model.example', 'https://model.example/x?key=1',
                     'https://model.example/#frag', 'https://model.example:65536', 'https://model.example/../v1',
                     'https://model.example/v1/chat/completions', 'https://model.example/\n']:
            with self.subTest(base=base), self.assertRaises(ValueError):
                Endpoint('custom', base, 'demo')
        for args in [('deepseek', ENDPOINT.base, 'deepseek-flash'), ('deepseek', 'https://api.deepseek.com', 'demo'),
                     ('custom', ENDPOINT.base, 'demo\n'), ('other', ENDPOINT.base, 'demo')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                Endpoint(*args)
        for invalid in [True, '100', 2, 3.5, 10001]:
            with self.assertRaises(ValueError):
                check_limit(invalid)
        for invalid in [None, '', self.secret + '\r\n', self.secret + ' ', self.secret + '"',
                        self.secret + '\\', 'a' * 1025]:
            with self.assertRaises(ValueError) as caught:
                check_secret(invalid)
            self.assertNotIn(self.secret, str(caught.exception))

    def test_connection_identity_binds_vault_entry_to_endpoint_model_and_capability(self):
        self.assertEqual(self.store.profiles(), {})
        self.assertEqual(self.store.usage()['used'], 0)
        self.assertFalse(self.path.exists())
        key = self.store.save(ENDPOINT, self.secret, False, 100, 100)
        ref = ENDPOINT.target(key)
        self.vault.write.assert_called_once_with(ref, self.secret)
        self.assertNotEqual(ref, ENDPOINT.target('other'))
        self.assertEqual(ModelStore(self.path, self.vault).profiles(), {key: ENDPOINT})
        for endpoint in [Endpoint('custom', 'https://second.example', 'demo'),
                         Endpoint('custom', ENDPOINT.base, 'another')]:
            self.assertNotEqual(ref, endpoint.target(key))
            with self.assertRaises(ValueError):
                self.store.save(endpoint, self.secret, False, 100, 100, replace=key, version=1)
        with self.assertRaises(ValueError):
            self.store.save(ENDPOINT, self.secret, True, 100, 100, replace=key, version=1)
        self.vault.write.assert_called_once()
        self.assertNotIn(self.secret.encode(), self.path.read_bytes())

    def test_status_reads_the_credential_and_daily_usage_together(self):
        key = self.store.save(ENDPOINT, self.secret, False, 6, 100)
        self.store.reserve(key, 1)
        other = ModelStore(self.path, self.vault)

        def remove_while_reading_day():
            other.unavailable(key, 1, forget=ENDPOINT)
            return '2030-01-01'

        self.today.side_effect = remove_while_reading_day
        status = self.store.status(key)
        self.assertEqual(status, dict(day='2030-01-01', used=1, limit=6, ready=False, version=2))

    def test_secret_rotation_blocks_stale_calls_and_preserves_usage(self):
        key = self.store.save(ENDPOINT, self.secret, False, 6, 100)
        self.store.reserve(key, 1)
        replacement = secrets.token_urlsafe(24)
        self.assertEqual(self.store.save(ENDPOINT, replacement, False, 6, 6, replace=key, version=1), key)
        self.store.unavailable(key, 1)  # 旧请求迟到的鉴权失败不能禁用新密钥。
        self.assertTrue(self.store.status(key)['ready'])
        with self.assertRaises(ConnectionIssue) as caught:
            self.store.reserve(key, 1)
        self.assertEqual(caught.exception.phase, 'keyRequired')
        with self.assertRaises(ValueError):
            self.store.unavailable(key, 1, forget=ENDPOINT)
        self.vault.forget.assert_called_once_with(ENDPOINT.target(key))
        self.store.unavailable(key, 2, forget=ENDPOINT)
        self.vault.forget.assert_called_with(ENDPOINT.target(key, 2))
        self.assertFalse(self.store.status(key)['ready'])
        with self.assertRaises(ConnectionIssue):
            self.store.reserve(key, 3)
        self.assertEqual(self.store.usage()['used'], 1)
        self.assertNotIn(replacement.encode(), self.path.read_bytes())

    def test_unavailable_system_store_does_not_commit_new_connection_or_limit(self):
        self.store.reserve()
        self.vault.write.side_effect = ConnectionIssue('keyRequired')
        with self.assertRaises(ConnectionIssue):
            self.store.save(ENDPOINT, self.secret, True, 50, 100)
        self.assertEqual(self.store.usage(), dict(day='2030-01-01', used=1, limit=100))
        self.assertEqual(self.store.profiles(), {})
        self.assertNotIn(self.secret.encode(), self.path.read_bytes())

    def memory_credentials(self):
        values = {}
        self.vault.write.side_effect = values.__setitem__
        self.vault.read.side_effect = values.__getitem__
        self.vault.forget.side_effect = lambda target: values.pop(target, None)
        return values

    def test_failed_rotation_after_vault_write_preserves_the_previous_version(self):
        values = self.memory_credentials()
        key = self.store.save(ENDPOINT, self.secret, False, 10, 100)
        # 真实 SQLite 事务在写入新凭据之后、提交之前中断。
        with self.store.db(write=True) as db:
            db.execute('''CREATE TRIGGER fail_update BEFORE UPDATE OF cap ON limits
                          BEGIN SELECT RAISE(ABORT,'interrupted'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(ENDPOINT, secrets.token_urlsafe(24), False, 11, 10, replace=key, version=1)
        restored = ModelStore(self.path, self.vault)
        self.assertEqual(restored.read_key(ENDPOINT, key, 1), self.secret)
        self.assertEqual(restored.usage()['limit'], 10)
        self.assertEqual(values, {ENDPOINT.target(key): self.secret})
        with self.assertRaises(ConnectionIssue):
            restored.read_key(ENDPOINT, key, 2)

    def test_interrupted_cleanup_survives_restart_and_automatic_auth_failure(self):
        values = self.memory_credentials()
        key = self.store.save(ENDPOINT, self.secret, False, 10, 100)
        replacement = secrets.token_urlsafe(24)
        # 模拟新槽位提交后进程退出，尚未移除旧凭据。
        with patch.object(self.store, '_cleanup'):
            self.store.save(ENDPOINT, replacement, False, 10, 10, replace=key, version=1)
        self.assertEqual(len(values), 2)
        restored = ModelStore(self.path, self.vault)
        self.assertEqual(restored.read_key(ENDPOINT, key, 2), replacement)
        restored.unavailable(key, 2)
        with patch.object(self.vault, 'forget', side_effect=ConnectionIssue('keyRequired')):
            with self.assertRaisesRegex(ValueError, '已暂停'):
                restored.unavailable(key, 3, forget=ENDPOINT)
        self.assertFalse(restored.status(key)['ready'])
        with self.assertRaises(ConnectionIssue):
            restored.reserve(key, 4)
        self.assertEqual(len(values), 2)
        ModelStore(self.path, self.vault).unavailable(key, 4, forget=ENDPOINT)
        self.assertEqual(values, {})

    def test_interrupted_staging_never_replaces_the_live_slot(self):
        values = self.memory_credentials()
        key = self.store.save(ENDPOINT, self.secret, False, 10, 100)

        def interrupted(target, secret):
            values[target] = secret
            raise InterruptedError()

        with patch.object(self.vault, 'write', side_effect=interrupted), patch.object(self.store, '_cleanup'):
            with self.assertRaises(InterruptedError):
                self.store.save(ENDPOINT, secrets.token_urlsafe(24), False, 10, 10, replace=key, version=1)
        self.assertEqual(len(values), 2)
        restored = ModelStore(self.path, self.vault)
        self.assertEqual(restored.read_key(ENDPOINT, key, 1), self.secret)
        restored.unavailable(key, 1, forget=ENDPOINT)
        self.assertFalse(values)

    def test_existing_ledger_keeps_original_lookup_and_request_count(self):
        values = self.memory_credentials()
        key = 'api_' + secrets.token_hex(12)
        values[ENDPOINT.target(key)] = self.secret
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE profiles(id TEXT PRIMARY KEY, endpoint TEXT, ready INTEGER, version INTEGER)')
            db.execute('INSERT INTO profiles VALUES(?,?,1,4)', (key, json.dumps(asdict(ENDPOINT), sort_keys=True)))
            db.execute('CREATE TABLE usage(id INTEGER PRIMARY KEY, day TEXT, used INTEGER, cap INTEGER)')
            db.execute("INSERT INTO usage VALUES(1,'2030-01-01',7,10)")
        self.assertEqual(self.store.read_key(ENDPOINT, key, 4), self.secret)
        self.assertEqual(self.store.usage(), dict(day='2030-01-01', used=7, limit=10))
        self.store.reserve(key, 4)
        self.assertEqual(ModelStore(self.path, self.vault).usage()['used'], 8)

    def test_concurrent_reader_cannot_use_the_uncommitted_secret(self):
        self.memory_credentials()
        key = self.store.save(ENDPOINT, self.secret, False, 10, 100)
        replacement = secrets.token_urlsafe(24)
        other = ModelStore(self.path, self.vault)
        write = self.vault.write.side_effect

        def inspect_between_writes(target, secret):
            write(target, secret)
            self.assertEqual(other.read_key(ENDPOINT, key, 1), self.secret)
            other.reserve(key, 1)
        self.vault.write.side_effect = inspect_between_writes
        self.store.save(ENDPOINT, replacement, False, 10, 10, replace=key, version=1)
        self.assertEqual(other.read_key(ENDPOINT, key, 2), replacement)
        with self.assertRaises(ConnectionIssue):
            other.reserve(key, 1)

    def test_ready_capacity_allows_rotation_and_reuses_freed_slots(self):
        keys = [self.store.save(Endpoint('custom', ENDPOINT.base, f'model-{n}'), self.secret, False, 100, 100)
                for n in range(12)]
        first = self.store.profiles()[keys[0]]
        with self.assertRaisesRegex(ValueError, '移除闲置'):
            self.store.check_capacity()
        with self.assertRaises(ValueError):
            self.store.save(ENDPOINT, self.secret, True, 100, 100)
        self.assertEqual(self.vault.write.call_count, 12)
        self.store.check_capacity(keys[0])
        self.store.save(first, self.secret, False, 100, 100, replace=keys[0], version=1)
        self.store.unavailable(keys[0], 2, forget=first)
        self.store.check_capacity()
        self.store.save(ENDPOINT, self.secret, True, 100, 100)
        with self.assertRaises(ValueError):
            self.store.check_capacity(keys[0])
        self.store.unavailable(keys[1], 1)
        self.store.save(first, self.secret, False, 100, 100, replace=keys[0], version=3)
        self.assertEqual(len(self.store.profiles()), 13)
        with self.assertRaises(ValueError):
            self.store.check_capacity()

    def test_local_date_rollback_keeps_each_days_consumption(self):
        self.store.set_limit(10, 100)
        for _ in range(10):
            self.store.reserve()
        self.today.return_value = '2030-01-02'
        self.store.reserve()
        self.today.return_value = '2030-01-01'
        reopened = ModelStore(self.path, self.vault)
        self.assertEqual(reopened.usage()['used'], 10)
        with self.assertRaises(ConnectionIssue) as caught:
            reopened.reserve()
        self.assertEqual(caught.exception.phase, 'modelLimit')
        self.today.return_value = '2030-01-02'
        self.assertEqual(reopened.usage()['used'], 1)

    def test_slow_vault_does_not_lock_the_budget_or_other_queues(self):
        key = self.store.save(ENDPOINT, self.secret, False, 5, 100)
        blocked, unlock = threading.Event(), threading.Event()

        def wait_for_system(*_):
            blocked.set()
            unlock.wait(12)
        self.vault.write.side_effect = wait_for_system
        with ThreadPoolExecutor(max_workers=2) as pool:
            edit = pool.submit(self.store.save, ENDPOINT, self.secret, True, 5, 5)
            try:
                self.assertTrue(blocked.wait(5))
                self.assertTrue(self.store.status(key)['ready'])
                pool.submit(self.store.reserve, key, 1).result(timeout=3)
                self.assertEqual(self.store.usage()['used'], 1)
            finally:
                unlock.set()
            self.assertNotEqual(edit.result(), key)

    def test_competing_tasks_and_probes_consume_exactly_the_shared_daily_limit(self):
        key = self.store.save(ENDPOINT, self.secret, False, 5, 100)
        text = self.store.save(Endpoint('custom', ENDPOINT.base, 'text'), self.secret, True, 5, 5)

        def reserve(i):
            store = ModelStore(self.path, self.vault)
            try:
                store.reserve((key, text, None)[i % 3], 1, cap=100)
            except ConnectionIssue as exc:
                return exc.phase
            return 'sent'

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(reserve, range(18)))
        self.assertCountEqual(results, ['sent'] * 5 + ['modelLimit'] * 13)
        self.assertEqual(self.store.status(text)['used'], 5)
        with self.assertRaises(ValueError):
            self.store.set_limit(10, previous=100)
        self.store.set_limit(6, previous=5)
        with self.assertRaises(ConnectionIssue):
            self.store.reserve(cap=5)
        self.store.reserve()
        self.today.return_value = '2030-01-02'
        self.assertEqual(self.store.usage(), dict(day='2030-01-02', used=0, limit=6))
        self.store.reserve(key, 1)
        self.assertEqual(self.store.status(text)['used'], 1)


class VaultCase(unittest.TestCase):
    def test_windows_credential_lifecycle_and_missing_entry(self):
        target, secret = 'test', secrets.token_urlsafe(24)
        windows = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
        windows.CredRead.return_value = dict(CredentialBlob=secret.encode('utf-16-le'))
        modules = dict(win32cred=windows, pywintypes=SimpleNamespace(error=OSError))
        with patch.dict(sys.modules, modules), patch.object(model_store, 'sys', SimpleNamespace(platform='win32')):
            vault = SystemVault()
            vault.write(target, secret)
            windows.CredWrite.assert_called_once_with(dict(TargetName=target, Type=1, UserName='cyber-secretary',
                                                           CredentialBlob=secret, Persist=2))
            self.assertEqual(vault.read(target), secret)
            vault.forget(target)
            windows.CredDelete.assert_called_once_with(target, 1)
            missing = OSError()
            missing.winerror = 1168
            windows.CredDelete.side_effect = missing
            vault.forget(target)
            windows.CredWrite.side_effect = OSError(secret)
            with self.assertRaises(ConnectionIssue) as caught:
                vault.write(target, secret)
            self.assertNotIn(secret, str(caught.exception))

    def test_macos_keychain_and_declined_access(self):
        target, secret = 'test', secrets.token_urlsafe(24)
        mac = Mock()
        mac.Keyring.return_value.get_password.return_value = secret
        with patch.dict(sys.modules, {'keyring.backends.macOS': mac}), \
                patch.object(model_store, 'sys', SimpleNamespace(platform='darwin')):
            vault = SystemVault()
            vault.write(target, secret)
            mac.Keyring.return_value.set_password.assert_called_once_with(target, 'cyber-secretary', secret)
            self.assertEqual(vault.read(target), secret)
            vault.forget(target)
            mac.Keyring.return_value.delete_password.assert_called_once_with(target, 'cyber-secretary')
            mac.Keyring.side_effect = PermissionError(secret)
            with self.assertRaises(ConnectionIssue) as caught:
                vault.read(target)
            self.assertEqual(caught.exception.phase, 'keyRequired')
            self.assertNotIn(secret, str(caught.exception))
