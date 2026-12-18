"""只使用合成账号、安装包和 ACP 回执，检查多助手首次接入。"""
from dataclasses import replace
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from sessions.access import TextSetup
from sessions.agent_cli import ConnectionIssue
from sessions.codebuddy import CodeBuddy, Exchange, environment
from sessions.first_use import account_details
from vendor import codebuddy as distribution


class DisplayCase(unittest.TestCase):
    def test_codex_plan_and_limits_do_not_return_private_account_fields(self):
        account = dict(email='private', planType='plus', displayName='private')
        limits = dict(rateLimitsByLimitId={
            'codex': dict(primary=dict(usedPercent=74), secondary=dict(usedPercent=33)),
            'other': dict(primary=dict(usedPercent=100))})
        self.assertEqual(account_details(account, limits), dict(plan='Plus', quota='available'))
        limits['rateLimitsByLimitId']['codex']['secondary']['usedPercent'] = 100
        self.assertEqual(account_details(account, limits), dict(plan='Plus', quota='limited'))
        self.assertEqual(account_details({'planType':'free'}, {}), {'plan':'Free'})
        self.assertEqual(account_details({'planType':'unknown-secret'}, {}), {})

    def test_unknown_or_old_quota_is_not_a_promise(self):
        for data in [None, {}, dict(limitId='other', primary={'usedPercent':100}),
                     dict(primary=dict(usedPercent=True)), dict(primary=dict(usedPercent=-1)),
                     dict(primary=dict(usedPercent=100, resetsAt=time.time()-1)),
                     dict(primary=dict(usedPercent=100), credits=dict(hasCredits=True))]:
            with self.subTest(data=data):
                self.assertEqual(account_details({}, dict(rateLimits=data)), {})
        limits = dict(rateLimits=dict(planType='enterprise_usage_based',
                                      rateLimitReachedType='workspace', primary=dict(usedPercent=5)))
        self.assertEqual(account_details({}, limits), dict(plan='Enterprise', quota='limited'))


class PackageCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        root = patch.object(distribution, 'ROOT', self.root)
        root.start()
        self.addCleanup(root.stop)

    def artifact(self, name='codebuddy.exe', mode=0o100755):
        raw = BytesIO()
        with ZipFile(raw, 'w') as archive:
            item = ZipInfo(name)
            item.external_attr = mode << 16
            archive.writestr(item, b'fixture')
            archive.writestr('LICENSE.txt', b'notice')
        content = raw.getvalue()
        package = replace(distribution.PACKAGES['win32','x64'], size=len(content),
                          integrity=hashlib.sha256(content).hexdigest())
        return package, content

    def install(self, package, content):
        reader = Mock()
        reader.return_value.open.return_value = BytesIO(content)
        steps = []
        with patch.object(distribution,'current_package',return_value=package), \
                patch.object(distribution,'build_opener',reader):
            distribution.install(threading.Event(), steps.append)
            return steps

    def test_windows_checksum_notice_and_reuse(self):
        package, content = self.artifact()
        self.assertEqual(self.install(package, content)[-1], 100)
        self.assertEqual((package.directory/package.executable).read_bytes(), b'fixture')
        self.assertTrue((package.directory/'LICENSE.txt').is_file())
        self.assertFalse(self.install(package, b''))
        self.assertEqual(list(self.root.iterdir()), [package.directory])

    def test_rejects_mismatches_links_and_unexpected_paths_before_publication(self):
        package, content = self.artifact()
        for entry in [(package, content[:-1]), (package, b'0'+content[1:]),
                      self.artifact('other.exe'), self.artifact('../codebuddy.exe'),
                      self.artifact(mode=0o120755)]:
            with self.assertRaises(ValueError):
                self.install(*entry)
            self.assertFalse(list(self.root.iterdir()))

    def test_three_pinned_packages_no_architecture_guessing(self):
        for (platform, arch), item in distribution.PACKAGES.items():
            with patch('sys.platform',platform), patch('platform.machine',return_value=arch):
                self.assertEqual(distribution.current_package(),item)
                self.assertIn('/'+distribution.VERSION+'/',item.url)
                self.assertEqual(len(item.digest),32)
        with patch('sys.platform','win32'), patch('platform.machine',return_value='arm64'):
            self.assertIsNone(distribution.current_package())


class LoginCase(unittest.TestCase):
    def setUp(self):
        self.engine = CodeBuddy()
        self.setup = TextSetup(self.engine, threading.Event())
        self.addCleanup(self.setup.close)

    def wait(self, phase):
        deadline = time.monotonic()+4
        while time.monotonic()<deadline:
            result = self.setup.handle(dict(action='status'))
            if result['phase']==phase:
                self.assertEqual(set(result), {'phase','attempt'})
                return result['attempt']
            time.sleep(.015)
        self.fail(str(result))

    def test_one_click_install_authenticate_then_separate_check(self):
        with patch.object(self.engine,'installed',side_effect=[False,False,True,True]), \
                patch.object(distribution,'install') as install, \
                patch.object(self.engine,'check_access',side_effect=[ConnectionIssue('login'),None]) as check, \
                patch.object(self.engine,'authorize') as authorize:
            self.setup.handle(dict(action='check'))
            token = self.wait('missing')
            self.setup.handle(dict(action='install',attempt='old'))
            install.assert_not_called()
            authorize.assert_not_called()
            self.setup.handle(dict(action='install',attempt=token))
            self.assertNotEqual(self.wait('ready'),token)
            self.setup.handle(dict(action='install',attempt=token))
            install.assert_called_once()
            authorize.assert_called_once()
            self.assertEqual(check.call_count,2)

    def test_login_needs_new_handshake_and_does_not_leak_errors(self):
        with patch.object(self.engine,'installed',return_value=True), \
                patch.object(self.engine,'check_access',side_effect=ConnectionIssue('login')), \
                patch.object(self.engine,'authorize',side_effect=[None,RuntimeError('private-url')]) as login:
            self.setup.handle(dict(action='check'))
            token = self.wait('login')
            login.assert_not_called()
            self.setup.handle(dict(action='login',attempt=token))
            retry = self.wait('loginFailed')
            self.setup.handle(dict(action='login',attempt=retry))
            self.wait('loginFailed')
            self.assertEqual(login.call_count,2)

    def test_cancel_authorization_without_receipt_never_implies_logged_in(self):
        def wait_cancel(cancel):
            cancel.wait(4)
            raise ConnectionIssue('protocol')
        with patch.object(self.engine,'installed',return_value=True), \
                patch.object(self.engine,'check_access',side_effect=ConnectionIssue('login')), \
                patch.object(self.engine,'authorize',side_effect=wait_cancel):
            self.setup.handle(dict(action='check'))
            self.setup.handle(dict(action='login',attempt=self.wait('login')))
            self.setup.handle(dict(action='cancel',attempt=self.wait('authorizing')))
            self.wait('cancelUnknown')

    def exchange(self, methods, result):
        replies = [dict(protocolVersion=1,authMethods=methods),result]
        proc = Mock(stdin=BytesIO(), stdout=BytesIO(b''.join(
            (json.dumps(dict(jsonrpc='2.0',id=i,result=r))+'\n').encode()
            for i,r in enumerate(replies,1))))
        return Exchange(proc,threading.Event())

    def test_only_same_provider_authentication_settings_are_preserved(self):
        for values in [dict(CODEBUDDY_AUTH_TOKEN='example'),
                       dict(CODEBUDDY_AUTH_TOKEN='example', CODEBUDDY_API_KEY='other-example')]:
            with patch.dict(os.environ, dict(values, OPENAI_API_KEY='not-for-this-cli'), clear=True):
                actual = environment()
                self.assertTrue(values.items() <= actual.items())
                self.assertNotIn('OPENAI_API_KEY',actual)

    def test_cancel_during_authorization_receipt_or_recheck_is_not_logout(self):
        for moment in ('authorized','checking'):
            controller = TextSetup(self.engine, threading.Event())
            self.addCleanup(controller.close)
            def authorized(cancel):
                if moment == 'authorized':
                    cancel.set()

            def checking(cancel):
                cancel.set()
                raise ConnectionIssue('protocol')

            controller.state = dict(phase='login',attempt='test')
            with patch.object(self.engine,'installed',return_value=True), \
                    patch.object(self.engine,'authorize',side_effect=authorized), \
                    patch.object(self.engine,'check_access') as check:
                def probe(cancel):
                    if check.call_count==1:
                        raise ConnectionIssue('login')
                    checking(cancel)
                check.side_effect = probe
                controller.handle(dict(action='login',attempt='test'))
                thread=controller.worker
                if thread:
                    thread.join(timeout=3)
                self.assertEqual(controller.handle(dict(action='status'))['phase'],'cancelUnknown')

    def test_split_surrogates_and_invalid_text_do_not_break_storage(self):
        for chunks in [('\ud83d','\ude0a'),('\ud83d',)]:
            wire = self.exchange([], {'sessionId':'demo'})
            messages = [dict(jsonrpc='2.0', method='session/update',
                             params=dict(sessionId='demo',update=dict(sessionUpdate='agent_message_chunk',
                                         content=dict(type='text', text=text)))) for text in chunks]
            messages.append(dict(jsonrpc='2.0',id=3,result=dict(stopReason='end_turn')))
            wire.process.stdout = BytesIO(wire.process.stdout.getvalue()+b''.join(
                (json.dumps(msg)+'\n').encode() for msg in messages))
            if len(chunks)==2:
                self.assertEqual(wire.exchange('empty','question',lambda:None),'😊')
            else:
                with self.assertRaises(ConnectionIssue):
                    wire.exchange('empty','question',lambda:None)

    def test_only_explicit_authorization_can_ask_for_supported_login(self):
        for authorize in [True,False]:
            wire = self.exchange([{'id':'internal'}],{'sessionId':'demo'})
            wire.exchange('empty',None,self.fail,authorize=authorize)
            init,op = map(json.loads,wire.process.stdin.getvalue().splitlines())
            self.assertEqual(init['params']['clientCapabilities'],{})
            self.assertEqual(op['method'],'authenticate' if authorize else 'session/new')
            self.assertEqual(op['params'],{'methodId':'internal'} if authorize else {'cwd':'empty','mcpServers':[]})
        wire = self.exchange([{'id':'other'}],{})
        with self.assertRaises(ConnectionIssue):
            wire.exchange('empty',None,self.fail,authorize=True)
        self.assertEqual(len(wire.process.stdin.getvalue().splitlines()),1)
