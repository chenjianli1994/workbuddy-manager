"""`/api/nodes/sources` 的接口级用例。

重点是**破坏性写入的护栏**：这个接口拿着「脱敏后的订阅地址」回写，任何一次
残缺提交都可能把订阅凭据永久抹掉（现场发生过：一次「启用」把良心云整条丢了、
把亏钱的地址写成空串，从此两个源一条节点都拉不到）。
"""
from __future__ import annotations

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import db, security
from server.routers import nodes as nodes_router
from server.services import nodescan, nodesource

ADMIN = {'username': 'admin', 'role': 'admin'}

SUB_A = {'name': '良心云',
         'url': 'https://liangxin.xyz/api/v1/liangxin?OwO=realsecret', 'enabled': True}
SUB_B = {'name': '亏钱',
         'url': 'https://dash.xn--cp3a08l.com/api/v1/pq/61723791a413806fc152016f62d03d72',
         'enabled': True}


class _Base(unittest.TestCase):
    def setUp(self):
        self.store: dict = {'node_scan': {'subs': [dict(SUB_A), dict(SUB_B)],
                                          'db_enabled': False, 'db_path': '',
                                          'regions': ['JP', 'SG', 'HK'],
                                          'front_port': 10808, 'singbox_exe': '',
                                          'concurrency': 1, 'timeout': 8}}
        patches = [
            mock.patch.object(db, 'get_setting',
                              lambda key, default=None: self.store.get(key, default)),
            mock.patch.object(db, 'set_setting',
                              lambda key, value: self.store.__setitem__(key, value)),
            mock.patch.object(nodesource, 'find_singbox', lambda: None),
            mock.patch.object(nodesource, 'find_v2rayn_db', lambda: None),
            mock.patch.object(nodescan, 'front_port', lambda: 10808),
            mock.patch.object(security, 'audit', lambda *a, **k: None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(nodes_router.router)
        app.dependency_overrides[security.require_session_admin] = lambda: ADMIN
        self.client = TestClient(app)

    def stored_subs(self) -> list[dict]:
        return self.store['node_scan']['subs']


class SourcesReadTest(_Base):
    def test_lists_sources_masked(self):
        data = self.client.get('/api/nodes/sources').json()
        subs = [s for s in data['sources'] if s['kind'] == 'sub']
        self.assertEqual([s['name'] for s in subs], ['良心云', '亏钱'])
        self.assertTrue(subs[0]['url'].endswith('?OwO=***'))
        self.assertTrue(subs[1]['url'].endswith('/pq/***'))

    def test_counts_come_from_settings_not_cache(self):
        """条数读落库的 counts：缓存没写（有源失败）时也不能显示 0。"""
        self.store['node_scan']['counts'] = {'良心云': 42, '亏钱': 64}
        data = self.client.get('/api/nodes/sources').json()
        subs = {s['name']: s for s in data['sources'] if s['kind'] == 'sub'}
        self.assertEqual(subs['良心云']['count'], 42)
        self.assertEqual(subs['亏钱']['count'], 64)

    def test_disabled_source_shows_zero(self):
        self.store['node_scan']['counts'] = {'良心云': 42}
        self.store['node_scan']['subs'][0]['enabled'] = False
        data = self.client.get('/api/nodes/sources').json()
        subs = {s['name']: s for s in data['sources'] if s['kind'] == 'sub'}
        self.assertEqual(subs['良心云']['count'], 0)

    def test_problems_from_stored_errors(self):
        self.store['node_scan']['errors'] = {'良心云': 'HTTPError: 429'}
        data = self.client.get('/api/nodes/sources').json()
        self.assertIn('良心云：HTTPError: 429', data['problems'])

    def test_requires_admin(self):
        app = FastAPI()
        app.include_router(nodes_router.router)
        self.assertEqual(TestClient(app).get('/api/nodes/sources').status_code, 401)


class SourcesWriteTest(_Base):
    def test_toggle_enabled_persists(self):
        subs = [dict(SUB_A, url='https://liangxin.xyz/api/v1/liangxin?OwO=***', enabled=False),
                dict(SUB_B, url='https://dash.xn--cp3a08l.com/api/v1/pq/***')]
        r = self.client.put('/api/nodes/sources', json={'subs': subs})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.stored_subs()[0]['enabled'])
        # 凭据在往返里没丢
        self.assertEqual(self.stored_subs()[0]['url'], SUB_A['url'])

    def test_masked_url_keeps_secret(self):
        subs = [dict(SUB_A, url='https://liangxin.xyz/api/v1/liangxin?OwO=***'),
                dict(SUB_B, url='https://dash.xn--cp3a08l.com/api/v1/pq/***')]
        self.client.put('/api/nodes/sources', json={'subs': subs})
        self.assertEqual([s['url'] for s in self.stored_subs()],
                         [SUB_A['url'], SUB_B['url']])

    def test_dropping_a_source_is_rejected(self):
        """只提交一条 = 想删掉另一条：拒掉并说明，库里的两条都得在。"""
        r = self.client.put('/api/nodes/sources', json={'subs': [dict(SUB_B)]})
        self.assertEqual(r.status_code, 400)
        self.assertIn('良心云', r.json()['detail'])
        self.assertEqual([s['name'] for s in self.stored_subs()], ['良心云', '亏钱'])

    def test_empty_url_never_overwrites_stored(self):
        """地址提交成空串（界面状态没同步的典型症状）→ 留住已存地址。"""
        subs = [dict(SUB_A, url=''), dict(SUB_B, url='')]
        r = self.client.put('/api/nodes/sources', json={'subs': subs})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([s['url'] for s in self.stored_subs()],
                         [SUB_A['url'], SUB_B['url']])

    def test_db_enabled_and_regions(self):
        r = self.client.put('/api/nodes/sources', json={'db_enabled': True,
                                                        'regions': ['JP', 'HK']})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(self.store['node_scan']['db_enabled'])
        self.assertEqual(self.store['node_scan']['regions'], ['JP', 'HK'])
        # subs 没提交 → 原样不动
        self.assertEqual([s['name'] for s in self.stored_subs()], ['良心云', '亏钱'])


if __name__ == '__main__':
    unittest.main()
