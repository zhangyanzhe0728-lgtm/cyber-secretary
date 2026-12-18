"""首次接入隔离测试。合成发行包和原生协议，不读取真实账号，不访问外网。"""
from base64 import b64encode
from dataclasses import replace
import hashlib
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import sys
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

    def test_repair_preserves_incomplete_directory_until_ready(self):
        item = self.fixture(distribution.PACKAGES['win32','x64'])
        item.directory.mkdir(parents=True)
        (item.directory/'NOTICE').write_bytes(b'old')
        with patch.object(distribution,'current_package',return_value=item):
            with self.assertRaises(InterruptedError):
                distribution.install(self.cancel,lambda n:self.cancel.set())
            self.assertEqual((item.directory/'NOTICE').read_bytes(),b'old')
            self.cancel.clear()
            distribution.install(self.cancel,lambda n:None)
            self.assertEqual(Path(distribution.installed()).read_bytes(),b'demo')
            backup, = self.root.glob(item.directory.name+'-incomplete-*')
            self.assertEqual((backup/'NOTICE').read_bytes(),b'old')

    def test_unlaunchable_path_falls_back_to_local_copy(self):
        for broken in (OSError(), Mock()):
            native=codex.CodexConnection(Mock())
            native.read, native.send, native.rpc=Mock(), Mock(), Mock()
            if not isinstance(broken, OSError):
                broken.poll.return_value=127
                native.rpc.side_effect=[RuntimeError('exited'),{}]
            with patch.object(codex,'_codex_executable',return_value='broken'), \
                    patch.object(distribution,'installed',side_effect=['local',None]), \
                    patch('sessions.codex.subprocess.Popen',side_effect=[broken,Mock(),OSError()]) as start:
                native.connect()
                self.assertEqual([c.args[0][0] for c in start.call_args_list],['broken','local'])
                native.disconnect()
                with self.assertRaises(distribution.MissingCLI):
                    native.connect()

    def test_real_early_exit_uses_fallback_after_stdout_closes(self):
        # 真实子进程只处理初始化，不运行 Codex。Windows 的 stdout EOF 可能早于退出码。
        dead = "import os,time; os.close(1); time.sleep(0.12); os._exit(127)"
        ready = ("import sys,json; msg=json.loads(sys.stdin.readline()); "
                 "print(json.dumps({'id':msg['id'],'result':{}}),flush=True); sys.stdin.read()")
        launch=codex._launch
        commands=[]
        def child(command):
            commands.append(command[0])
            code = dead if command[0]=='broken' else ready
            return launch([sys.executable,'-B','-I','-S','-c',code])
        native=codex.CodexConnection(Mock())
        self.addCleanup(native.disconnect)
        with patch.object(codex,'_codex_executable',return_value='broken'), \
                patch.object(distribution,'installed',return_value='local'), patch.object(codex,'_launch',child):
            native.connect(timeout=5)
            self.assertEqual(commands,['broken','local'])
            self.assertIsNone(native.process.poll())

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
        if method=='account/rateLimits/read':
            return {}
        if method=='account/login/start':
            self.assertEqual(params,{'type':'chatgpt'})
            return {'type':'chatgpt','loginId':'first','authUrl':self.address}
        if method=='account/login/cancel':
            self.assertEqual(params,{'loginId':'first'})
            return {'status':'canceled'}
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
                         ['account/read','account/login/start','account/read','account/rateLimits/read'])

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

    def test_retry_after_updating_cli_uses_new_native_process(self):
        self.native.rpc.side_effect=[RuntimeError('old CLI'),{'account':{'type':'apiKey'}}]
        self.act('check')
        self.wait('checkFailed')
        self.native.disconnect.assert_called_once()
        self.act('check')
        self.wait('apiKey')
        self.assertEqual(self.native.connect.call_count,2)
        self.assertEqual(self.native.disconnect.call_count,2)
        with self.client.connection,self.assertRaises(ValueError):
            self.client.require_ready('apiKey')
        self.assertEqual(self.native.connect.call_count,2)

    def test_two_tabs_can_check_then_start_login_only_once(self):
        self.act('check')
        first=self.wait('login')['attempt']
        self.act('check')
        self.wait('login')
        self.act('login',first)
        self.wait('authorizing')
        self.act('login',first)
        self.browser.assert_called_once()
        self.act('cancel')
        self.wait('cancelled')

    def test_click_during_another_tabs_check_runs_once_if_still_applicable(self):
        for action, phase in [('install','missing'),('login','login')]:
            checking, release = threading.Event(), threading.Event()
            missing = action == 'install'
            def connect(timeout):
                if checking.is_set() and not release.is_set():
                    raise AssertionError('concurrent launch')
                if blocking:
                    checking.set()
                    release.wait(2)
                if missing and not self.install.called:
                    raise distribution.MissingCLI()
            self.native.connect.side_effect=connect
            self.browser.reset_mock()
            self.install.reset_mock()
            blocking=False
            self.act('check')
            attempt=self.wait(phase)['attempt']
            blocking=True
            self.act('check')
            self.assertTrue(checking.wait(2))
            reserved=self.act(action,attempt)
            self.assertTrue(reserved['started'])
            self.assertNotEqual(reserved['attempt'],attempt)
            self.assertNotIn('started',self.act(action,attempt))
            release.set()
            self.assertEqual(self.wait('authorizing')['attempt'],reserved['attempt'])
            self.browser.assert_called_once()
            self.assertEqual(self.install.call_count, int(missing))
            self.act('cancel')
            self.wait('cancelled')

    def test_deferred_setup_stops_if_withdrawn_or_already_connected(self):
        for action, phase in [('install','missing'),('login','login')]:
            for withdraw in (True,False):
                with self.subTest(action=action,withdraw=withdraw):
                    self.account = None
                    self.native.connect.side_effect = distribution.MissingCLI() if phase=='missing' else None
                    self.act('check')
                    previous = self.wait(phase)['attempt']
                    started, release = threading.Event(), threading.Event()
                    def wait_for_check(timeout):
                        started.set()
                        release.wait(2)
                        if withdraw and phase=='missing':
                            raise distribution.MissingCLI()
                    self.native.connect.side_effect = wait_for_check
                    self.act('check')
                    self.assertTrue(started.wait(2))
                    deferred = self.act(action, previous)
                    self.assertTrue(deferred['started'])
                    if withdraw:
                        self.act('cancel', deferred['attempt'])
                    else:
                        self.account={'type':'chatgpt'}
                    release.set()
                    self.wait('cancelled' if withdraw else 'chatgpt')
                    self.install.assert_not_called()
                    self.browser.assert_not_called()

    def test_login_completed_while_cancelling_keeps_verified_account(self):
        self.act('check')
        self.wait('login')
        self.act('login')
        self.wait('authorizing')
        def rpc(method,params,timeout):
            self.client.cancel.set()
            return self.rpc(method,params,timeout)
        self.native.rpc.side_effect=rpc
        self.account={'type':'chatgpt'}
        self.notify()
        self.wait('chatgpt')

    def test_cancel_without_native_receipt_is_not_reported_as_canceled(self):
        for failure in (TimeoutError(), {'status':'notFound'}):
            def rpc(method, params, timeout):
                if method!='account/login/cancel':
                    return self.rpc(method, params, timeout)
                if isinstance(failure,Exception):
                    raise failure
                return failure
            self.native.rpc.side_effect=rpc
            self.act('check')
            self.wait('login')
            self.act('login')
            self.wait('authorizing')
            self.act('cancel')
            self.wait('cancelUnknown')
        self.assertEqual(self.native.disconnect.call_count,4)


class FirstSend(WorkspaceCase):
    @patch('sessions.codex.codex_command')
    def test_every_owner_message_before_initial_turn_keeps_the_confirmed_mode(self, command):
        first=self.owner()
        for priority, key in [(False,'normal-02'),(True,'priority-03')]:
            self.owner(enable=False,revision=2,requestKey=key,priority=priority)
        restarted=codex.CodexSession(self.store,self.directory)
        with restarted.db() as db:
            next_job=codex.turn_control.next_job(db)
            jobs=db.execute('SELECT * FROM jobs').fetchall()
        self.assertTrue(json.loads(next_job['event'])['data']['priority'])
        self.assertEqual(len(jobs),3)
        self.assertEqual(first['id'],jobs[0]['id'])
        self.assertFalse(restarted.snapshot()['reviewConnection'])
        with patch.object(restarted,'prepare_thread'),patch.object(restarted,'rpc') as rpc:
            rpc.return_value={'account':{'type':'apiKey'}}
            for job in jobs:
                self.assertEqual(restarted.meta('connection:'+job['id']),'chatgpt')
                with self.assertRaisesRegex(ValueError,'连接方式已变化'):
                    restarted.process_job(job,restarted.settings())
            self.assertEqual([c.args[0] for c in rpc.call_args_list],['account/read']*3)
        self.assertTrue(restarted.snapshot()['reviewConnection'])

    @patch('sessions.codex.codex_command')
    def test_rejected_delivery_cannot_overwrite_a_prior_confirmation(self, command):
        with patch.object(self.session,'enqueue',side_effect=OSError('write failed')),self.assertRaises(OSError):
            self.owner(text='原文')
        self.account.return_value='apiKey'
        for text in ('另一段文字','原文'):
            with self.assertRaisesRegex(ValueError,'不能更换'):
                self.owner(text=text,revision=2,enable=False,connection='apiKey')
        self.store.journal.recover(self.session.enqueue)
        job,=self.session.history()['items']
        self.assertEqual(job['event']['data'],{'text':'原文'})
        self.assertEqual(self.session.meta('connection:'+job['id']),'chatgpt')

    @patch('sessions.codex.codex_command')
    def test_pending_confirmation_ends_only_on_native_turn_receipt(self, command):
        session=self.session
        session.thread_id='first-thread'
        self.owner(threadId=session.thread_id)
        with session.db() as db:
            job=codex.turn_control.next_job(db)
        def rpc(method,params,**kwargs):
            if method=='account/read':
                return {'account':{'type':'chatgpt'}}
            self.assertEqual(method,'turn/start')
            self.assertEqual(session.meta('pendingConnection'),'chatgpt')
            return {'turn':{'id':'receipt-1'}}
        with patch.object(session,'prepare_thread'),patch.object(session,'rpc',side_effect=rpc), \
                patch.object(session,'collect_turn'):
            session.process_job(job,session.settings())
        self.assertIsNone(session.meta('pendingConnection'))
        self.assertEqual(session.snapshot()['jobs'][0]['turn_id'],'receipt-1')
        sent=self.owner(threadId=session.thread_id,enable=False,revision=2,requestKey='ordinary-2')
        self.assertIsNone(session.meta('connection:'+sent['id']))

    @patch('sessions.codex.codex_command')
    def test_failed_or_skipped_first_job_without_thread_restores_prompt(self, command):
        self.owner()
        for thread in (None, 'identity-pending'):
            self.session.thread_id=thread
            for status in ('failed','skipped'):
                with self.session.db() as db:
                    db.execute('UPDATE jobs SET status=?',(status,))
                self.assertTrue(self.session.snapshot()['reviewConnection'])
                with self.assertRaisesRegex(ValueError,'确认 Codex'):
                    self.owner(enable=False,threadId=thread,revision=2,requestKey='another-tab')

    def test_existing_process_with_old_account_reloads_once_between_turns(self):
        self.session.thread_id='original'
        self.session.process=previous=Mock()
        settings=self.session.settings()
        with patch.object(self.session,'rpc',side_effect=[{'account':{'type':'chatgpt'}},
                         {'account':{'type':'apiKey'}}]),patch.object(self.session,'prepare_thread') as prepare:
            self.session._check_job_connection(settings,'apiKey',previous)
        previous.stdin.close.assert_called_once()
        prepare.assert_called_once_with(settings)
        self.assertEqual(self.session.thread_id,'original')

    def test_probe_and_working_session_do_not_share_native_state(self):
        controller=self.session.first_use
        self.assertIsNot(controller.client,self.session)
        self.session.notifications.put({'method':'turn/completed'})
        self.session.notifications.put({'method':'connection/closed'})
        with patch.object(controller.client,'disconnect') as close,patch.object(self.session,'disconnect') as working:
            controller.handle({'action':'check'})
            limit=time.monotonic()+3
            while controller.handle({'action':'status'})['phase']=='checking' and time.monotonic()<limit:
                time.sleep(.01)
            self.assertEqual(controller.handle({'action':'status'})['phase'],'chatgpt')
            controller.require_ready('chatgpt')
            self.assertEqual(close.call_count,2)
            working.assert_not_called()
        self.assertEqual(self.session.notifications.get_nowait()['method'],'turn/completed')
        self.assertEqual(self.session.notifications.get_nowait()['method'],'connection/closed')

    @patch('sessions.codex.codex_command')
    def test_new_activation_needs_explicit_connection_and_retry_is_read_only(self, command):
        from web.workspace import workspace
        receipt=dict(op='ownerReceipt',requestKey='chat-test-01')
        def lookup():
            return workspace(receipt,self.store,self.session,self.agents,None)
        self.assertEqual(lookup()['state'],'unknown')
        self.session.thread_id='previous'
        with self.assertRaisesRegex(ValueError,'确认 Codex'):
            workspace(dict(op='ownerMessage',threadId='previous',revision=1,text='draft',
                           enable=True,requestKey='chat-test-01'),self.store,self.session,self.agents,None)
        self.assertFalse(self.store.read()['secretary']['enabled'])
        sent=self.owner(threadId='previous')
        self.account.side_effect=RuntimeError('offline')
        self.assertEqual(lookup()['id'],sent['id'])
        self.assertEqual(lookup()['state'],'queued')
        self.assertEqual(lookup()['jobStatus'],'pending')
        self.assertEqual(self.account.call_count,1)
        self.assertEqual(self.session.snapshot()['counts'],{'pending':1})
        with self.session.db() as db:
            db.execute("UPDATE jobs SET status='failed'")
        self.assertEqual(lookup()['jobStatus'],'failed')
        self.assertEqual(self.account.call_count,1)

    @patch('sessions.codex.codex_command')
    def test_changed_account_during_first_queue_and_after_restart_is_blocked(self, command):
        first=self.owner()
        self.account.return_value='apiKey'
        with self.assertRaisesRegex(ValueError,'连接方式已变化'):
            self.owner(revision=2, enable=False, connection='chatgpt', requestKey='another-tab')
        restarted=codex.CodexSession(self.store,self.directory)
        with restarted.db() as db:
            job=codex.turn_control.next_job(db)
        self.assertEqual(job['id'],first['id'])
        self.assertEqual(restarted.meta('connection:'+job['id']),'chatgpt')
        with patch.object(restarted,'prepare_thread'), patch.object(restarted,'rpc') as rpc:
            rpc.return_value={'account':{'type':'apiKey'}}
            with self.assertRaisesRegex(ValueError,'连接方式已变化'):
                restarted.process_job(job,restarted.settings())
            rpc.assert_called_once_with('account/read',{'refreshToken':False},timeout=10)
        self.assertTrue(restarted.snapshot()['reviewConnection'])
        self.assertIsNone(restarted.snapshot()['jobs'][0]['turn_id'])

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
