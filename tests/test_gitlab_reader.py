"""GitLab 只读查询。全部请求由本地合成响应接收，不使用账号或网络。"""
from contextlib import contextmanager
import json
import os
import unittest
from unittest.mock import patch

import httpx

from integrations import gitlab_reader as reader

_CLIENT = reader._client
_SHA = 'b' * 40
_TEST_VALUE = 'offline-fixture-only'
_SITE = 'https://gitlab.example.com'
_PROJECT = 'demo/team/app'
_LINK = _SITE + '/' + _PROJECT + '/-/merge_requests/42'


def source(feed='merge_requests'):
    return dict(id='git', kind='gitlab', name='示例项目', config=dict(
        url=_SITE, project=_PROJECT, feed=feed, tokenEnv='DEMO_GITLAB_READ_TOKEN'))


def chat(message):
    return dict(id='chat-event', sourceId='ding', type='dingtalk.message.received', data=dict(
        content=[dict(type='text', text=message)], raw={}, quote=dict(content='!77')))


def update(feed='pipelines', state='failed', **edits):
    data = dict(number='42', sha=_SHA, project=_PROJECT, state=state, title='main',
                url=_SITE+'/'+_PROJECT+'/-/'+feed+'/42')
    data.update(edits)
    return dict(id='project-event', sourceId='git',
                type='gitlab.pipeline' if feed=='pipelines' else 'gitlab.mr', data=data)


@contextmanager
def gitlab_stub(source, number='42', *, sha=_SHA, state=None, ref='main', diff=None, trace=None, hook=None):
    """测试替身只替换本模块的传输。hook(request, payload) 可改变上游结果。"""
    cfg = source['config']
    mr = cfg['feed'] == 'merge_requests'
    web = cfg['url'].rstrip('/')+'/'+cfg['project']+'/-/'+cfg['feed']+'/'+str(number)
    api = '/api/v4/projects/'+cfg['project']+'/'
    item = cfg['feed']+'/'+str(number)
    status = state or ('opened' if mr else 'failed')
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == 'GET' and request.headers['PRIVATE-TOKEN'] == _TEST_VALUE
        assert request.url.path.startswith(api)
        path = request.url.path[len(api):]
        if path == item:
            answer = dict(web_url=web, project_id=7, sha=sha)
            if mr:
                answer.update(iid=int(number), state=status, changes_count='1',
                              source_branch='topic', target_branch=ref,
                              diff_refs=dict(base_sha='a'*40, start_sha='c'*40, head_sha=sha))
            else:
                answer.update(id=int(number), status=status, ref=ref, tag=False, updated_at='2026-01-02T12:30:00Z')
        elif path == item+'/diffs' and mr:
            body = '@@ -1 +1 @@\n-before\n+after\n' if diff is None else diff
            answer = [dict(old_path='src/page.js',new_path='src/page.js',diff=body)]
        elif path == item+'/jobs' and not mr:
            answer = [dict(id=23, stage='test', name='checkout-test', status='failed', allow_failure=False,
                           web_url=web.rsplit('pipelines/', 1)[0]+'jobs/23', ref=ref,
                           pipeline=dict(id=int(number), sha=sha, project_id=7, ref=ref))]
        elif path in ('jobs/23/trace','jobs/24/trace') and not mr:
            answer = trace or 'AssertionError\nExpected: 90\nReceived: 100\n'
        else:
            raise AssertionError(path)
        if hook:
            override = hook(request, answer)
            if override is not None:
                return override
        if isinstance(answer, str):
            return httpx.Response(200, text=answer)
        return httpx.Response(200, json=answer)

    with patch.dict(os.environ, {cfg['tokenEnv']:_TEST_VALUE}), patch.object(
            reader, '_client', lambda token: _CLIENT(token, transport=httpx.MockTransport(respond))):
        yield calls


class GitLabReaderTests(unittest.TestCase):
    def test_explicit_refers_to_one_bound_resource(self):
        target = reader.resolve(source(), update('merge_requests','opened'))
        self.assertEqual(target['url'], _LINK)
        for msg in ('请复审 !42', '看一下'+_LINK+'。', _LINK+'/diffs#note_17', '看下 !42 和 !42',
                    '看下 '+_PROJECT+'!42', '> 老消息 !55\n复审 !42', '请审一下 !42，'+_LINK):
            with self.subTest(msg=msg):
                self.assertEqual(reader.resolve(source(), chat(msg)), target)
        self.assertNotEqual(reader.resolve(source('pipelines'), update())['key'], target['key'])

    def test_ambiguous_wrong_or_quoted_targets_rejected_before_read(self):
        with patch.object(reader,'_client') as client:
            for msg in ('原消息里那个', '> 复审 !42','!42 !37', '!04','!0','!42b','!!42',
                        'other/team!42', 'other/team !42', _LINK+'x', _LINK+'/../../77',
                        _LINK.replace('app','other'), _LINK.replace('https:','http:'),
                        _LINK.replace('.com/','.com.invalid/'), _LINK+' !43',
                        _LINK+' '+_LINK.replace('app','other'), '!42 https://invalid.example/a',
                        _LINK+'?redirect=https://invalid.example', '!42'+' '*16000):
                with self.subTest(msg=msg[:70]), self.assertRaises(ValueError):
                    reader.read(source(), chat(msg))
            for event in (dict(update(),sourceId='other'),update(number='wrong'),update(project='wrong'),
                          update(url=_LINK), update(sha='???'), update(state=''), update(number='042'), update(title=''),
                          dict(update(),type='manual.request'), chat('!42')):
                with self.subTest(event=event), self.assertRaises(ValueError):
                    reader.read(source('pipelines'), event)
            for url in ('http://gitlab.example.com', 'https://name@gitlab.example.com','https://bad.example:0',
                        'https://gitlab.example.com/a', 'https://gitlab.example.com\\@bad.example', _SITE+'?x=1'):
                git = source()
                git['config']['url'] = url
                with self.subTest(url=url), self.assertRaises(ValueError):
                    reader.read(git, chat('!42'))
            for logs in (True, 1, 'true'):
                with self.assertRaises(ValueError):
                    reader.read(source(),chat('!42'), logs=logs)
            with patch.dict(os.environ, {'DEMO_GITLAB_READ_TOKEN':''}), self.assertRaises(ValueError):
                reader.read(source(),chat('!42'))
            client.assert_not_called()

    def test_mr_from_chat_and_native_event_verify_same_version(self):
        git = source()
        with gitlab_stub(git) as calls:
            details = reader.read(git,chat('请评审 !42'))
            self.assertTrue(details['complete'])
            self.assertEqual(details['sha'],_SHA)
            self.assertEqual((details['sourceBranch'], details['targetBranch']), ('topic', 'main'))
            self.assertIn('+after',details['files'][0]['diff'])
            self.assertNotIn(_TEST_VALUE, str(details))
            self.assertIn(b'demo%2Fteam%2Fapp/merge_requests/42',calls[0].url.raw_path)
            self.assertEqual(len(calls),3)
            self.assertTrue(reader.verify(git, update('merge_requests','opened'), details['version']))
            self.assertEqual(len(calls),4)
        with gitlab_stub(git,sha='d'*40), self.assertRaisesRegex(ValueError,'版本'):
            reader.verify(git, chat('!42'), details['version'])
        with gitlab_stub(git,sha='d'*40), self.assertRaisesRegex(ValueError,'版本'):
            reader.read(git,update('merge_requests','opened'))
        with gitlab_stub(git), self.assertRaises(ValueError):
            reader.verify(git,chat('!42'),None)

    def test_mr_changed_while_fetching(self):
        def change(request, payload):
            if isinstance(payload,dict) and len(calls)>1:
                payload['diff_refs']['base_sha']='f'*40

        with gitlab_stub(source(), hook=change) as calls, self.assertRaisesRegex(ValueError,'版本'):
            reader.read(source(),chat('!42'))

    def test_wrong_metadata_never_reads_evidence(self):
        for changes in ({'iid':21},{'web_url':_LINK+'9'},{'target_project_id':44},
                        {'diff_refs':{'head_sha':'a'*40}}):
            def wrong(request, payload):
                payload.update(changes)
            with self.subTest(changes=changes),gitlab_stub(source(),hook=wrong) as calls:
                with self.assertRaises(ValueError):
                    reader.read(source(), chat('!42'))
                self.assertEqual(len(calls),1)

    def test_mr_evidence_gaps_prevent_complete_claims(self):
        for extra in ({'collapsed':True},{'too_large':True},{'old_path':'.env.local'},
                      {'diff':''},{'diff':'x '*20000},{'diff':'@@ -1 +1 @@\n-before\n+password=NEVER_SHARE'},
                      {'diff':_TEST_VALUE},{'diff':'Binary files a and b differ'}):
            def change(request, payload):
                if isinstance(payload,list):
                    payload[0].update(extra)

            with self.subTest(fields=list(extra)),gitlab_stub(source(), hook=change):
                evidence = reader.read(source(),chat('!42'))
                self.assertFalse(evidence['complete'])
                self.assertTrue(evidence['limitations'])
                self.assertNotIn('NEVER_SHARE',str(evidence))
                self.assertNotIn(_TEST_VALUE,str(evidence))
                self.assertLess(len(json.dumps(evidence, ensure_ascii=False).encode()),24576)
        for meta in ({'changes_count':'1000+'},{'changes_count':'2'},{'diff_refs':None}):
            def missing(request, payload):
                if isinstance(payload,dict):
                    payload.update(meta)
            with self.subTest(meta=meta),gitlab_stub(source(),hook=missing):
                self.assertFalse(reader.read(source(),chat('!42'))['complete'])

    def test_partial_hunk_never_counts_as_a_complete_diff(self):
        first = '@@ -1,0 +1,2 @@\n+added\n+another\n'
        second = '@@ -3,2 +5 @@ method\n-removed\n kept\n\\ No newline at end of file\n'
        with gitlab_stub(source(), diff=first+second):
            details = reader.read(source(), chat('!42'))
            self.assertTrue(details['complete'])
            with gitlab_stub(source(), ref='next'), self.assertRaisesRegex(ValueError, '版本'):
                reader.verify(source(), chat('!42'), details['version'])
        for diff in ('@@ -1 +1 @@\n-old\n', first+second.partition(' kept')[0], first+'...'):
            with self.subTest(diff=diff), gitlab_stub(source(), diff=diff):
                self.assertFalse(reader.read(source(), chat('!42'))['complete'])

    def test_single_page_at_exact_limit_counts_only_when_total_and_paging_agree(self):
        for more, total, complete in [('', '50', True), ('2', '50', False), ('', '51', False)]:
            def full(request, payload):
                if isinstance(payload, list):
                    items = [dict(payload[0], old_path=str(i), new_path=str(i)) for i in range(50)]
                    return httpx.Response(200, json=items, headers={'x-next-page':more})
                payload['changes_count'] = total
            with self.subTest(more=more,total=total),gitlab_stub(source(),hook=full):
                item = reader.read(source(), chat('!42'))
                self.assertEqual(len(item['files']),50)
                self.assertIs(item['complete'],complete)

    def test_extra_page_or_oversized_response_is_not_complete(self):
        for response in (httpx.Response(200,json=[],headers={'x-next-page':'2'}),
                         httpx.Response(200,content=b'x'*1048577),httpx.Response(403,text=_TEST_VALUE)):
            def truncated(request, answer):
                if isinstance(answer,list):
                    return response
            with gitlab_stub(source(),hook=truncated):
                item = reader.read(source(),chat('!42'))
                self.assertFalse(item['complete'])
                self.assertNotIn(_TEST_VALUE,str(item))

    def test_status_only_never_reads_trace_and_success_never_fetches_jobs(self):
        git = source('pipelines')
        with gitlab_stub(git) as calls:
            failed = reader.read(git, update())
            self.assertEqual(failed['jobs'], [dict(id=23, name='checkout-test', stage='test',
                                                   status='failed', allowFailure=False)])
            self.assertTrue(failed['complete'])
            self.assertFalse(any(str(r.url).endswith('/trace') for r in calls))
            self.assertEqual(calls[1].url.params['scope[]'], 'failed')
            self.assertEqual(calls[1].url.params['include_retried'],'false')
        with gitlab_stub(git,state='success') as calls:
            recovered = reader.read(git, update(state='success'), logs=True)
            self.assertEqual(recovered['state'],'success')
            self.assertTrue(recovered['complete'])
            self.assertEqual(failed['key'],recovered['key'])
            self.assertNotEqual(failed['version'],recovered['version'])
            self.assertEqual(len(calls),1)
            with self.assertRaises(ValueError):
                reader.verify(git, update(), failed['version'])
            with self.assertRaises(ValueError):
                reader.read(git, update(state='success',title='other'))

    def test_retry_with_same_sha_and_state_still_requires_new_validation(self):
        git = source('pipelines')
        event = update()
        with gitlab_stub(git):
            old = reader.read(git,event)

        def retry(request, payload):
            if isinstance(payload,dict):
                payload['updated_at']='2026-01-02T13:15:00.000Z'

        with gitlab_stub(git,hook=retry), self.assertRaisesRegex(ValueError,'版本'):
            reader.verify(git,event,old['version'])

    def test_log_opt_in_only_yields_diagnostics(self):
        git = source('pipelines')
        trace = ('AssertionError\nExpected: \x1b[32m90\x1b[39m\nReceived: 100\nAuthorization: Bearer NEVER_SHARE\n'
                 'export PASSWORD=secret\n'+_TEST_VALUE+' TimeoutError\n$ echo TypeError\nprivate statement')
        with gitlab_stub(git,trace=trace) as calls:
            result = reader.read(git,update(),logs=True)
            self.assertTrue(result['complete'])
            self.assertEqual(result['jobs'][0]['diagnostics'],['AssertionError','Expected: 90','Received: 100'])
            self.assertEqual(len([q for q in calls if q.url.path.endswith('/trace')]),1)
            self.assertNotIn('NEVER_SHARE',str(result))
            self.assertNotIn(_TEST_VALUE,str(result))
        with gitlab_stub(git,trace='*'*262145):
            result = reader.read(git,update(),logs=True)
            self.assertFalse(result['complete'])
            self.assertEqual(result['jobs'][0]['diagnostics'],[])

    def test_foreign_job_never_fetches_trace(self):
        git = source('pipelines')
        for edits in ({'project_id':8},{'sha':'f'*40},{'ref':'other'},{'id':43}):
            def substitute(request, answer):
                if isinstance(answer,list):
                    answer[0]['pipeline'].update(edits)

            with self.subTest(edits=edits), gitlab_stub(git, hook=substitute) as calls:
                with self.assertRaises(ValueError):
                    reader.read(git,update(),logs=True)
                self.assertFalse(any(q.url.path.endswith('/trace') for q in calls))

        def foreign(request, answer):
            if isinstance(answer,list):
                answer.append(dict(answer[0], id=24, web_url=_SITE+'/demo/other/-/jobs/24'))

        with gitlab_stub(git, hook=foreign) as calls, self.assertRaises(ValueError):
            reader.read(git,update(),logs=True)
        self.assertFalse(any(q.url.path.endswith('/trace') for q in calls))

    def test_log_count_and_job_details_are_bounded(self):
        git = source('pipelines')

        def many(request, answer):
            if isinstance(answer,list):
                for n in range(24,40):
                    answer.append(dict(answer[0], id=n, web_url=_SITE+'/'+_PROJECT+'/-/jobs/'+str(n)))
            if request.url.path.endswith('/trace'):
                return httpx.Response(200, text='assert 100 == 90\nnever include arbitrary text here')

        with gitlab_stub(git,hook=many) as calls:
            result = reader.read(git,update(),logs=True)
            self.assertEqual(len(result['jobs']),10)
            self.assertEqual(sum(q.url.path.endswith('/trace') for q in calls),2)
            self.assertEqual(result['jobs'][1]['diagnostics'],['assert 100 == 90'])
            self.assertFalse(result['complete'])

    def test_no_redirect_and_no_private_errors(self):
        git = source()
        for status in (301, 302, 403, 404, 429, 500):
            def redirect(request, answer):
                return httpx.Response(status,text=_TEST_VALUE,headers={'Location':'https://other.example/'+_TEST_VALUE})

            with self.subTest(status=status),gitlab_stub(git,hook=redirect) as calls:
                with self.assertRaisesRegex(ValueError,'HTTP '+str(status)) as exc:
                    reader.read(git, chat('!42'))
                self.assertNotIn(_TEST_VALUE,str(exc.exception))
                self.assertEqual(len(calls),1)

        def disconnected(request, answer):
            raise httpx.ReadTimeout(_TEST_VALUE)
        with gitlab_stub(git,hook=disconnected),self.assertRaises(ValueError) as exc:
            reader.read(git, chat('!42'))
        self.assertNotIn(_TEST_VALUE,str(exc.exception))
