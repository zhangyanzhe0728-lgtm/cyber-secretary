"""配置卡片可逐项保存，工作台和命令行仍应能把已累积的大配置改回去。"""
from datetime import date, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from configuration import ConfigStore
import guide
from web.server import make_server


class ConfigurationSize(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.config = ConfigStore(Path(directory) / 'config.json')
        server = self.enterContext(make_server(self.config, None, 0))
        self.port = server.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

    def post(self, route, body, *, origin=None, length=None):
        headers = {'Content-Type': 'application/json', 'X-Event-Config': '1',
                   'Origin': origin or self.origin, 'Sec-Fetch-Site': 'same-origin'}
        if length is not None:
            # 声明超限时应在读正文前拒绝。无需传输超限数据，避免 Windows 重置连接。
            headers['Content-Length'] = str(length)
        client = HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            client.request('POST', '/api/' + route, body, headers)
            response = client.getresponse()
            return response.status, json.load(response)
        finally:
            client.close()

    def test_existing_large_config_can_be_disabled_and_trimmed(self):
        doc = self.config.read()
        for n in range(1000):
            key = f'fixture-{n}'
            slot = date.today() + timedelta(days=2+n)
            doc['sources'].append(dict(id=key, kind='timer', name=f'提醒 {n}',
                config=dict(date=slot.isoformat(), time='15:00', zone='Asia/Shanghai', missed='latest')))
            doc['subscriptions'].append(dict(id=key, enabled=True, delivery='internal',
                match=dict(sourceId=key, type='timer.tick'), rules=[dict(title='测试', rules=['合成规则' * 75])]))
        self.config.save(doc)
        with patch.object(guide, 'DEFAULT_CONFIG', self.config.path):
            cli = guide.Local(self.port)
        doc = cli.request('config')
        doc['subscriptions'][-1]['enabled'] = False
        body = json.dumps(doc, ensure_ascii=False, separators=(',', ':')).encode()
        self.assertGreater(len(body), 1 << 20)
        self.assertEqual(self.post('config', body, origin='https://example.org')[0], 403)
        status, changed = self.post('config', body)
        self.assertEqual(status, 200)
        self.assertEqual(changed, dict(doc, revision=doc['revision'] + 1))
        self.assertEqual(self.post('config', body)[0], 409)
        changed['subscriptions'].pop()
        changed['sources'].pop()
        self.assertEqual(cli.request('config', changed), dict(changed, revision=changed['revision'] + 1))

    def test_only_config_may_grow_with_the_existing_file_and_only_to_a_limit(self):
        boundary = 1 << 20
        self.assertEqual(self.post('config', b'', length=boundary + 1)[0], 400)
        with patch.object(self.config, 'path') as path:
            path.stat.return_value.st_size = 2 * boundary
            self.assertEqual(self.post('workspace', b'', length=boundary + 1)[0], 400)
            self.assertEqual(self.post('config', b'', length=3 * boundary)[0], 400)
            path.stat.return_value.st_size = 16 * boundary
            self.assertEqual(self.post('config', b'', length=8 * boundary + 1)[0], 400)
