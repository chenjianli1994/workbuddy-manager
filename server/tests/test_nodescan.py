"""临时 sing-box 探测（`server/services/nodescan.py`）。

**不真起 sing-box**：`subprocess.Popen`、`socket`、`httpx` 全部打桩。要守住的性质：

  1. 临时配置的形状（inbound/outbound/detour/route 全对）—— 形状错了 sing-box 起不来，
     而这时报出来的错误往往看不出是配置生成的问题；
  2. 端口只从 21060~21199 挑、跳过已占用的（碰常驻段 21001~21059 就是把在线路顶掉）；
  3. 失败也要有结果（`ok=False` + `error`），且临时文件与进程都清干净；
  4. reality / hysteria2 失败时带 `note`，界面据此解释「该协议经前置隧道不可用」；
  5. 状态机（total/done/ok/fail/current）、取消、以及进程重启后陈旧 `running` 的纠正。
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.services import nodescan

NODE = {
    'id': 'sub:良心云:3f9a2c1b',
    'source': 'sub',
    'source_name': '良心云',
    'remark': '🇯🇵日本高速01|CTCU|0.5x',
    'region': 'JP',
    'protocol': 'vless',
    'server': 'cfyes.7770006.xyz',
    'port': 443,
    'tls': True,
    'reality': False,
    'transport': 'ws',
    'usable': True,
    'reason': '',
    'outbound': {
        'type': 'vless',
        'server': 'cfyes.7770006.xyz',
        'server_port': 443,
        'uuid': 'c001c5ae-75d9-4699-8fbb-5e168c3549ef',
        'tls': {'enabled': True, 'server_name': 'jp1-lx.7770006.xyz',
                'utls': {'enabled': True, 'fingerprint': 'safari'}},
        'transport': {'type': 'ws', 'path': '/liangxin/data/jp',
                      'headers': {'Host': 'jp1-lx.7770006.xyz'}},
    },
}


class _FakeProc:
    """假进程：只提供探测路径用到的那几个方法。"""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.pid = 4242
        self.terminated = False
        self.killed = False
        self._code = None

    def poll(self):
        return self._code

    def terminate(self) -> None:
        self.terminated = True
        self._code = 0

    def kill(self) -> None:
        self.killed = True
        self._code = -9

    def wait(self, timeout=None):
        return 0


class _FakeResponse:
    def __init__(self, payload, status: int = 200) -> None:
        self.status_code = status
        self._payload = payload
        self.headers = {'content-type': 'application/json'}

    def json(self):
        return self._payload


class _FakeClient:
    """假 httpx.Client：经 socks 端口拿到的「出口信息」。"""

    payload: dict = {'ip': '203.10.99.34', 'country': 'Japan', 'city': 'Tokyo',
                     'org': 'AS2516 KDDI'}
    status = 200

    def __init__(self, *args, **kwargs) -> None:
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def get(self, url):
        return _FakeResponse(self.payload, self.status)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.nodescan_dir = self.root / 'nodescan'
        self.nodescan_dir.mkdir()
        self.exe = self.root / 'sing-box.exe'
        self.exe.write_bytes(b'')

        patch = mock.patch.object(config, 'NODESCAN_DIR', self.nodescan_dir)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(config, 'NODESCAN_FRONT_PORT', 10808)
        patch.start()
        self.addCleanup(patch.stop)
        # 模块级单例与取消标志每例重置，避免用例之间互相污染
        for name, value in (('_job', {}), ('_thread', None),
                            ('_cancel', __import__('threading').Event())):
            patch = mock.patch.object(nodescan, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def _probe(self, node: dict | None = None, **kwargs) -> dict:
        return nodescan.probe_node(node or NODE, front_port=10808, timeout=8,
                                   exe=self.exe, **kwargs)


class BuildConfigTest(_Base):
    def test_shape_matches_contract(self) -> None:
        """文档 5.1 的临时实例配置：socks in → node(detour front) → front。"""
        cfg = nodescan.build_config(NODE, 21060, 10808)
        self.assertEqual(cfg['log'], {'level': 'error'})
        self.assertEqual(cfg['inbounds'], [
            {'type': 'socks', 'tag': 'in', 'listen': '127.0.0.1', 'listen_port': 21060},
        ])
        node, front = cfg['outbounds']
        self.assertEqual(node['tag'], 'node')
        self.assertEqual(node['detour'], 'front')
        # 出站字段原样带过来（中间不做字段映射，免得两处漂移）
        self.assertEqual(node['type'], 'vless')
        self.assertEqual(node['server'], 'cfyes.7770006.xyz')
        self.assertEqual(node['transport']['path'], '/liangxin/data/jp')
        self.assertEqual(front, {'type': 'socks', 'tag': 'front', 'server': '127.0.0.1',
                                 'server_port': 10808})
        self.assertEqual(cfg['route'], {'rules': [{'inbound': ['in'], 'outbound': 'node'}],
                                        'final': 'front'})

    def test_does_not_mutate_node_outbound(self) -> None:
        source = dict(NODE['outbound'])
        nodescan.build_config(NODE, 21060, 10808)
        self.assertEqual(NODE['outbound'], source)
        self.assertNotIn('tag', NODE['outbound'])

    def test_safe_id_replaces_illegal_chars(self) -> None:
        """id 里的 `:` 与中文都要换掉，否则当文件名写不出来。"""
        safe = nodescan.safe_id('sub:良心云:3f9a2c1b')
        self.assertTrue(safe.startswith('sub'))
        self.assertTrue(safe.endswith('3f9a2c1b'))
        self.assertNotIn(':', safe)
        self.assertTrue(all(ch.isascii() for ch in safe))
        self.assertTrue(nodescan.safe_id(''))


class FreePortTest(_Base):
    def test_skips_occupied_ports(self) -> None:
        with mock.patch.object(nodescan, '_port_free',
                               side_effect=lambda port: port >= 21062):
            self.assertEqual(nodescan.free_port(), 21062)

    def test_default_range_never_touches_resident_ports(self) -> None:
        """探测段起点必须高于常驻段末尾（21059），否则会把在线线路顶掉。"""
        self.assertGreater(nodescan.PORT_START, 21059)
        with mock.patch.object(nodescan, '_port_free', return_value=True):
            self.assertEqual(nodescan.free_port(), nodescan.PORT_START)

    def test_exhausted_raises(self) -> None:
        with mock.patch.object(nodescan, '_port_free', return_value=False):
            with self.assertRaises(RuntimeError):
                nodescan.free_port(21060, 21061)


class ProbeNodeTest(_Base):
    def test_success_records_exit_ip_and_cleans_up(self) -> None:
        proc = _FakeProc()
        with mock.patch('subprocess.Popen', return_value=proc) as popen, \
                mock.patch.object(nodescan, '_wait_listen', return_value=True), \
                mock.patch.object(nodescan, 'free_port', return_value=21060), \
                mock.patch('httpx.Client', _FakeClient):
            result = self._probe()

        self.assertTrue(result['ok'])
        self.assertEqual(result['exit_ip'], '203.10.99.34')
        self.assertIn('Japan', result['exit_info'])
        self.assertEqual(result['error'], '')
        self.assertEqual(result['note'], '')
        self.assertEqual(result['id'], NODE['id'])
        self.assertGreater(result['scanned_at'], 0)
        # 进程按 PID 收掉，命令行是 sing-box run -c <临时配置>
        self.assertTrue(proc.terminated)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1:3], ['run', '-c'])
        self.assertTrue(argv[0].endswith('sing-box.exe'))
        # 不留垃圾：临时配置与临时日志都删掉
        self.assertEqual(list((self.nodescan_dir / 'tmp').glob('*.json')), [])
        self.assertEqual(list((self.nodescan_dir / 'logs').glob('*.log')), [])

    def test_written_config_uses_free_port(self) -> None:
        written: list[tuple[Path, dict]] = []
        real_write = nodescan._atomic_write_json

        def capture(target, payload):
            written.append((Path(target), payload))
            real_write(target, payload)

        with mock.patch.object(nodescan, '_atomic_write_json', side_effect=capture), \
                mock.patch('subprocess.Popen', return_value=_FakeProc()), \
                mock.patch.object(nodescan, '_wait_listen', return_value=True), \
                mock.patch.object(nodescan, 'free_port', return_value=21077), \
                mock.patch('httpx.Client', _FakeClient):
            self._probe()

        path, payload = written[0]
        self.assertTrue(str(path).endswith('.json'))
        self.assertIn('tmp', path.parts)
        self.assertEqual(payload['inbounds'][0]['listen_port'], 21077)

    def test_port_not_listening_reports_failure(self) -> None:
        proc = _FakeProc()
        with mock.patch('subprocess.Popen', return_value=proc), \
                mock.patch.object(nodescan, '_wait_listen', return_value=False), \
                mock.patch.object(nodescan, 'free_port', return_value=21060):
            result = self._probe()

        self.assertFalse(result['ok'])
        self.assertIn('监听', result['error'])
        self.assertEqual(result['exit_ip'], '')
        # 失败路径同样必须收进程、删文件
        self.assertTrue(proc.terminated)
        self.assertEqual(list((self.nodescan_dir / 'tmp').glob('*.json')), [])

    def test_probe_error_does_not_raise(self) -> None:
        class _Boom(_FakeClient):
            def get(self, url):
                raise RuntimeError('隧道断开')

        with mock.patch('subprocess.Popen', return_value=_FakeProc()), \
                mock.patch.object(nodescan, '_wait_listen', return_value=True), \
                mock.patch.object(nodescan, 'free_port', return_value=21060), \
                mock.patch('httpx.Client', _Boom):
            result = self._probe()

        self.assertFalse(result['ok'])
        self.assertIn('隧道断开', result['error'])

    def test_popen_failure_does_not_raise(self) -> None:
        with mock.patch('subprocess.Popen', side_effect=OSError('找不到 exe')), \
                mock.patch.object(nodescan, 'free_port', return_value=21060):
            result = self._probe()

        self.assertFalse(result['ok'])
        self.assertIn('找不到 exe', result['error'])


class NoteTest(_Base):
    def _failing(self, node: dict) -> dict:
        with mock.patch('subprocess.Popen', return_value=_FakeProc()), \
                mock.patch.object(nodescan, '_wait_listen', return_value=False), \
                mock.patch.object(nodescan, 'free_port', return_value=21060):
            return self._probe(node)

    def test_reality_failure_notes_tunnel(self) -> None:
        node = dict(NODE, reality=True, protocol='vless')
        self.assertEqual(self._failing(node)['note'], nodescan.NOTE_TUNNEL)

    def test_hysteria2_failure_notes_tunnel(self) -> None:
        node = dict(NODE, protocol='hysteria2', reality=False)
        self.assertEqual(self._failing(node)['note'], nodescan.NOTE_TUNNEL)

    def test_ws_node_failure_has_no_note(self) -> None:
        self.assertEqual(self._failing(dict(NODE))['note'], '')

    def test_success_has_no_note_even_for_hysteria2(self) -> None:
        node = dict(NODE, protocol='hysteria2')
        with mock.patch('subprocess.Popen', return_value=_FakeProc()), \
                mock.patch.object(nodescan, '_wait_listen', return_value=True), \
                mock.patch.object(nodescan, 'free_port', return_value=21060), \
                mock.patch('httpx.Client', _FakeClient):
            result = self._probe(node)
        self.assertTrue(result['ok'])
        self.assertEqual(result['note'], '')


class ScanJobTest(_Base):
    def _nodes(self, count: int = 3) -> list[dict]:
        return [dict(NODE, id=f'sub:良心云:{index}', remark=f'🇯🇵日本高速0{index}')
                for index in range(1, count + 1)]

    def _fake_probe(self, ok_ids: set[str] | None = None, on_call=None):
        ok_ids = ok_ids or set()

        def probe(node, *, front_port, timeout, exe):
            if on_call is not None:
                on_call(node)
            return {'id': node['id'], 'remark': node['remark'], 'region': 'JP',
                    'protocol': 'vless', 'ok': node['id'] in ok_ids, 'ms': 5,
                    'exit_ip': '203.0.113.7' if node['id'] in ok_ids else '',
                    'exit_info': '', 'error': '' if node['id'] in ok_ids else '超时',
                    'note': '', 'scanned_at': int(time.time())}

        return probe

    def test_state_machine_counts_progress(self) -> None:
        nodes = self._nodes(3)
        ok_ids = {'sub:良心云:1'}
        with mock.patch.object(nodescan, '_find_exe', return_value=self.exe), \
                mock.patch.object(nodescan, 'probe_node',
                                  side_effect=self._fake_probe(ok_ids)):
            job = nodescan.start_scan(nodes, regions=['JP'], concurrency=1, timeout=8)
            self.assertTrue(job['running'])
            self.assertEqual(job['total'], 3)
            self.assertEqual(job['done'], 0)
            self.assertEqual(job['regions'], ['JP'])
            nodescan._thread.join(10)

        state = nodescan.status()
        self.assertFalse(state['running'])
        self.assertEqual(state['total'], 3)
        self.assertEqual(state['done'], 3)
        self.assertEqual(state['ok'], 1)
        self.assertEqual(state['fail'], 2)
        self.assertEqual(state['current'], '')
        self.assertEqual(len(state['results']), 3)
        self.assertGreater(state['finished_at'], 0)

        saved = json.loads((self.nodescan_dir / 'scan-state.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['done'], 3)
        self.assertEqual(len(saved['results']), 3)

    def test_missing_exe_finishes_with_error(self) -> None:
        with mock.patch.object(nodescan, '_find_exe', return_value=None):
            nodescan.start_scan(self._nodes(2), regions=['JP'])
            nodescan._thread.join(10)
        state = nodescan.status()
        self.assertFalse(state['running'])
        self.assertEqual(state['done'], 0)
        self.assertIn('sing-box', state['error'])

    def test_cancel_stops_after_current_item(self) -> None:
        nodes = self._nodes(3)
        seen: list[str] = []

        def on_call(node):
            seen.append(node['id'])
            nodescan.cancel()

        with mock.patch.object(nodescan, '_find_exe', return_value=self.exe), \
                mock.patch.object(nodescan, 'probe_node',
                                  side_effect=self._fake_probe(set(), on_call)):
            nodescan.start_scan(nodes, regions=['JP'], concurrency=1)
            nodescan._thread.join(10)

        self.assertEqual(len(seen), 1)          # 当前这条测完就退出
        state = nodescan.status()
        self.assertFalse(state['running'])
        self.assertFalse(nodescan.running())
        self.assertEqual(state['done'], 1)
        self.assertIn('取消', state['error'])

    def test_cancel_response_shape(self) -> None:
        with mock.patch.object(nodescan, '_find_exe', return_value=None):
            nodescan.start_scan(self._nodes(1), regions=['JP'])
            nodescan._thread.join(10)
        result = nodescan.cancel()
        self.assertEqual(result, {'ok': True, 'running': False})

    def test_stale_running_state_is_corrected(self) -> None:
        """进程被杀时留下的 `running=True` 必须被纠正，且保留上次结果。"""
        path = self.nodescan_dir / 'scan-state.json'
        path.write_text(json.dumps({
            'running': True, 'started_at': 1761000000, 'finished_at': 0,
            'total': 5, 'done': 5, 'ok': 3, 'fail': 2, 'current': '',
            'regions': ['JP'], 'error': '',
            'results': [{'id': 'sub:x:1', 'ok': True, 'remark': '🇯🇵日本'}],
        }, ensure_ascii=False), encoding='utf-8')

        state = nodescan.status()
        self.assertFalse(state['running'])
        self.assertEqual(len(state['results']), 1)
        self.assertGreater(state['finished_at'], 0)

        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertFalse(saved['running'])
        self.assertEqual(len(saved['results']), 1)

    def test_status_without_state_file_is_empty(self) -> None:
        state = nodescan.status()
        self.assertFalse(state['running'])
        self.assertEqual(state['total'], 0)
        self.assertEqual(state['results'], [])


class ProbeExitFallbackTest(_Base):
    """探测站按出口 IP 限流时的回退与「不算失败」（真机上踩到的）。"""

    class _Scripted:
        """按 URL 顺序返回预设响应；元素是异常实例就抛出。"""

        script: dict[str, object] = {}
        calls: list[str] = []

        def __init__(self, *args, **kwargs) -> None:
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def get(self, url):
            self.calls.append(url)
            item = self.script.get(url, RuntimeError(f'unexpected url {url}'))
            if isinstance(item, BaseException):
                raise item
            return item

    def setUp(self) -> None:
        super().setUp()
        type(self)._Scripted.calls = []
        patch = mock.patch('httpx.Client', self._Scripted)
        patch.start()
        self.addCleanup(patch.stop)

    def _serve(self, mapping: dict[str, object]) -> None:
        type(self)._Scripted.script = mapping

    def test_429_on_every_url_means_tunnel_alive(self) -> None:
        """全部 429 = 出口可达、探测站限流 → 算可用，并写明原因。"""
        self._serve({url: _FakeResponse({}, status=429) for url in nodescan._probe_urls()})
        ok, ip, info, error, note = nodescan._probe_exit(21060, 8)
        self.assertTrue(ok)
        self.assertEqual((ip, info, error), ('', '', ''))
        self.assertIn(nodescan.NOTE_RATE_LIMIT, note)
        self.assertIn('429', note)

    def test_falls_back_to_next_url_after_429(self) -> None:
        """第一条 429 时换下一条拿到 IP，最终结果与限流无关。"""
        urls = nodescan._probe_urls()
        self._serve({urls[0]: _FakeResponse({}, status=429),
                     urls[1]: _FakeResponse({'ip': '203.10.99.34', 'country': 'Japan'})})
        ok, ip, info, error, note = nodescan._probe_exit(21060, 8)
        self.assertTrue(ok)
        self.assertEqual(ip, '203.10.99.34')
        self.assertEqual(error, '')
        self.assertEqual(note, '')
        self.assertEqual(type(self)._Scripted.calls[:2], urls[:2])

    def test_transport_error_stops_immediately(self) -> None:
        """链路断了就不换 URL：换探测站问不出新答案，只会让坏节点多耗两倍时间。"""
        urls = nodescan._probe_urls()
        self._serve({urls[0]: RuntimeError('隧道断开'),
                     urls[1]: _FakeResponse({'ip': '1.2.3.4'})})
        ok, ip, _, error, _ = nodescan._probe_exit(21060, 8)
        self.assertFalse(ok)
        self.assertEqual(ip, '')
        self.assertIn('隧道断开', error)
        self.assertEqual(type(self)._Scripted.calls, [urls[0]])

    def test_trace_text_is_parsed_when_not_json(self) -> None:
        """cloudflare trace 是纯文本：json() 抛错时要回落到 key=value 解析。"""

        class _Trace(_FakeResponse):
            def __init__(self) -> None:
                super().__init__({})
                self.text = 'fl=448f124\nip=203.10.99.34\nloc=JP\n'

            def json(self):
                raise ValueError('not json')

        urls = nodescan._probe_urls()
        self._serve({urls[0]: _Trace()})
        ok, ip, info, error, _ = nodescan._probe_exit(21060, 8)
        self.assertTrue(ok)
        self.assertEqual((ip, info, error), ('203.10.99.34', 'JP', ''))

    def test_note_reaches_result_on_rate_limit(self) -> None:
        """限流备注必须出现在结果里（界面据此解释为什么没有出口 IP）。"""
        self._serve({url: _FakeResponse({}, status=429) for url in nodescan._probe_urls()})
        with mock.patch('subprocess.Popen', return_value=_FakeProc()), \
                mock.patch.object(nodescan, '_wait_listen', return_value=True), \
                mock.patch.object(nodescan, 'free_port', return_value=21060):
            result = self._probe()

        self.assertTrue(result['ok'])
        self.assertEqual(result['exit_ip'], '')
        self.assertIn(nodescan.NOTE_RATE_LIMIT, result['note'])


class ProbeUrlOrderTest(unittest.TestCase):
    def test_env_url_comes_first_and_list_is_deduped(self) -> None:
        with mock.patch.object(config, 'PROXY_PROBE_URL', 'https://ifconfig.co/json'):
            urls = nodescan._probe_urls()
        self.assertEqual(urls[0], 'https://ifconfig.co/json')
        self.assertEqual(len(urls), len(set(urls)))
        self.assertIn('https://www.cloudflare.com/cdn-cgi/trace', urls)

    def test_blank_env_url_is_skipped(self) -> None:
        with mock.patch.object(config, 'PROXY_PROBE_URL', '  '):
            urls = nodescan._probe_urls()
        self.assertNotIn('', urls)
        self.assertEqual(urls, list(nodescan.PROBE_URLS))

    def test_parse_trace_reads_ip_and_loc(self) -> None:
        ip, info = nodescan._parse_trace('fl=x\nip=203.10.99.34\nloc=JP\nts=1\n')
        self.assertEqual((ip, info), ('203.10.99.34', 'JP'))

    def test_parse_trace_without_ip_is_empty(self) -> None:
        self.assertEqual(nodescan._parse_trace('fl=x\nts=1\n'), ('', ''))


if __name__ == '__main__':
    unittest.main()
