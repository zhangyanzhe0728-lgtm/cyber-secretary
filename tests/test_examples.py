"""免登录示例只读取随包的公开配置。用隔离库和真实本机 HTTP 处理器检查边界。"""
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrations import workflows

if __package__:
    from .test_starter import WorkspaceCase
else:
    from test_starter import WorkspaceCase


def writing():
    return json.loads((workflows.LIBRARY / 'writing.json').read_text('utf-8'))


def publish(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')


class ExampleTests(unittest.TestCase):
    def test_every_path_is_configured_and_finishes_with_the_right_result(self):
        examples = workflows.examples()
        self.assertEqual([d['id'] for d in examples], ['writing', 'review', 'pipeline', 'minutes'])
        self.assertEqual(sum(len(d['demo']) for d in examples), 25)
        totals, results = [], []
        for item in examples:
            steps = {s['id']: s for s in item['demo']}
            seen, ends = set(), []

            def walk(s, saved=None, visited=()):
                self.assertNotIn(s['id'], visited)
                seen.add(s['id'])
                if s['showLast']:
                    self.assertFalse(s['keep'])
                    self.assertIsNotNone(saved)
                    results.append(saved['id'])
                if s['keep']:
                    saved = s
                if not s['actions']:
                    ends.append(s['status'])
                for a in s['actions']:
                    walk(steps[a['to']], saved, (*visited, s['id']))

            walk(item['demo'][0])
            self.assertEqual(seen, steps.keys())
            totals.append(len(ends))
            self.assertNotIn(item['intent'], json.dumps(item['demo'], ensure_ascii=False))
        self.assertEqual(totals, [5, 4, 4, 4])
        self.assertCountEqual(results, ['place'] * 3 + ['short'] * 3 + ['draft','fixed-group','fixed-dates'])

    def test_replacing_a_template_is_sufficient_no_private_fields(self):
        doc = writing()
        first, last = deepcopy(doc['demo'][0]), deepcopy(doc['demo'][-1])
        first.update(id='borrow', title='借用 <相机>', actions=[
            dict(label='归还', to='back', secret='hidden', preview=dict(primary=True, secret='hidden'))])
        last.update(id='back', status='已归还', secret='hidden')
        first['preview']['secret'] = 'hidden'
        doc.update(name='设备借还', demo=[first, last], description='hidden', secret='hidden',
                   preview=dict(order=1, lead='借一台相机', intent='我想登记设备借还。', secret='hidden'))
        with TemporaryDirectory() as tmp, patch.object(workflows, 'LIBRARY', Path(tmp).resolve()):
            publish(workflows.LIBRARY / 'equipment.json', doc)
            doc['preview']['order'] = 0
            publish(workflows.LIBRARY / 'earlier.json', doc)
            earlier, sample = workflows.examples()
            self.assertEqual([earlier['id'], sample['id']], ['earlier', 'equipment'])
            self.assertEqual(set(sample), {'id', 'name', 'demo', 'lead', 'intent'})
            self.assertNotIn('hidden', json.dumps(sample))
            self.assertEqual(sample['name'], '设备借还')
            self.assertEqual(sample['demo'][0]['actions'], [dict(label='归还', to='back', primary=True)])
            self.assertEqual(sample['demo'][1]['status'], '已归还')

    def test_branch_controls_are_explicit_public_values_only(self):
        doc = writing()
        change = doc['demo'][1]['preview'] = dict(surface='示例会话',intent='仅保存偏好。',private='hidden')
        with TemporaryDirectory() as tmp, patch.object(workflows,'LIBRARY',Path(tmp).resolve()):
            path = workflows.LIBRARY / 'alternate.json'
            publish(path,doc)
            item, = workflows.examples()
            self.assertEqual(item['demo'][1]['intent'], change['intent'])
            self.assertEqual(item['demo'][1]['surface'], change['surface'])
            self.assertNotIn('hidden',str(item))
            for key, invalid in [('intent',''), ('intent','多行\n文本'), ('surface','长'*25), ('intent',False)]:
                with self.subTest(key=key,invalid=invalid):
                    doc['demo'][1]['preview'] = {key:invalid}
                    publish(path,doc)
                    self.assertEqual(workflows.examples(),[])
                    self.assertIsNotNone(workflows._document(path))

    def test_missing_disabled_oversized_invalid_or_cyclic_samples_are_isolated(self):
        doc = writing()
        with TemporaryDirectory() as tmp, patch.object(workflows, 'LIBRARY', Path(tmp).resolve()):
            self.assertEqual(workflows.examples(), [])
            publish(workflows.LIBRARY / 'working.json', doc)
            path = workflows.LIBRARY / 'other.json'
            for raw in ['{', '[' * 3000 + ']' * 3000, '{"a":1,"a":2}', ' ' * 65537]:
                path.write_text(raw, encoding='utf-8')
                self.assertEqual([item['id'] for item in workflows.examples()], ['working'])
            for change in (
                    lambda d: d.pop('preview'),
                    lambda d: d.update(enabled=False),
                    lambda d: d['preview'].update(order=True),
                    lambda d: d['preview'].update(intent='bad\nvalue'),
                    lambda d: d['demo'][0].update(preview=dict(showLast=True)),
                    lambda d: d['demo'][0].update(preview=dict(keep=1)),
                    lambda d: d['demo'][-2]['preview'].update(keep=True),
                    lambda d: d['demo'][0]['actions'][0].update(preview=None),
                    lambda d: d['demo'][0]['actions'][0].update(to='missing'),
                    lambda d: d['demo'][0]['actions'][0].update(to='draft'),
                    lambda d: d['demo'][0].update(actions=[]),
                    lambda d: d['demo'][0]['actions'][1].update(preview=dict(primary=True)),
                    lambda d: d['demo'][0]['actions'][1].update(preview=dict(label='')),
                    lambda d: d['demo'][0].pop('preview')):
                other = deepcopy(doc)
                change(other)
                publish(path, other)
                self.assertEqual([item['id'] for item in workflows.examples()], ['working'])


class ExampleServiceTests(WorkspaceCase):
    def test_anonymous_listing_ignores_local_templates_and_never_opens_setup(self):
        local = self.directory / 'guides' / 'workflows'
        private = writing()
        private['name'] = '本机私有名称'
        private['demo'][0]['body'] = '本机私有样本'
        for name in ('writing', 'local'):
            publish(local / (name + '.json'), private)
        expected = workflows.examples()
        before = self.store.read(), self.session.history(), self.store.mailbox.listing()
        with patch.object(self.store, 'read', side_effect=AssertionError), \
                patch.object(workflows, 'library', side_effect=AssertionError), \
                patch.object(workflows, 'display', side_effect=AssertionError):
            client = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
            self.addCleanup(client.close)
            client.request('GET', '/api/workflow-examples?path=local')
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(json.loads(response.read()), expected)
        self.assertNotIn('本机私有', json.dumps(expected, ensure_ascii=False))
        self.assertEqual(before, (self.store.read(), self.session.history(), self.store.mailbox.listing()))
        self.assertEqual(workflows.library(self.store)['writing']['name'], '本机私有名称')

    def test_presentation_does_not_invalidate_an_existing_configuration(self):
        public = writing()
        original = workflows.library(self.store)['writing']
        self.assertNotIn('"preview"', json.dumps(original))
        local = self.directory / 'guides' / 'workflows' / 'writing.json'
        public['preview'] = None
        public['demo'][0]['actions'][0]['preview'] = dict(label='改样式')
        publish(local, public)
        self.assertEqual(original, workflows.library(self.store)['writing'])
        public['plan']['subscriptions'][0]['name'] = '真实变更'
        publish(local, public)
        self.assertNotEqual(original, workflows.library(self.store)['writing'])
