"""常驻线路落地（`server/services/routetunnel.py`）。

**不真起 sing-box、不真连端口**。要守住的性质：

  1. 名字与端口按区域段分配，第一个未占用优先，段边界用尽要报错而不是越界；
  2. `upsert_routes` 幂等：同 id 两次调用，条目数、名字、端口都不变；
  3. 只动涉及条目：其它线路、`front` 出站与 `final` 原样保留；
  4. 写上游 `config.json` 时**只动 `proxies` 段**，其它键逐字节不变（丢一次就是
     用户的口令或计划没了）；
  5. `wait_listen` 超时要如实报 `missing`，不能假装起来了。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.services import proxyroutes, routetunnel

ITEMS = [
    {'id': 'sub:良心云:aaa', 'region': 'JP', 'remark': '🇯🇵日本高速01',
     'outbound': {'type': 'vless', 'server': 'jp-new.example', 'server_port': 443,
                  'uuid': 'uuid-a'}},
    {'id': 'sub:亏钱:bbb', 'region': 'SG', 'remark': '🇸🇬新加坡01',
     'outbound': {'type': 'vless', 'server': 'sg-new.example', 'server_port': 443,
                  'uuid': 'uuid-b'}},
]

ADMIN = {'username': 'admin', 'role': 'admin'}

#: `apply` 接口用到的两条节点（一条 JP 会落地，一条 HK 备用）。
NODE_OK = {
    'id': 'sub:良心云:aaa', 'source': 'sub', 'source_name': '良心云',
    'remark': '🇯🇵日本高速01', 'region': 'JP', 'protocol': 'vless',
    'server': 'jp-new.example', 'port': 443, 'tls': True, 'reality': False,
    'transport': 'ws', 'usable': True, 'reason': '',
    'outbound': {'type': 'vless', 'server': 'jp-new.example',
                 'server_port': 443, 'uuid': 'uuid-a'},
}
NODE_HK = {
    'id': 'sub:亏钱:ccc', 'source': 'sub', 'source_name': '亏钱',
    'remark': '🇭🇰香港01', 'region': 'HK', 'protocol': 'vless',
    'server': 'hk-new.example', 'port': 443, 'tls': True, 'reality': False,
    'transport': 'ws', 'usable': True, 'reason': '',
    'outbound': {'type': 'vless', 'server': 'hk-new.example',
                 'server_port': 443, 'uuid': 'uuid-c'},
}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.routes_dir = self.root / 'proxy-routes'
        self.routes_dir.mkdir()
        self.routes_cfg = self.routes_dir / 'singbox-routes.json'
        self.node_routes = self.routes_dir / 'node-routes.json'
        self.upstream = self.root / 'upstream-config.json'
        for name, value in (('ROUTES_CONFIG', self.routes_cfg),
                            ('NODE_ROUTES', self.node_routes),
                            ('TUNNEL_LOG', self.routes_dir / 'tunnel.log')):
            patch = mock.patch.object(routetunnel, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(config, 'UPSTREAM_CONFIG', self.upstream)
        patch.start()
        self.addCleanup(patch.stop)
        self._write_routes()

    # ── 夹具 ──
    def _routes_payload(self) -> dict:
        """一份与现网形状一致的常驻配置（jp1 + sg1 + front + direct）。"""
        return {
            'log': {'level': 'warn'},
            'inbounds': [
                {'type': 'socks', 'tag': 'in-jp1', 'listen': '127.0.0.1',
                 'listen_port': 21001},
                {'type': 'socks', 'tag': 'in-sg1', 'listen': '127.0.0.1',
                 'listen_port': 21021},
            ],
            'outbounds': [
                {'type': 'vless', 'tag': 'jp1', 'server': 'jp1.example',
                 'server_port': 443, 'uuid': 'uuid-1', 'detour': 'front'},
                {'type': 'vless', 'tag': 'sg1', 'server': 'sg1.example',
                 'server_port': 443, 'uuid': 'uuid-2', 'detour': 'front'},
                {'type': 'socks', 'tag': 'front', 'server': '127.0.0.1',
                 'server_port': 10808},
                {'type': 'direct', 'tag': 'direct'},
            ],
            'route': {'rules': [
                {'inbound': ['in-jp1'], 'outbound': 'jp1'},
                {'inbound': ['in-sg1'], 'outbound': 'sg1'},
            ], 'final': 'front'},
        }

    def _write_routes(self, payload: dict | None = None) -> None:
        self.routes_cfg.write_text(
            json.dumps(payload if payload is not None else self._routes_payload(),
                       ensure_ascii=False, indent=1), encoding='utf-8')

    def _load_routes(self) -> dict:
        return json.loads(self.routes_cfg.read_text(encoding='utf-8'))

    def _tags(self, cfg: dict, key: str) -> list[str]:
        return [str(item.get('tag') or '') for item in cfg.get(key) or []]


class PickNameTest(_Base):
    def test_first_free_name(self) -> None:
        cfg = routetunnel.load_config()
        self.assertEqual(routetunnel.pick_name('JP', cfg, set()), 'jp2')
        self.assertEqual(routetunnel.pick_name('SG', cfg, set()), 'sg2')
        self.assertEqual(routetunnel.pick_name('HK', cfg, set()), 'hk1')

    def test_skips_names_taken_in_batch(self) -> None:
        cfg = routetunnel.load_config()
        self.assertEqual(routetunnel.pick_name('JP', cfg, {'jp2', 'jp3'}), 'jp4')

    def test_outbound_tag_counts_as_taken(self) -> None:
        """只在 outbounds 里出现的 tag 也算占用（否则会撞出两条同名出站）。"""
        payload = self._routes_payload()
        payload['outbounds'].append({'type': 'vless', 'tag': 'jp2',
                                     'server': 'x.example', 'server_port': 443})
        cfg = payload
        self.assertEqual(routetunnel.pick_name('JP', cfg, set()), 'jp3')

    def test_exhausted_raises(self) -> None:
        payload = self._routes_payload()
        payload['inbounds'] = [
            {'type': 'socks', 'tag': f'in-jp{index}', 'listen': '127.0.0.1',
             'listen_port': 21000 + index} for index in range(1, 20)]
        with self.assertRaises(RuntimeError):
            routetunnel.pick_name('JP', payload, set())

    def test_unknown_region_raises(self) -> None:
        with self.assertRaises(ValueError):
            routetunnel.pick_name('US', self._routes_payload(), set())


class PickPortTest(_Base):
    def test_first_free_port_in_region(self) -> None:
        cfg = routetunnel.load_config()
        self.assertEqual(routetunnel.pick_port('JP', cfg, set()), 21002)
        self.assertEqual(routetunnel.pick_port('SG', cfg, set()), 21022)
        self.assertEqual(routetunnel.pick_port('HK', cfg, set()), 21041)

    def test_skips_ports_taken_in_batch(self) -> None:
        cfg = routetunnel.load_config()
        self.assertEqual(routetunnel.pick_port('JP', cfg, {21002, 21003}), 21004)

    def test_segment_boundary(self) -> None:
        """JP 段是 21001~21019：占满 21001~21018 时应给出 21019，再满就报错。"""
        payload = self._routes_payload()
        payload['inbounds'] = [
            {'type': 'socks', 'tag': f'in-jp{index - 21000}', 'listen': '127.0.0.1',
             'listen_port': index} for index in range(21001, 21019)]
        self.assertEqual(routetunnel.pick_port('JP', payload, set()), 21019)

        payload['inbounds'].append({'type': 'socks', 'tag': 'in-jp19',
                                    'listen': '127.0.0.1', 'listen_port': 21019})
        with self.assertRaises(RuntimeError):
            routetunnel.pick_port('JP', payload, set())

    def test_segments_do_not_overlap(self) -> None:
        ranges = list(routetunnel.PORT_RANGES.values())
        for index, (start, end) in enumerate(ranges):
            self.assertLessEqual(start, end)
            for other_start, other_end in ranges[index + 1:]:
                self.assertTrue(end < other_start or other_end < start)


class UpsertRoutesTest(_Base):
    def test_writes_expected_entries(self) -> None:
        routes = routetunnel.upsert_routes(ITEMS)
        self.assertEqual(routes, [{'name': 'jp2', 'port': 21002},
                                  {'name': 'sg2', 'port': 21022}])

        cfg = self._load_routes()
        self.assertIn('in-jp2', self._tags(cfg, 'inbounds'))
        self.assertIn('in-sg2', self._tags(cfg, 'inbounds'))
        self.assertIn('jp2', self._tags(cfg, 'outbounds'))
        # 新出站必须带 detour=front，且插在 front/direct 之前
        outbounds = cfg['outbounds']
        tags = self._tags(cfg, 'outbounds')
        self.assertLess(tags.index('jp2'), tags.index('front'))
        jp2 = next(item for item in outbounds if item.get('tag') == 'jp2')
        self.assertEqual(jp2['detour'], 'front')
        self.assertEqual(jp2['server'], 'jp-new.example')
        self.assertNotIn('uuid', {k: v for k, v in jp2.items() if k == 'tag'})
        # 规则与 final 都在
        self.assertIn({'inbound': ['in-jp2'], 'outbound': 'jp2'}, cfg['route']['rules'])
        self.assertEqual(cfg['route']['final'], 'front')
        # 幂等映射落盘
        mapping = json.loads(self.node_routes.read_text(encoding='utf-8'))
        self.assertEqual(mapping['sub:良心云:aaa'], 'jp2')

    def test_idempotent_same_ids(self) -> None:
        first = routetunnel.upsert_routes(ITEMS)
        after_first = self._load_routes()
        second = routetunnel.upsert_routes(ITEMS)
        after_second = self._load_routes()

        self.assertEqual(first, second)
        self.assertEqual(len(after_first['inbounds']), len(after_second['inbounds']))
        self.assertEqual(len(after_first['outbounds']), len(after_second['outbounds']))
        self.assertEqual(len(after_first['route']['rules']),
                         len(after_second['route']['rules']))
        self.assertEqual(after_second, after_first)

    def test_only_touches_involved_entries(self) -> None:
        before = self._routes_payload()
        routetunnel.upsert_routes(ITEMS)
        after = self._load_routes()

        jp1_in = next(i for i in after['inbounds'] if i.get('tag') == 'in-jp1')
        jp1_out = next(o for o in after['outbounds'] if o.get('tag') == 'jp1')
        self.assertEqual(jp1_in, before['inbounds'][0])
        self.assertEqual(jp1_out, before['outbounds'][0])
        self.assertEqual(after['route']['rules'][0], before['route']['rules'][0])
        self.assertEqual(after['route']['final'], 'front')
        self.assertIn('front', self._tags(after, 'outbounds'))
        self.assertIn('direct', self._tags(after, 'outbounds'))
        self.assertEqual(after['log'], before['log'])

    def test_skips_items_without_region_or_outbound(self) -> None:
        routes = routetunnel.upsert_routes([
            {'id': 'x:1', 'region': 'US', 'outbound': {'type': 'vless'}},
            {'id': 'x:2', 'region': 'JP', 'outbound': None},
            {'id': '', 'region': 'JP', 'outbound': {'type': 'vless'}},
        ])
        self.assertEqual(routes, [])
        self.assertEqual(self._load_routes(), self._routes_payload())

    def test_missing_config_creates_skeleton(self) -> None:
        self.routes_cfg.unlink()
        routes = routetunnel.upsert_routes(ITEMS[:1])
        self.assertEqual(routes[0]['name'], 'jp1')
        cfg = self._load_routes()
        self.assertEqual(cfg['route']['final'], 'front')
        self.assertIn('front', self._tags(cfg, 'outbounds'))


class WriteUpstreamProxiesTest(_Base):
    def test_only_proxies_section_changes(self) -> None:
        before = {
            'api_key': 'wbk_keep-me',
            'schedule': {'checkin': '08:00'},
            'accounts': [{'uid': 'uid-1', 'proxy': 'px-a'}],
            'routes': [1, 2, 3],
            'proxies': {'px-a': 'socks5://user:secret@eu.example.dev:10000'},
        }
        self.upstream.write_text(json.dumps(before, ensure_ascii=False, indent=1),
                                 encoding='utf-8')

        path = routetunnel.write_upstream_proxies([{'name': 'jp2', 'port': 21002}])
        after = json.loads(self.upstream.read_text(encoding='utf-8'))

        self.assertEqual(path, str(self.upstream))
        for key in ('api_key', 'schedule', 'accounts', 'routes'):
            # 逐字节比较：其它键必须原样保留（序列化形态也不许变）
            self.assertEqual(json.dumps(after[key], ensure_ascii=False, sort_keys=True),
                             json.dumps(before[key], ensure_ascii=False, sort_keys=True),
                             f'{key} 被改动了')
        self.assertEqual(sorted(after), sorted(before))
        # 既有线路保留，新线路加上
        self.assertEqual(after['proxies']['px-a'], before['proxies']['px-a'])
        self.assertEqual(after['proxies']['jp2'], 'socks5://127.0.0.1:21002')

    def test_empty_routes_does_not_touch_file(self) -> None:
        before = {'api_key': 'k', 'proxies': {'px-a': 'socks5://127.0.0.1:1'}}
        self.upstream.write_text(json.dumps(before), encoding='utf-8')
        routetunnel.write_upstream_proxies([])
        self.assertEqual(json.loads(self.upstream.read_text(encoding='utf-8')), before)


class WaitListenTest(_Base):
    def test_reports_missing_after_timeout(self) -> None:
        with mock.patch.object(routetunnel, '_port_open',
                               side_effect=lambda port: port == 21001):
            result = routetunnel.wait_listen([21001, 21002], timeout=0.2)
        self.assertEqual(result['listening'], [21001])
        self.assertEqual(result['missing'], [21002])

    def test_all_listening(self) -> None:
        with mock.patch.object(routetunnel, '_port_open', return_value=True):
            result = routetunnel.wait_listen([21001, 21002], timeout=0.1)
        self.assertEqual(result['listening'], [21001, 21002])
        self.assertEqual(result['missing'], [])


class VerifyRoutesTest(_Base):
    def test_fills_exit_ip(self) -> None:
        async def fake_probe(proxy, *, timeout=8.0, check_url=None):
            self.assertIn('socks5://127.0.0.1:21002', proxy)
            return {'ok': True, 'ms': 12, 'exit_ip': '203.0.113.9',
                    'exit_info': 'Japan · Tokyo'}

        with mock.patch.object(proxyroutes, 'probe_url', fake_probe):
            routes = asyncio.run(routetunnel.verify_routes(
                [{'name': 'jp2', 'port': 21002}], timeout=3.0))

        self.assertTrue(routes[0]['ok'])
        self.assertEqual(routes[0]['exit_ip'], '203.0.113.9')
        self.assertEqual(routes[0]['exit_info'], 'Japan · Tokyo')


class TunnelPortsTest(_Base):
    def test_reads_inbound_ports(self) -> None:
        self.assertEqual(routetunnel.tunnel_ports(), [21001, 21021])

    def test_skeleton_when_missing(self) -> None:
        self.routes_cfg.unlink()
        cfg = routetunnel.load_config()
        self.assertEqual(cfg['inbounds'], [])
        self.assertEqual(cfg['route']['final'], 'front')


class ApplyEndpointTest(_Base):
    """`POST /api/nodes/apply` 的接线（服务层各段都有单测，这里管「串起来对不对」）。

    落地是这个功能的兑现点，顺序错了会留下**看起来成功**的坏状态：
    先写上游 config.json 再重启，用户就有一小段时间拿指到哑端口的线路；
    verify 放在重启之前，测的就不是新线路；skipped 不报出来，人会以为全都落地了。
    """

    def setUp(self) -> None:
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from server import security
        from server.routers import nodes as nodes_router
        from server.services import nodescan, nodesource

        # 上游 config.json 必须真实存在：`write_upstream_proxies` 走
        # `proxyroutes._load()`（全仓唯一的那份读改写），文件不在就直接报错。
        # 里面故意留 `api_key` / `schedule` 与既有 jp1：写线路时它们要原样保留。
        self.upstream.write_text(json.dumps({
            'api_key': 'wbk_keep-me',
            'schedule': {'checkin': '08:00'},
            'proxies': {'jp1': 'socks5://127.0.0.1:21001'},
        }, ensure_ascii=False), encoding='utf-8')

        self.nodes = [dict(NODE_OK), dict(NODE_HK)]
        self.results = [
            {'id': NODE_OK['id'], 'remark': NODE_OK['remark'], 'region': 'JP',
             'protocol': 'vless', 'ok': True, 'ms': 120, 'exit_ip': '203.10.99.34',
             'exit_info': 'Japan · Tokyo', 'error': '', 'note': '', 'scanned_at': 1},
            # 失败的那条不该被落地
            {'id': 'sub:亏钱:dead', 'remark': '🇸🇬新加坡01', 'region': 'SG',
             'protocol': 'hysteria2', 'ok': False, 'ms': 8000, 'exit_ip': '',
             'exit_info': '', 'error': 'ProxyError: socks', 'note': '', 'scanned_at': 1},
        ]
        self.assign_calls: list[tuple[str, int, bool]] = []

        async def fake_verify(routes, timeout=8.0):
            return [{**route, 'exit_ip': '203.0.113.9', 'ok': True} for route in routes]

        def fake_assign(name, count, include_bound=False):
            self.assign_calls.append((name, count, include_bound))
            return {'updated': count, 'names': []}

        for target, name, value in (
            (nodesource, 'load_nodes',
             lambda refresh=False: {'nodes': self.nodes, 'counts': {}, 'problems': []}),
            (nodesource, 'find_singbox', lambda: 'sing-box.exe'),
            (nodescan, 'status', lambda: {'running': False, 'results': self.results}),
            (routetunnel, 'restart_tunnel',
             lambda exe: {'restarted': True, 'pid': 4242, 'error': ''}),
            (routetunnel, 'wait_listen',
             lambda ports, timeout=10.0: {'listening': list(ports), 'missing': []}),
            (routetunnel, 'verify_routes', fake_verify),
            (proxyroutes, 'auto_assign', fake_assign),
            (security, 'audit', lambda *a, **k: None),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        app = FastAPI()
        app.include_router(nodes_router.router)
        app.dependency_overrides[security.require_session_admin] = lambda: ADMIN
        self.client = TestClient(app)

    # ── 夹具 ──
    def _apply(self, **body) -> dict:
        response = self.client.post('/api/nodes/apply', json={'verify': False, **body})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _upstream(self) -> dict:
        return json.loads(self.upstream.read_text(encoding='utf-8'))


class ApplyHappyPathTest(ApplyEndpointTest):
    def test_writes_route_and_upstream_proxies(self) -> None:
        body = self._apply(ids=[])

        self.assertEqual(body['written'], 1)
        self.assertEqual([route['name'] for route in body['routes']], ['jp2'])
        # ① 常驻配置里真的多了一条 inbound/outbound，且 detour 指向 front
        cfg = self._load_routes()
        self.assertIn('in-jp2', self._tags(cfg, 'inbounds'))
        self.assertIn('jp2', self._tags(cfg, 'outbounds'))
        outbound = next(o for o in cfg['outbounds'] if o.get('tag') == 'jp2')
        self.assertEqual(outbound['detour'], 'front')
        # ③ 上游 config.json 只动 proxies 段
        upstream = self._upstream()
        self.assertEqual(upstream['proxies']['jp2'], 'socks5://127.0.0.1:21002')
        self.assertEqual(upstream['api_key'], 'wbk_keep-me')
        self.assertEqual(upstream['schedule'], {'checkin': '08:00'})
        # 原有线路没被动
        self.assertEqual(upstream['proxies']['jp1'], 'socks5://127.0.0.1:21001')

    def test_tunnel_reported_and_ports_listened(self) -> None:
        body = self._apply()
        self.assertTrue(body['tunnel']['restarted'])
        self.assertEqual(body['tunnel']['pid'], 4242)
        self.assertEqual(body['tunnel']['missing'], [])
        self.assertEqual(len(body['tunnel']['listening']), 1)

    def test_verify_fills_exit_ip_on_the_new_routes(self) -> None:
        response = self.client.post('/api/nodes/apply', json={'verify': True})
        self.assertEqual(response.status_code, 200, response.text)
        route = response.json()['routes'][0]
        self.assertEqual(route['exit_ip'], '203.0.113.9')

    def test_only_ok_results_are_applied(self) -> None:
        """没测通的节点不能被落地（列表里那两条 ok=False 会混进来）。"""
        body = self._apply()
        names = {route['name'] for route in body['routes']}
        self.assertNotIn('sg2', names)
        self.assertEqual(len(body['routes']), 1)

    def test_unknown_ids_are_skipped_not_silently_dropped(self) -> None:
        response = self.client.post('/api/nodes/apply',
                                    json={'verify': False, 'ids': ['sub:不在列表里的']})
        self.assertEqual(response.status_code, 400)
        self.assertIn('没有测通的节点', response.json()['detail'])

    def test_apply_is_idempotent(self) -> None:
        """同一批节点再点一次：名字与端口不变，不会多出一条 jp3。"""
        first = self._apply()
        second = self._apply()
        self.assertEqual([r['name'] for r in second['routes']],
                         [r['name'] for r in first['routes']])
        self.assertEqual([r['port'] for r in second['routes']],
                         [r['port'] for r in first['routes']])
        cfg = self._load_routes()
        self.assertEqual(self._tags(cfg, 'outbounds').count('jp2'), 1)

    def test_assign_passes_route_name_and_count(self) -> None:
        body = self._apply(assign={'count': 2, 'include_bound': True})
        self.assertEqual(body['assigned'], 2)
        self.assertEqual(self.assign_calls, [('jp2', 2, True)])

    def test_assign_failure_is_reported_in_skipped(self) -> None:
        from server.services import proxyroutes as svc

        def boom(*a, **k):
            raise svc.RouteError('没有可用账号')

        with mock.patch.object(svc, 'auto_assign', boom):
            body = self._apply(assign={'count': 1})
        self.assertEqual(body['assigned'], 0)
        self.assertTrue(any('jp2' in item and '没有可用账号' in item
                            for item in body['skipped']))


class ApplyRejectTest(ApplyEndpointTest):
    def test_no_ok_results_returns_400(self) -> None:
        from server.services import nodescan

        with mock.patch.object(nodescan, 'status',
                               lambda: {'running': False, 'results': []}):
            response = self.client.post('/api/nodes/apply', json={'verify': False})
        self.assertEqual(response.status_code, 400)
        self.assertIn('没有测通的节点', response.json()['detail'])

    def test_node_missing_from_list_is_reported(self) -> None:
        from server.services import nodesource

        with mock.patch.object(nodesource, 'load_nodes',
                               lambda refresh=False: {'nodes': [], 'problems': []}):
            response = self.client.post('/api/nodes/apply', json={'verify': False})
        self.assertEqual(response.status_code, 400)
        self.assertIn('已不在当前列表里', response.json()['detail'])

    def test_region_without_port_segment_is_reported(self) -> None:
        from server.services import nodescan

        results = [dict(self.results[0], region='US')]
        with mock.patch.object(nodescan, 'status',
                               lambda: {'running': False, 'results': results}):
            response = self.client.post('/api/nodes/apply', json={'verify': False})
        self.assertEqual(response.status_code, 400)
        self.assertIn('没有端口段', response.json()['detail'])

    def test_non_admin_is_rejected(self) -> None:
        from server import security

        self.client.app.dependency_overrides.clear()
        response = self.client.post('/api/nodes/apply', json={'verify': False})
        self.assertIn(response.status_code, (401, 403))


if __name__ == '__main__':
    unittest.main()
