"""首次接入隔离测试。合成发行包和原生协议，不读取真实账号，不访问外网。"""
from base64 import b64encode
from dataclasses import replace
import hashlib
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from sessions import codex
from sessions.first_use import FirstUse, account_mode
from vendor import codex as distribution

try:
    from .test_starter import WorkspaceCase
except ImportError:
    from test_starter import WorkspaceCase


class Packages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '临时 用户' / 'codex'
        self.enterContext(patch.object(distribution, 'ROOT', self.root))
        self.download = self.enterContext(patch.object(distribution, 'build_opener')).return_value.open
        self.cancel = threading.Event()

    def fixture(self, package, *, unsafe=None):
        out = BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as tar:
            for name in (package.executable.as_posix(), 'NOTICE', 'vendor/extra', unsafe):
                if not name:
                    continue
                item = tarfile.TarInfo('package/' + name)
                item.mode = 0o755 if name == package.executable.as_posix() else 0o644
                item.size = 4
                if name == 'link':
                    item.type, item.linkname, item.size = tarfile.SYMTYPE, 'NOTICE', 0
                tar.addfile(item, BytesIO(b'demo'))
        blob = out.getvalue()
        self.download.side_effect = lambda *a, **k: BytesIO(blob)
        return replace(package, size=len(blob), integrity=b64encode(hashlib.sha512(blob).digest()).decode())

    def test_real_platforms_and_pins(self):
        for system, cpu, suffix in [('win32','AMD64','win32-x64'), ('darwin','arm64','darwin-arm64'),
                                    ('darwin','x86_64','darwin-x64'), ('linux','amd64',None)]:
            with self.subTest(system=system,cpu=cpu), patch('sys.platform',system), patch('platform.machine',return_value=cpu):
                item = distribution.current_package()
                if not suffix:
                    self.assertIsNone(item)
                    with self.assertRaises(ValueError):
                        distribution.install(self.cancel, self.fail)
                    continue
                self.assertEqual(item.platform,suffix)
                self.assertEqual(item.url, f'https://registry.npmjs.org/@openai/codex/-/codex-{distribution.VERSION}-{suffix}.tgz')
                self.assertGreater(item.size, 1000000)
                self.assertEqual(len(distribution.b64decode(item.integrity, validate=True)),64)
        self.download.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_verified_install_is_atomic_local_and_reused(self):
        for package in distribution.PACKAGES.values():
            item = self.fixture(package)
            with self.subTest(item=item.platform), patch.object(distribution, 'current_package', return_value=item):
                self.assertIsNone(distribution.installed())
                progress = []
                self.download.reset_mock()
                distribution.install(self.cancel,progress.append)
                self.assertEqual(progress[-1],100)
                self.assertEqual(Path(distribution.installed()).read_bytes(),b'demo')
                self.assertTrue(os.access(distribution.installed(),os.X_OK))
                self.assertTrue((item.directory/'NOTICE').is_file())
                self.assertTrue((item.directory/'vendor/extra').is_file())
                distribution.install(self.cancel,self.fail)
                self.download.assert_called_once_with(item.url,timeout=30)
                with patch.object(codex,'_codex_executable',return_value=None):
                    self.assertEqual(codex.codex_command()[0],distribution.installed())
                with patch.object(codex,'_codex_executable',return_value='external'):
                    self.assertEqual(codex.codex_command()[0],'external')
        self.assertFalse(list(self.root.glob('install-*')))

    def test_rejects_corrupt_incomplete_unsafe_or_cancelled_install(self):
        package = distribution.PACKAGES['win32','x64']
        for error in ('checksum','too-short','too-long','cancel','../../outside','link','a\\b','C:/outside'):
            self.cancel.clear()
            item = self.fixture(package,unsafe=error if error not in ('checksum','too-short','too-long','cancel') else None)
            if error=='checksum':
                item = replace(item,integrity=package.integrity)
            if error in ('too-short','too-long'):
                item = replace(item,size=item.size+(1 if error=='too-short' else -1))
            with self.subTest(error=error), patch.object(distribution,'current_package',return_value=item):
                with self.assertRaises((ValueError,InterruptedError)):
                    distribution.install(self.cancel,lambda value:self.cancel.set() if error=='cancel' else None)
                self.assertIsNone(distribution.installed())
                self.assertFalse(list(self.root.iterdir()))

    def test_mac_homebrew_without_shell_path(self):
        with patch('sessions.codex.os.name','posix'), patch('sys.platform','darwin'), \
                patch('sessions.codex.shutil.which',return_value=None), \
                patch.object(codex,'Path',PurePosixPath), \
                patch.object(PurePosixPath,'home',return_value=PurePosixPath('/Users/demo'),create=True), \
                patch.object(PurePosixPath,'is_file',return_value=True,create=True), patch('os.access',return_value=True):
            self.assertEqual(codex.codex_command(),['/opt/homebrew/bin/codex','app-server','--stdio'])

    @unittest.skipUnless(os.name=='nt','Windows 文件布局')
    def test_windows_native_install_and_npm_shim(self):
        with patch('sessions.codex.shutil.which',return_value=None), \
                patch.dict(os.environ,{'LOCALAPPDATA':str(self.root),'APPDATA':str(self.root)}):
            standalone=self.root/'Programs/OpenAI/Codex/bin/codex.exe'
            standalone.parent.mkdir(parents=True)
            standalone.touch()
            self.assertEqual(codex.codex_command()[0],str(standalone))
            npm=self.root/'npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x/bin/codex.exe'
            npm.parent.mkdir(parents=True)
            npm.touch()
            self.assertEqual(codex.codex_command()[0],str(npm))


class Access(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.native.stopping = threading.Event()
        self.native.process.poll.return_value = None
        self.native.config.read.return_value = {'secretary':{'modelProvider':''}}
        self.client = FirstUse(self.native)
        self.browser = self.enterContext(patch('sessions.first_use.webbrowser.open',return_value=True))
        self.install = self.enterContext(patch.object(distribution,'install'))
        self.enterContext(patch.object(distribution,'current_package',return_value=distribution.PACKAGES['win32','x64']))
        self.addCleanup(self.client.close)
        self.account = None
        self.address = 'https://auth.openai.com/oauth/authorize?example=private'
        self.native.rpc.side_effect = self.rpc

    def rpc(self, method, params, timeout):
        if method=='account/read':
            self.assertEqual(params,{'refreshToken':False})
            return {'account': self.account, 'requiresOpenaiAuth': True}
        if method=='account/login/start':
            self.assertEqual(params,{'type':'chatgpt'})
            return {'type':'chatgpt','loginId':'first','authUrl':self.address}
        if method=='account/login/cancel':
            self.assertEqual(params,{'loginId':'first'})
            return {}
        raise AssertionError(method)

    def status(self):
        return self.client.handle({'action':'status'})

    def wait(self, phase):
        limit = time.monotonic()+4
        while time.monotonic()<limit:
            view = self.status()
            if view['phase']==phase:
                return view
            time.sleep(.01)
        self.fail(f'预期 {phase}，实际 {self.status()["phase"]}')

    def act(self, action, attempt=None):
        data = {'action':action}
        if action!='check':
            data['attempt'] = self.status()['attempt'] if attempt is None else attempt
        return self.client.handle(data)

    def notify(self, **changes):
        self.client.completed(self.native.process,{'loginId':'first','success':True,**changes})

    def test_identify_accounts_without_prompt_or_sensitive_fields(self):
        for mode in ('chatgpt','apiKey'):
            self.account={'type':mode,'email':'private@example.invalid','planType':'demo'}
            self.act('check')
            self.assertEqual(set(self.wait(mode)),{'phase','attempt'})
            self.assertIsNone(self.client.require_ready(mode))
            with self.assertRaises(ValueError):
                self.act('login')
        self.browser.assert_not_called()
        self.install.assert_not_called()
        self.assertEqual(account_mode({'account':None,'requiresOpenaiAuth':False},''),'provider')
        self.assertEqual(account_mode({'account':None,'requiresOpenaiAuth':True},'custom'),'provider')
        self.assertEqual(account_mode({'account':None,'requiresOpenaiAuth':True},''),'login')
        for result in ({},{'account':None},{'account':{'type':'other'},'requiresOpenaiAuth':True}):
            with self.assertRaises(ValueError):
                account_mode(result,'')

    def test_install_login_reopen_and_verify_result(self):
        self.native.connect.side_effect=[distribution.MissingCLI(),distribution.MissingCLI(),None,None]
        self.act('check')
        self.wait('missing')
        self.install.assert_not_called()
        self.act('install')
        view = self.wait('authorizing')
        self.assertEqual(set(view),{'phase','attempt','opened'})
        self.install.assert_called_once()
        self.browser.assert_called_once_with(self.address,new=2)
        self.act('reopen')
        until=time.monotonic()+2
        while self.browser.call_count<2 and time.monotonic()<until:
            time.sleep(.01)
        self.assertEqual(self.browser.call_count,2)
        self.notify(loginId='stale')
        self.client.completed(object(),{'loginId':'first','success':True})
        self.account={'type':'chatgpt'}
        self.notify()
        self.wait('chatgpt')
        self.assertEqual([call.args[0] for call in self.native.rpc.call_args_list],
                         ['account/read','account/login/start','account/read'])

    def test_install_reuses_existing_key_and_never_prompts(self):
        self.native.connect.side_effect=[distribution.MissingCLI(),distribution.MissingCLI(),None]
        self.account={'type':'apiKey'}
        self.act('check')
        self.wait('missing')
        self.act('install')
        self.wait('apiKey')
        self.browser.assert_not_called()

    def test_concurrent_install_cancel_and_retry(self):
        self.native.connect.side_effect=distribution.MissingCLI()
        entered=threading.Event()
        def installer(cancel,progress):
            progress(39)
            entered.set()
            cancel.wait(3)
            raise InterruptedError()
        self.install.side_effect=installer
        self.act('check')
        first=self.wait('missing')
        self.act('install')
        self.assertTrue(entered.wait(2))
        installing=self.act('check')
        self.assertEqual(installing['progress'],39)
        self.assertEqual(self.act('cancel',first['attempt']),installing)
        self.assertEqual(self.act('install'),installing)
        self.act('cancel')
        self.wait('cancelled')
        self.install.assert_called_once()
        self.install.side_effect=OSError('private error')
        self.act('check')
        self.wait('missing')
        self.act('install')
        self.assertNotIn('private',str(self.wait('installFailed')))
        self.browser.assert_not_called()

    def test_cancel_timeout_stale_and_failed_login(self):
        self.act('check')
        self.wait('login')
        self.act('login')
        old=self.wait('authorizing')
        with self.assertRaises(ValueError):
            self.client.require_ready(None)
        self.act('cancel')
        self.wait('cancelled')
        self.assertEqual(self.native.rpc.call_args.args[0],'account/login/cancel')
        self.act('check')
        self.wait('login')
        with patch('sessions.first_use.LOGIN_SECONDS',0):
            self.act('login')
            self.wait('timeout')
        self.assertEqual(self.native.rpc.call_args.args[0],'account/login/cancel')
        self.act('login')
        fresh=self.wait('authorizing')
        self.assertEqual(self.act('cancel',old['attempt']),fresh)
        self.notify(success=False,error='private')
        self.assertNotIn('private',str(self.wait('loginFailed')))
        self.act('login')
        self.wait('authorizing')
        self.notify()
        self.wait('loginFailed')  # 成功通知后重新读取仍然为空

    def test_unknown_account_or_non_official_address_does_not_open_browser(self):
        self.native.connect.side_effect=RuntimeError('private path')
        self.act('check')
        self.assertNotIn('private',str(self.wait('checkFailed')))
        self.native.connect.side_effect=None
        self.act('check')
        self.wait('login')
        for self.address in ('http://auth.openai.com/','https://chatgpt.com.example.invalid/','file:///local'):
            self.act('login')
            self.wait('loginFailed')
        self.browser.assert_not_called()

    def test_operation_validation(self):
        for data in ({},{'action':'status','extra':1},{'action':'install'},{'action':'install','attempt':''},
                     {'action':'login','attempt':'','url':'invalid'},{'action':'arbitrary'}):
            with self.assertRaises(ValueError):
                self.client.handle(data)
        self.native.connect.assert_not_called()


class FirstSend(WorkspaceCase):
    def test_local_page_only_and_sanitized_status(self):
        port=self.server.server_port
        headers={'Content-Type':'application/json','X-Event-Config':'1',
                 'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
        for delta in ({'Origin':''},{'Sec-Fetch-Site':'cross-site'},{'Authorization':'Bearer demo'},{}):
            client=HTTPConnection('127.0.0.1',port,timeout=3)
            try:
                client.request('POST','/api/secretary/first-use',json.dumps({'action':'check'}),headers|delta)
                response=client.getresponse()
                self.assertEqual(response.status,403 if delta else 200)
                if not delta:
                    self.assertEqual(set(json.loads(response.read())),{'phase','attempt'})
            finally:
                client.close()
        self.session.first_use.close()
        self.account.assert_called_once()
        self.assertFalse(self.store.read()['secretary']['enabled'])
        self.assertFalse(self.session.history()['items'])

    @patch('sessions.codex.codex_command')
    def test_no_enable_or_job_until_reconfirmed(self, command):
        for mode in ('login','apiKey',RuntimeError('private')):
            self.account.side_effect=[mode]
            with self.assertRaises(ValueError) as error:
                self.owner(connection='chatgpt')
            self.assertNotIn('private',str(error.exception))
            self.assertEqual(self.store.read()['revision'],1)
            self.assertFalse(self.session.history()['items'])
        self.account.side_effect=['apiKey']
        sent=self.owner(connection='apiKey')
        self.assertEqual(sent,self.owner(connection='apiKey'))
        self.assertEqual(self.session.snapshot()['counts'],{'pending':1})
        self.assertNotIn('connection',self.session.history()['items'][0]['event']['data'])

    @patch('sessions.codex.codex_command')
    def test_revision_is_rechecked_after_probe(self, command):
        def change_config():
            self.store.save(self.store.read())
            return 'chatgpt'
        self.account.side_effect=change_config
        with self.assertRaisesRegex(ValueError,'配置已更新'):
            self.owner(connection='chatgpt')
        self.assertFalse(self.store.read()['secretary']['enabled'])
        self.assertFalse(self.session.history()['items'])
