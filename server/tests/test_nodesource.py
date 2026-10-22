"""节点源模块测试：订阅解析、分享链接转换、合并统计。

全部离线：订阅正文是写死的 fixture，网络入口（`urllib.request.urlopen`）一律 mock。
唯一读真实文件的是「节点库不存在」那条——它验证的正是「文件不在」这条路径。
"""
from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from server import config
from server.services import nodesource


# ── 测试夹具（真实形态，取自文档第 2 节的实测样例）──────────
# 6 种协议各一条，覆盖实测出现的两种 vless 形态（tls+ws / reality+tcp）。
LINK_VLESS_WS = (
    'vless://c001c5ae-75d9-4699-8fbb-5e168c3549ef@cfyes.7770006.xyz:443'
    '?encryption=none&security=tls&sni=jp1-lx.7770006.xyz&fp=safari&type=ws'
    '&host=jp1-lx.7770006.xyz&path=%2Fliangxin%2Fdata%2Fjp'
    '#%F0%9F%87%AF%F0%9F%87%B5%E6%97%A5%E6%9C%AC%E9%AB%98%E9%80%9F01'
)
LINK_VLESS_REALITY = (
    'vless://c001c5ae-75d9-4699-8fbb-5e168c3549ef@aws-link1.lxyun.xyz:443'
    '?encryption=none&security=reality&sni=fastcdn.hoyoverse.com&fp=safari'
    '&pbk=TF960L2RQcljFhnd6GKHRO82TGpefFLT25BY-KSuwxA&sid=c8660f6e'
    '&type=tcp&flow=xtls-rprx-vision'
    '#%F0%9F%87%AF%F0%9F%87%B5%E6%97%A5%E6%9C%AC%E4%B8%9C%E4%BA%AC01'
)
LINK_HYSTERIA2 = (
    'hysteria2://c001c5ae-75d9-4699-8fbb-5e168c3549ef@aws-linkhy1.lxyun.xyz:443'
    '?sni=download-porter.hoyoverse.com&insecure=0'
    '#%F0%9F%87%B8%F0%9F%87%AC%E6%96%B0%E5%8A%A0%E5%9D%A101'
)
LINK_TROJAN = ('trojan://tj-pass@tj.example.com:443'
               '?sni=tj.example.com&type=ws&path=%2Ftj&host=tj.example.com'
               '#%F0%9F%87%AD%F0%9F%87%B0%E9%A6%99%E6%B8%AFtrojan')
LINK_SS_SIP002 = ('ss://' + base64.b64encode(b'aes-256-gcm:secret').decode()
                  + '@ss1.example.com:8388'
                    '#%F0%9F%87%B8%F0%9F%87%AC%E6%96%B0%E5%8A%A0%E5%9D%A1ss')
LINK_SS_LEGACY = ('ss://' + base64.b64encode(
    b'chacha20-ietf-poly1305:pass@ss2.example.com:8443').decode()
    + '#%F0%9F%87%AF%F0%9F%87%B5%E6%97%A5%E6%9C%ACss2')

# vmess 是 base64(JSON)，备注在 JSON 的 ps 里。
VMESS_JSON = json.dumps({
    'v': '2', 'ps': '🇸🇬新加坡01|CTCU|0.5x', 'add': 'sg1.example.com',
    'port': '443', 'id': 'b831381d-6324-4d53-ad4f-8cda48b30811', 'aid': '0',
    'scy': 'auto', 'net': 'ws', 'type': 'none', 'host': 'sg1.example.com',
    'path': '/ray', 'tls': 'tls', 'sni': 'sg1.example.com', 'fp': 'chrome',
}, ensure_ascii=False, separators=(',', ':'))
LINK_VMESS = 'vmess://' + base64.b64encode(VMESS_JSON.encode()).decode()

# 信息行：订阅和 v2rayN 库里都会出现，且**绝不能**进节点表。
INFO_LINES = [
    '剩余流量：995.14 GB',
    '套餐到期：2027-04-01',
    '距离下次重置剩余：5 天',
    '官网：https://liangxin.xyz',
    '订阅链接请勿外传',
]


def _sub_body(*links: str) -> bytes:
    """拼一份订阅正文（明文），再按机场的真实做法 base64 编码。"""
    return base64.b64encode('\n'.join(links).encode()).decode().encode()


def _fake_urlopen(payload: bytes):
    """假的 `urllib.request.urlopen`：返回一个能当上下文管理器的响应对象。"""
    def opener(request, timeout=None):        # noqa: ARG001 —— 签名要和真的一致
        handle = mock.MagicMock()
        handle.__enter__.return_value = handle
        handle.__exit__.return_value = False
        handle.read.return_value = payload
        return handle
    return opener


def _profile(**over) -> dict:
    """一行 `ProfileItem`（用 dict 冒充 `sqlite3.Row`，两者都支持 `row['列名']`）。"""
    row = {
        'ConfigType': 5, 'Address': 'cfyes.7770006.xyz', 'Port': 443,
        'Id': 'c001c5ae-75d9-4699-8fbb-5e168c3549ef', 'Network': 'ws',
        'StreamSecurity': 'tls', 'Remarks': '🇯🇵日本高速01', 'Path': '/liangxin',
        'RequestHost': 'jp1-lx.7770006.xyz', 'Sni': 'jp1-lx.7770006.xyz',
        'Flow': '', 'Fingerprint': 'safari', 'PublicKey': '', 'ShortId': '',
        'AllowInsecure': '', 'Ports': '',
    }
    row.update(over)
    return row


def _node(node_id: str, region: str, protocol: str = 'vless',
          source_name: str = 'x') -> dict:
    """`load_sub` / `load_db` 的返回值里节点长这样（4.1 结构）。"""
    return {
        'id': node_id, 'source': 'sub', 'source_name': source_name,
        'remark': node_id,
        'region': region, 'protocol': protocol, 'server': 'h.example.com',
        'port': 443, 'tls': True, 'reality': False, 'transport': 'ws',
        'usable': True, 'reason': '', 'outbound': {'type': protocol},
    }


# ── 分享链接 → outbound ─────────────────────────────────
class TestParseShareLink(unittest.TestCase):
    """6 种协议各一条真实形态的链接，断言的是**完整 outbound**，不是几个字段。"""

    def test_vless_tls_ws(self):
        node = nodesource.parse_share_link(LINK_VLESS_WS)
        self.assertEqual(node['protocol'], 'vless')
        self.assertEqual(node['remark'], '🇯🇵日本高速01')
        self.assertEqual(node['server'], 'cfyes.7770006.xyz')
        self.assertEqual(node['port'], 443)
        self.assertTrue(node['tls'])
        self.assertFalse(node['reality'])
        self.assertEqual(node['transport'], 'ws')
        self.assertEqual(node['region'], 'JP')
        self.assertTrue(node['usable'])
        self.assertEqual(node['reason'], '')
        self.assertEqual(node['outbound'], {
            'type': 'vless',
            'server': 'cfyes.7770006.xyz',
            'server_port': 443,
            'uuid': 'c001c5ae-75d9-4699-8fbb-5e168c3549ef',
            'tls': {
                'enabled': True,
                'server_name': 'jp1-lx.7770006.xyz',
                'utls': {'enabled': True, 'fingerprint': 'safari'},
            },
            'transport': {
                'type': 'ws',
                'path': '/liangxin/data/jp',
                'headers': {'Host': 'jp1-lx.7770006.xyz'},
            },
        })

    def test_vless_reality_tcp(self):
        node = nodesource.parse_share_link(LINK_VLESS_REALITY)
        self.assertTrue(node['tls'])
        self.assertTrue(node['reality'])
        self.assertEqual(node['transport'], 'tcp')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound'], {
            'type': 'vless',
            'server': 'aws-link1.lxyun.xyz',
            'server_port': 443,
            'uuid': 'c001c5ae-75d9-4699-8fbb-5e168c3549ef',
            # reality+tcp 缺了 flow 服务端直接断流，必须原样带上。
            'flow': 'xtls-rprx-vision',
            'tls': {
                'enabled': True,
                'server_name': 'fastcdn.hoyoverse.com',
                'utls': {'enabled': True, 'fingerprint': 'safari'},
                'reality': {
                    'enabled': True,
                    'public_key': 'TF960L2RQcljFhnd6GKHRO82TGpefFLT25BY-KSuwxA',
                    'short_id': 'c8660f6e',
                },
            },
        })
        # tcp 形态不加 transport（加了就成了 ws）。
        self.assertNotIn('transport', node['outbound'])

    def test_hysteria2(self):
        node = nodesource.parse_share_link(LINK_HYSTERIA2)
        self.assertEqual(node['protocol'], 'hysteria2')
        self.assertEqual(node['region'], 'SG')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound'], {
            'type': 'hysteria2',
            'server': 'aws-linkhy1.lxyun.xyz',
            'server_port': 443,
            'password': 'c001c5ae-75d9-4699-8fbb-5e168c3549ef',
            'tls': {'enabled': True, 'server_name': 'download-porter.hoyoverse.com'},
        })
        # hysteria2 不走 uTLS：带了反而握手失败。
        self.assertNotIn('utls', node['outbound']['tls'])
        # insecure=0 不该变成 insecure:true。
        self.assertNotIn('insecure', node['outbound']['tls'])

    def test_vmess(self):
        node = nodesource.parse_share_link(LINK_VMESS)
        self.assertEqual(node['protocol'], 'vmess')
        self.assertEqual(node['remark'], '🇸🇬新加坡01|CTCU|0.5x')
        self.assertEqual(node['region'], 'SG')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound'], {
            'type': 'vmess',
            'server': 'sg1.example.com',
            'server_port': 443,
            'uuid': 'b831381d-6324-4d53-ad4f-8cda48b30811',
            'security': 'auto',
            'alter_id': 0,
            'tls': {
                'enabled': True,
                'server_name': 'sg1.example.com',
                'utls': {'enabled': True, 'fingerprint': 'chrome'},
            },
            'transport': {
                'type': 'ws', 'path': '/ray',
                'headers': {'Host': 'sg1.example.com'},
            },
        })

    def test_trojan(self):
        node = nodesource.parse_share_link(LINK_TROJAN)
        self.assertEqual(node['protocol'], 'trojan')
        self.assertEqual(node['region'], 'HK')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound'], {
            'type': 'trojan',
            'server': 'tj.example.com',
            'server_port': 443,
            'password': 'tj-pass',
            'tls': {
                'enabled': True,
                'server_name': 'tj.example.com',
                'utls': {'enabled': True, 'fingerprint': 'chrome'},
            },
            'transport': {
                'type': 'ws', 'path': '/tj',
                'headers': {'Host': 'tj.example.com'},
            },
        })

    def test_ss_sip002(self):
        node = nodesource.parse_share_link(LINK_SS_SIP002)
        self.assertEqual(node['protocol'], 'ss')
        self.assertEqual(node['region'], 'SG')
        self.assertTrue(node['usable'])
        # sing-box 里 shadowsocks 的类型名是 shadowsocks，不是 ss。
        self.assertEqual(node['outbound'], {
            'type': 'shadowsocks',
            'server': 'ss1.example.com',
            'server_port': 8388,
            'method': 'aes-256-gcm',
            'password': 'secret',
        })

    def test_ss_legacy_base64(self):
        node = nodesource.parse_share_link(LINK_SS_LEGACY)
        self.assertEqual(node['protocol'], 'ss')
        self.assertEqual(node['server'], 'ss2.example.com')
        self.assertEqual(node['port'], 8443)
        self.assertEqual(node['outbound']['method'], 'chacha20-ietf-poly1305')
        self.assertEqual(node['outbound']['password'], 'pass')

    def test_outbound_never_has_tag_or_detour(self):
        """`tag` / `detour` 是调用方的事，源侧带了就会指向不存在的 outbound。"""
        for link in (LINK_VLESS_WS, LINK_VLESS_REALITY, LINK_HYSTERIA2,
                     LINK_VMESS, LINK_TROJAN, LINK_SS_SIP002):
            outbound = nodesource.parse_share_link(link)['outbound']
            self.assertNotIn('tag', outbound, link)
            self.assertNotIn('detour', outbound, link)

    def test_unsupported_protocol_is_usable_false(self):
        node = nodesource.parse_share_link(
            'tuic://uuid:pass@tu.example.com:443?sni=tu.example.com#🇭🇰香港tuic')
        self.assertEqual(node['protocol'], 'tuic')
        self.assertFalse(node['usable'])
        self.assertEqual(node['reason'], '协议暂不支持')
        self.assertEqual(node['outbound'], {})

    def test_missing_field_is_usable_false(self):
        # hysteria2 没有 sni：服务端要 SNI 且证书要能验，属于硬缺字段。
        node = nodesource.parse_share_link('hysteria2://pass@hy.example.com:443#无sni')
        self.assertFalse(node['usable'])
        self.assertIn('sni', node['reason'])
        # vless 没有 uuid。
        node = nodesource.parse_share_link('vless://@x.example.com:443?security=tls#无uuid')
        self.assertFalse(node['usable'])
        self.assertIn('uuid', node['reason'])

    def test_garbage_returns_none(self):
        for text in ('', '   ', '剩余流量：995.14 GB', '随便一段说明文字', '#注释'):
            self.assertIsNone(nodesource.parse_share_link(text), text)

    def test_announcement_remark_on_real_link_dropped(self):
        """公告型信息行：链接是真的、`#` 备注却是公告 → 整条丢弃。

        实测两个机场都把公告写进**第一条 vless 链接的片段**，而链接本身指向的正是
        `jp1` 那台真节点（host/path 与真正的 `🇯🇵日本高速01` 一字不差）。漏掉它会在
        apply 时与真节点撞 host/path，按不同 id 生成两条重复线路，其中一条名字还叫
        「剩余流量：63.05 GB」。所以不能只测「整行不是链接」那一种信息行。
        """
        announcement = (LINK_VLESS_WS.split('#')[0]
                        + '#' + quote('剩余流量：63.05 GB'))
        self.assertIsNone(nodesource.parse_share_link(announcement))
        # 同一个链接换成正常备注就照常产出：丢的是备注，不是链接。
        self.assertEqual(nodesource.parse_share_link(LINK_VLESS_WS)['remark'],
                         '🇯🇵日本高速01')

    def test_every_info_keyword_as_remark_dropped(self):
        """备注里的六个关键词都要挡，且与「整行信息行」用同一套集合。"""
        body = LINK_VLESS_WS.split('#')[0]
        for word in ('剩余流量', '到期', '重置', '套餐', '官网', '订阅'):
            link = body + '#' + quote(f'{word}：2027-04-01')
            self.assertIsNone(nodesource.parse_share_link(link), word)


# ── 订阅解码与信息行过滤 ─────────────────────────────────
class TestLoadSub(unittest.TestCase):
    def _load(self, payload: bytes, name: str = '测试机场'):
        with mock.patch.object(nodesource.urllib.request, 'urlopen',
                               _fake_urlopen(payload)):
            return nodesource.load_sub(name, 'https://example.com/api?token=abc')

    def test_base64_subscription(self):
        nodes, error = self._load(
            _sub_body(LINK_VLESS_WS, LINK_VLESS_REALITY, LINK_HYSTERIA2, LINK_VMESS))
        self.assertEqual(error, '')
        self.assertEqual(len(nodes), 4)
        self.assertEqual([node['protocol'] for node in nodes],
                         ['vless', 'vless', 'hysteria2', 'vmess'])
        self.assertEqual({node['source'] for node in nodes}, {'sub'})
        self.assertEqual({node['source_name'] for node in nodes}, {'测试机场'})
        for node in nodes:
            self.assertTrue(node['id'].startswith('sub:测试机场:'))

    def test_plaintext_subscription_tolerated(self):
        """内容不是 base64（直接是明文链接）也要认。"""
        nodes, error = self._load(
            '\n'.join([LINK_VLESS_WS, LINK_TROJAN]).encode())
        self.assertEqual(error, '')
        self.assertEqual([node['protocol'] for node in nodes], ['vless', 'trojan'])

    def test_info_lines_dropped(self):
        nodes, error = self._load(
            _sub_body(*INFO_LINES, LINK_VLESS_WS, LINK_SS_SIP002))
        self.assertEqual(error, '')
        self.assertEqual(len(nodes), 2)
        remarks = ' '.join(node['remark'] for node in nodes)
        for word in ('剩余流量', '到期', '重置', '套餐', '官网', '订阅'):
            self.assertNotIn(word, remarks)

    def test_announcement_link_dropped_without_problem(self):
        """真链接 + 公告备注：在 `load_sub` 这一层也不进表，且**不报 problem**
        （公告是正常现象，不是故障——报了会让面板每次刷新都挂一条红字）。"""
        announcement = (LINK_VLESS_WS.split('#')[0]
                        + '#' + quote('剩余流量：63.05 GB'))
        nodes, error = self._load(
            _sub_body(announcement, LINK_VLESS_WS, LINK_VLESS_REALITY))
        self.assertEqual(error, '')
        self.assertEqual(len(nodes), 2)
        self.assertEqual([node['remark'] for node in nodes],
                         ['🇯🇵日本高速01', '🇯🇵日本东京01'])
        # 公告那条与真节点同 uuid/host/path：留下来只有两种下场——要么按同 id 把
        # 真节点顶掉（备注变成公告），要么（机场换了 uuid 时）生成一条重复线路。
        # 两种都错，所以必须在解析阶段就丢干净。
        self.assertEqual(len({node['id'] for node in nodes}), 2)

    def test_empty_payload(self):
        nodes, error = self._load(b'')
        self.assertEqual(nodes, [])
        self.assertIn('空', error)

    def test_unrecognizable_payload(self):
        nodes, error = self._load(b'SSlwqSBpcyBub3QgYSBzdWJzY3JpcHQ=')
        self.assertEqual(nodes, [])
        self.assertIn('没有可识别的节点', error)

    def test_fetch_failure_reported(self):
        with mock.patch.object(nodesource.urllib.request, 'urlopen',
                               side_effect=OSError('timed out')):
            nodes, error = nodesource.load_sub('测试机场', 'https://example.com/x')
        self.assertEqual(nodes, [])
        self.assertIn('订阅拉取失败', error)
        self.assertIn('OSError', error)

    def test_empty_url(self):
        nodes, error = nodesource.load_sub('测试机场', '')
        self.assertEqual(nodes, [])
        self.assertIn('为空', error)


# ── 区域判定 ─────────────────────────────────────────────
class TestRegionOf(unittest.TestCase):
    def test_flag(self):
        self.assertEqual(nodesource.region_of('🇯🇵日本东京01-0.1倍'), 'JP')
        self.assertEqual(nodesource.region_of('🇸🇬新加坡01'), 'SG')
        self.assertEqual(nodesource.region_of('🇭🇰香港01'), 'HK')

    def test_keyword(self):
        self.assertEqual(nodesource.region_of('日本大阪-优化'), 'JP')
        self.assertEqual(nodesource.region_of('狮城 02'), 'SG')
        self.assertEqual(nodesource.region_of('香港中转'), 'HK')
        self.assertEqual(nodesource.region_of('Tokyo Premium'), 'JP')

    def test_unknown(self):
        self.assertEqual(nodesource.region_of('🇺🇸美国01'), '')
        self.assertEqual(nodesource.region_of(''), '')

    def test_server_fallback(self):
        """备注没线索时才看域名（`jp1-lx.…` 这类命名很常见）。"""
        self.assertEqual(nodesource.region_of('节点01', 'jp1-lx.example.com'), 'JP')
        # 备注有国旗时以国旗为准，不被域名带偏。
        self.assertEqual(nodesource.region_of('🇭🇰香港01', 'jp1-lx.example.com'), 'HK')


# ── 脱敏与凭据保留 ───────────────────────────────────────
class TestMaskUrl(unittest.TestCase):
    def test_mask_query_values(self):
        url = 'https://liangxin.xyz/api/v1/liangxin?OwO=cf47efe925438fc497e5a44830e44eb3'
        self.assertEqual(nodesource.mask_url(url),
                         'https://liangxin.xyz/api/v1/liangxin?OwO=***')

    def test_mask_keeps_keys_and_path(self):
        masked = nodesource.mask_url('https://a.example.com/api/v1/pq?token=abc&id=7')
        self.assertEqual(masked, 'https://a.example.com/api/v1/pq?token=***&id=***')

    def test_no_query_untouched(self):
        self.assertEqual(nodesource.mask_url('https://a.example.com/api'),
                         'https://a.example.com/api')

    def test_mask_path_segment_token(self):
        """xboard 面板把订阅 token 放在**路径末段**，查询参数里什么都没有。"""
        url = ('https://dash.xn--cp3a08l.com/api/v1/pq/'
               '61723791a413806fc152016f62d03d72')
        self.assertEqual(nodesource.mask_url(url),
                         'https://dash.xn--cp3a08l.com/api/v1/pq/***')

    def test_mask_keeps_short_path_segment(self):
        """正常路径段不能被误伤（`liangxin` 8 位 < 16）。"""
        self.assertEqual(nodesource.mask_url('https://liangxin.xyz/api/v1/liangxin'),
                         'https://liangxin.xyz/api/v1/liangxin')
        # 主机名与中间段一律不动。
        self.assertEqual(nodesource.mask_url('https://liangxin.xyz/api/v1/pq'),
                         'https://liangxin.xyz/api/v1/pq')

    def test_mask_query_and_path_together(self):
        url = ('https://dash.example.com/api/v1/pq/61723791a413806fc152016f62d03d72'
               '?token=abc123')
        self.assertEqual(nodesource.mask_url(url),
                         'https://dash.example.com/api/v1/pq/***?token=***')

    def test_mask_idempotent(self):
        url = ('https://dash.xn--cp3a08l.com/api/v1/pq/'
               '61723791a413806fc152016f62d03d72?token=abc')
        once = nodesource.mask_url(url)
        self.assertEqual(nodesource.mask_url(once), once)

    def test_empty(self):
        self.assertEqual(nodesource.mask_url(''), '')


class TestKeepSecret(unittest.TestCase):
    def test_restores_from_old(self):
        old = 'https://liangxin.xyz/api/v1/liangxin?OwO=realsecret'
        new = 'https://liangxin.xyz/api/v1/liangxin?OwO=***'
        self.assertEqual(nodesource.keep_secret(old, new),
                         'https://liangxin.xyz/api/v1/liangxin?OwO=realsecret')

    def test_host_change_keeps_secret(self):
        """用户只改域名/路径时，凭据不该被迫重新粘贴。"""
        old = 'https://old.example.com/api?OwO=realsecret'
        new = 'https://new.example.com/api/v1?OwO=***'
        self.assertEqual(nodesource.keep_secret(old, new),
                         'https://new.example.com/api/v1?OwO=realsecret')

    def test_plain_new_returned_as_is(self):
        self.assertEqual(nodesource.keep_secret('https://a/x?t=1', 'https://a/x?t=2'),
                         'https://a/x?t=2')

    def test_unknown_param_dropped(self):
        """旧值里没有同名参数：宁可删掉也不能把 *** 落库（那是假凭据）。"""
        kept = nodesource.keep_secret('https://a/x?t=1', 'https://a/x?t=***&z=***')
        self.assertEqual(kept, 'https://a/x?t=1')

    def test_restores_path_secret(self):
        """路径末段被脱敏成 `***`：必须用旧值那段填回，否则点一次「保存」就存坏。"""
        old = ('https://dash.xn--cp3a08l.com/api/v1/pq/'
               '61723791a413806fc152016f62d03d72')
        new = 'https://dash.xn--cp3a08l.com/api/v1/pq/***'
        self.assertEqual(nodesource.keep_secret(old, new), old)

    def test_restores_query_and_path_together(self):
        old = ('https://dash.example.com/api/v1/pq/61723791a413806fc152016f62d03d72'
               '?token=realsecret')
        new = 'https://dash.example.com/api/v1/pq/***?token=***'
        self.assertEqual(nodesource.keep_secret(old, new), old)

    def test_path_secret_dropped_when_unknown(self):
        """旧值末段不是凭据形状：删掉那一段，别把 `***` 落库。"""
        kept = nodesource.keep_secret('https://a.example.com/api/v1/pq',
                                      'https://a.example.com/api/v1/pq/***')
        self.assertEqual(kept, 'https://a.example.com/api/v1/pq')

    def test_old_already_masked_is_never_downgraded(self):
        """旧值本身已经是脱敏串（历史坏数据）时，宁可原样保住，不许再削一刀。

        这条是事故回放：先前「填不回来就删掉」的写法把
        `…/api/v1/liangxin?OwO=<token>` 存成了 `…/api/v1/liangxin`，
        凭据一丢掉，之后怎么保存都填不回来，源从此一条节点都拉不到。
        """
        old = 'https://a.example.com/api/v1/pq/***'
        kept = nodesource.keep_secret(old, 'https://a.example.com/api/v1/pq/***')
        self.assertEqual(kept, old)
        self.assertIn('***', kept)          # 至少结构还在，人工粘贴新地址即可

    def test_first_time_entry_still_saves(self):
        """旧值是空（第一次填地址）时没有可保的东西，按模板落库。"""
        self.assertEqual(
            nodesource.keep_secret('', 'https://a.example.com/api?OwO=***'),
            'https://a.example.com/api')

    def test_mask_keep_roundtrip(self):
        """两条实测订阅：`mask_url` 之后 `keep_secret` 必须原样还原。"""
        for url in ('https://liangxin.xyz/api/v1/liangxin'
                    '?OwO=cf47efe925438fc497e5a44830e44eb3',
                    'https://dash.xn--cp3a08l.com/api/v1/pq/'
                    '61723791a413806fc152016f62d03d72'):
            masked = nodesource.mask_url(url)
            self.assertNotIn('cf47efe925438fc497e5a44830e44eb3', masked)
            self.assertNotIn('61723791a413806fc152016f62d03d72', masked)
            self.assertEqual(nodesource.keep_secret(url, masked), url)


# ── v2rayN 节点库 ────────────────────────────────────────
class TestLoadDb(unittest.TestCase):
    def test_missing_file(self):
        target = Path(tempfile.gettempdir()) / 'nodesource-no-such-guiNDB.db'
        nodes, error = nodesource.load_db(target)
        self.assertEqual(nodes, [])
        self.assertIn('节点库不存在', error)
        self.assertIn(str(target), error)

    def test_empty_path(self):
        nodes, error = nodesource.load_db(Path(''))
        self.assertEqual(nodes, [])
        self.assertIn('路径为空', error)

    def test_profile_row_to_outbound(self):
        node = nodesource._node_from_profile(_profile())
        self.assertEqual(node['protocol'], 'vless')
        self.assertEqual(node['server'], 'cfyes.7770006.xyz')
        self.assertEqual(node['port'], 443)
        self.assertEqual(node['region'], 'JP')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound']['uuid'],
                         'c001c5ae-75d9-4699-8fbb-5e168c3549ef')
        self.assertEqual(node['outbound']['transport']['path'], '/liangxin')

    def test_profile_reality_row(self):
        node = nodesource._node_from_profile(_profile(
            Network='tcp', StreamSecurity='reality', Flow='xtls-rprx-vision',
            PublicKey='TF960L2RQcljFhnd6GKHRO82TGpefFLT25BY-KSuwxA',
            ShortId='c8660f6e', Sni='fastcdn.hoyoverse.com', Path=''))
        self.assertTrue(node['reality'])
        self.assertEqual(node['outbound']['flow'], 'xtls-rprx-vision')
        self.assertEqual(node['outbound']['tls']['reality']['short_id'], 'c8660f6e')

    def test_profile_hysteria2_row(self):
        """ConfigType=7 是 hysteria2（用同目录 binConfigs 里 v2rayN 自己生成的
        xray 配置反证出来的：`protocol: hysteria` + `version: 2`）。"""
        node = nodesource._node_from_profile(_profile(
            ConfigType=7, Network='', StreamSecurity='', Sni='www.apple.com',
            Ports='35000-39000', Path='', RequestHost='', Flow=''))
        self.assertEqual(node['protocol'], 'hysteria2')
        self.assertTrue(node['usable'])
        self.assertEqual(node['outbound']['type'], 'hysteria2')
        self.assertEqual(node['outbound']['tls']['server_name'], 'www.apple.com')

    def test_profile_info_row_dropped(self):
        for remark in ('剩余流量：995.14 GB', '套餐到期：长期有效'):
            self.assertIsNone(nodesource._node_from_profile(_profile(Remarks=remark)))

    def test_profile_unknown_config_type(self):
        node = nodesource._node_from_profile(_profile(ConfigType=4))
        self.assertFalse(node['usable'])
        self.assertIn('configType=4', node['reason'])

    def test_profile_unsupported_protocol(self):
        node = nodesource._node_from_profile(_profile(ConfigType=8))
        self.assertEqual(node['protocol'], 'tuic')
        self.assertFalse(node['usable'])
        self.assertEqual(node['reason'], '协议暂不支持')

    def test_profile_missing_field(self):
        node = nodesource._node_from_profile(_profile(Id=''))
        self.assertFalse(node['usable'])
        self.assertIn('uuid', node['reason'])


# ── 合并、统计与缓存 ─────────────────────────────────────
class TestLoadNodes(unittest.TestCase):
    def setUp(self):
        nodesource._MEM_CACHE = None          # 每个用例都从「没有缓存」开始
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(config, 'NODESCAN_DIR', Path(self._tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        # `load_nodes` 会把「上次拉取/上次错误」写回设置（真库）。这里换成记录器，
        # 用例断言它收到什么，同时不把 `data/manager.db` 写脏。
        self.fetched: list[tuple[dict, dict]] = []
        self.counts_ledger: list[dict] = []

        def record(at, err, counts=None):
            self.fetched.append((at, err))
            self.counts_ledger.append(dict(counts or {}))

        recorder = mock.patch.object(nodesource, '_record_fetch', record)
        recorder.start()
        self.addCleanup(recorder.stop)

    def _settings(self, *, subs=None, db_enabled=False, db_path=''):
        return {
            'subs': subs if subs is not None else [
                {'name': '良心云', 'url': 'https://a.example.com/api?OwO=1',
                 'enabled': True},
                {'name': '停用的', 'url': 'https://off.example.com/api', 'enabled': False},
            ],
            'db_path': db_path, 'db_enabled': db_enabled, 'regions': ['JP', 'SG', 'HK'],
            'front_port': 10808, 'singbox_exe': '', 'concurrency': 1, 'timeout': 8,
        }

    def test_counts_and_fields(self):
        nodes = [_node('sub:良心云:1', 'JP'), _node('sub:良心云:2', 'JP'),
                 _node('sub:良心云:3', 'SG'), _node('sub:良心云:4', 'HK'),
                 _node('sub:良心云:5', '')]
        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', lambda *a, **k: (nodes, '')):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['counts'],
                         {'total': 5, 'JP': 2, 'SG': 1, 'HK': 1, 'other': 1})
        self.assertEqual(payload['problems'], [])
        # 对外结构只留 4.1 的 14 个字段。
        for node in payload['nodes']:
            self.assertEqual(set(node), set(nodesource.NODE_FIELDS))

    def test_disabled_sub_not_loaded(self):
        calls: list[str] = []

        def fake_load_sub(name, url, timeout=15.0):
            calls.append(name)
            return [_node(f'sub:{name}:1', 'JP')], ''

        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(calls, ['良心云'])
        self.assertEqual(payload['counts']['total'], 1)

    def test_problems_carry_source_name(self):
        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [], '订阅拉取失败：URLError: timeout'
            return [], ''

        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['nodes'], [])
        self.assertEqual(payload['problems'],
                         ['良心云：订阅拉取失败：URLError: timeout'])

    def test_problems_from_db(self):
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True}]
        with mock.patch.object(
                nodesource, 'settings',
                lambda: self._settings(subs=subs, db_enabled=True,
                                       db_path='D:/v2rayN/guiConfigs/guiNDB.db')), \
                mock.patch.object(nodesource, 'load_sub',
                                  lambda *a, **k: ([_node('sub:良心云:1', 'JP')], '')), \
                mock.patch.object(nodesource, 'load_db',
                                  lambda path: ([], '节点库不存在：D:/v2rayN/guiConfigs/guiNDB.db')):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['counts']['total'], 1)
        self.assertEqual(payload['problems'],
                         ['v2rayN：节点库不存在：D:/v2rayN/guiConfigs/guiNDB.db'])

    def test_db_enabled_without_path_reports(self):
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True}]
        with mock.patch.object(
                nodesource, 'settings',
                lambda: self._settings(subs=subs, db_enabled=True)), \
                mock.patch.object(nodesource, 'load_sub', lambda *a, **k: ([], '')), \
                mock.patch.object(nodesource, 'find_v2rayn_db', lambda: None):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(len(payload['problems']), 1)
        self.assertIn('v2rayN', payload['problems'][0])
        self.assertIn('guiNDB.db', payload['problems'][0])

    def test_db_disabled_not_loaded(self):
        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub',
                                  lambda *a, **k: ([_node('sub:良心云:1', 'JP')], '')), \
                mock.patch.object(nodesource, 'load_db',
                                  side_effect=AssertionError('不该调用')):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['counts']['total'], 1)

    def test_duplicate_ids_merged(self):
        """同一条节点既在订阅里又在库里是常态（库本来就是订阅的缓存）。"""
        def fake_load_sub(name, url, timeout=15.0):
            return [_node('sub:良心云:1', 'JP')], ''

        with mock.patch.object(
                nodesource, 'settings',
                lambda: self._settings(subs=[{'name': '良心云', 'url': 'https://a/x',
                                              'enabled': True}],
                                       db_enabled=True,
                                       db_path='D:/v2rayN/guiConfigs/guiNDB.db')), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub), \
                mock.patch.object(nodesource, 'load_db',
                                  lambda path: ([_node('sub:良心云:1', 'JP')], '')):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['counts']['total'], 1)

    def test_cache_used_unless_refresh(self):
        calls: list[int] = []

        def fake_load_sub(name, url, timeout=15.0):
            calls.append(1)
            return [_node('sub:良心云:1', 'JP')], ''

        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            first = nodesource.load_nodes(refresh=True)
            self.assertEqual(len(calls), 1)
            second = nodesource.load_nodes()          # 命中内存缓存
            self.assertEqual(len(calls), 1)
            self.assertEqual(second['counts'], first['counts'])
            nodesource.load_nodes(refresh=True)       # 强制重拉
            self.assertEqual(len(calls), 2)
        self.assertTrue((Path(self._tmp.name) / 'nodes-cache.json').is_file())


    def test_failed_source_backfills_from_stale_cache(self):
        """刷新时某源 429：它的节点用上次缓存补上，problem 里注明是缓存。"""
        good = [_node('sub:良心云:1', 'JP', source_name='良心云'),
                _node('sub:良心云:2', 'JP', source_name='良心云')]
        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', lambda *a, **k: (good, '')):
            first = nodesource.load_nodes(refresh=True)
        self.assertEqual(first['counts']['total'], 2)

        nodesource._MEM_CACHE = None          # 模拟重启后从磁盘缓存补
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]

        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [], '订阅拉取失败：HTTPError: HTTP Error 429'
            return [_node('sub:亏钱:9', 'SG', source_name='亏钱')], ''

        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)

        ids = {node['id'] for node in payload['nodes']}
        self.assertEqual(ids, {'sub:良心云:1', 'sub:良心云:2', 'sub:亏钱:9'})
        self.assertEqual(payload['counts']['total'], 3)
        self.assertEqual(len(payload['problems']), 1)
        self.assertIn('HTTP Error 429', payload['problems'][0])
        self.assertIn('已用上次缓存的 2 条', payload['problems'][0])

    def test_backfill_does_not_duplicate_new_nodes(self):
        """补回来的节点若这次也拉到了（同 id），不能被塞进第二份。"""
        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub',
                                  lambda *a, **k: ([_node('sub:良心云:1', 'JP',
                                                          source_name='良心云')], '')):
            nodesource.load_nodes(refresh=True)
        nodesource._MEM_CACHE = None

        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]

        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [_node('sub:良心云:1', 'JP', source_name='良心云')], 'HTTPError: 429'
            return [], ''

        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['counts']['total'], 1)

    def test_no_backfill_without_cache(self):
        """没有缓存就老实报空，不假装成功。"""
        def fake_load_sub(name, url, timeout=15.0):
            return [], 'HTTPError: HTTP Error 429'

        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True}]
        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)
        self.assertEqual(payload['nodes'], [])
        self.assertEqual(payload['problems'],
                         ['良心云：HTTPError: HTTP Error 429'])

    def test_failed_source_skipped_within_cooldown(self):
        """源刚失败过（Cloudflare 1015）→ 冷却期内不再去打，节点从缓存补。"""
        calls: list[str] = []
        now = int(time.time())
        settings = self._settings()
        settings['fetched_at'] = {'良心云': now - 5}
        settings['errors'] = {'良心云': '订阅拉取失败：HTTPError: HTTP Error 429'}

        def fake_load_sub(name, url, timeout=15.0):
            calls.append(name)
            return [_node(f'sub:{name}:1', 'JP', source_name=name)], ''

        with mock.patch.object(nodesource, 'settings', lambda: settings), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)

        self.assertEqual(calls, [])                       # 一次都没打
        self.assertIn('良心云：', payload['problems'][0])   # 但成因照旧挂着
        self.assertIn('秒内不重试', payload['problems'][0])

    def test_cooldown_expires(self):
        """冷却过了就该照常重拉。"""
        calls: list[str] = []
        now = int(time.time())
        settings = self._settings()
        settings['fetched_at'] = {'良心云': now - nodesource.RETRY_COOLDOWN - 5}
        settings['errors'] = {'良心云': '订阅拉取失败：HTTPError: HTTP Error 429'}

        def fake_load_sub(name, url, timeout=15.0):
            calls.append(name)
            return [_node(f'sub:{name}:1', 'JP', source_name=name)], ''

        with mock.patch.object(nodesource, 'settings', lambda: settings), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)

        self.assertEqual(calls, ['良心云'])
        self.assertEqual(payload['problems'], [])

    def test_stale_cache_reader_ignores_ttl(self):
        payload = {'nodes': [_node('sub:良心云:1', 'JP')],
                   'counts': {'total': 1}, 'problems': []}
        target = Path(self._tmp.name) / 'nodes-cache.json'
        target.write_text(json.dumps({'at': 1, 'payload': payload}), encoding='utf-8')
        nodesource._MEM_CACHE = None
        self.assertIsNone(nodesource._read_cache())        # TTL 已过
        self.assertEqual(nodesource._read_cache_stale()['nodes'][0]['id'],
                         'sub:良心云:1')

    # ── 缓存落盘的两条硬约束（现场事故：整个列表被写成空）────
    def test_empty_result_never_overwrites_cache(self):
        """一条都没拿到时**不许**落盘：否则面板会连着 5 分钟显示「共 0 条」。"""
        target = Path(self._tmp.name) / 'nodes-cache.json'
        target.write_text(json.dumps({'at': int(time.time()), 'payload': {
            'nodes': [_node('sub:良心云:1', 'JP', source_name='良心云')],
            'counts': {'total': 1}, 'problems': []}}), encoding='utf-8')
        nodesource._MEM_CACHE = None

        def fake_load_sub(name, url, timeout=15.0):
            return [], 'HTTPError: HTTP Error 429'

        with mock.patch.object(nodesource, 'settings', lambda: self._settings()), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)

        # 这次的结果为空，但缓存里那份还在（下次刷新仍能从 stale 补回来）
        self.assertEqual(payload['counts']['total'], 1)      # 只有良心的 1 条
        stale = nodesource._read_cache_stale()
        self.assertEqual([n['id'] for n in stale['nodes']], ['sub:良心云:1'])

    def test_partial_failure_still_writes_full_snapshot(self):
        """一个源失败、但它在 merged 里仍有货（缓存补回）→ 这份清单是完整的，可以落盘。"""
        target = Path(self._tmp.name) / 'nodes-cache.json'
        target.write_text(json.dumps({'at': int(time.time()), 'payload': {
            'nodes': [_node('sub:良心云:1', 'JP', source_name='良心云')],
            'counts': {'total': 1}, 'problems': []}}), encoding='utf-8')
        nodesource._MEM_CACHE = None
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]

        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [], 'HTTPError: HTTP Error 429'
            return [_node('sub:亏钱:9', 'SG', source_name='亏钱')], ''

        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            nodesource.load_nodes(refresh=True)

        written = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual({n['id'] for n in written['payload']['nodes']},
                         {'sub:良心云:1', 'sub:亏钱:9'})

    def test_missing_failed_source_keeps_cache_intact(self):
        """失败的那家在 merged 里彻底缺席（缓存里也没有它）→ 不许落盘，免得把它删掉。"""
        target = Path(self._tmp.name) / 'nodes-cache.json'
        target.write_text(json.dumps({'at': int(time.time()), 'payload': {
            'nodes': [_node('sub:良心云:1', 'JP', source_name='良心云')],
            'counts': {'total': 1}, 'problems': []}}), encoding='utf-8')
        nodesource._MEM_CACHE = None
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]

        def fake_load_sub(name, url, timeout=15.0):
            return [], f'HTTPError: HTTP Error 429（{name}）'

        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            payload = nodesource.load_nodes(refresh=True)

        self.assertEqual([n['id'] for n in payload['nodes']], ['sub:良心云:1'])
        written = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual([n['id'] for n in written['payload']['nodes']], ['sub:良心云:1'])

    # ── 源卡片上的「上次拉取 / 错误」（m01539）──────────────
    def test_records_fetched_at_and_errors(self):
        """`load_nodes` 必须把「上次拉取/上次错误」交给 `_record_fetch`。

        这两个值以前只被读、从没被写，源卡片上永远是「从未拉取」。
        """
        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [_node('sub:良心云:1', 'JP', source_name='良心云')], ''
            return [], 'HTTPError: HTTP Error 429'

        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]
        before = int(time.time())
        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub):
            nodesource.load_nodes(refresh=True)
        self.assertEqual(len(self.fetched), 2)      # 第一次报时间/错误，第二次补条数
        at, err = self.fetched[0]
        self.assertEqual(set(at), {'良心云', '亏钱'})
        self.assertGreaterEqual(at['良心云'], before)
        self.assertEqual(err['良心云'], '')
        self.assertEqual(err['亏钱'], 'HTTPError: HTTP Error 429')
        # 条数账本：卡片上的「N 条」只读它
        self.assertEqual(self.counts_ledger[-1], {'良心云': 1})

    def test_records_db_fetch_even_when_missing(self):
        """库找不到也要落时间+原因，否则卡片上看不出「试过但没找到」。"""
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True}]
        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs, db_enabled=True)), \
                mock.patch.object(nodesource, 'load_sub', lambda *a, **k: ([], '')), \
                mock.patch.object(nodesource, 'find_v2rayn_db', lambda: None):
            nodesource.load_nodes(refresh=True)
        at, err = self.fetched[0]
        self.assertIn('v2rayN', at)
        self.assertIn('没有找到节点库', err['v2rayN'])

    def test_settings_keeps_fetch_tables(self):
        """`settings()` 只认 `_defaults()` 里的键 —— 表不在其中就会被吃掉。"""
        self.assertIn('fetched_at', nodesource._defaults())
        self.assertIn('errors', nodesource._defaults())
        with mock.patch.object(nodesource, '_stored',
                               lambda: {'fetched_at': {'良心云': 1790000000, '坏数据': 'x'},
                                        'errors': {'亏钱': 'HTTPError: 429'}}):
            out = nodesource.settings()
        self.assertEqual(out['fetched_at'], {'良心云': 1790000000})
        self.assertEqual(out['errors'], {'亏钱': 'HTTPError: 429'})

    def test_cache_filtered_by_enabled_source(self):
        """缓存里仍留着已关掉的源 → 出口要按 `source_name` 筛掉。"""
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': False}]
        payload = {'nodes': [_node('sub:良心云:1', 'JP', source_name='良心云'),
                             _node('sub:亏钱:2', 'SG', source_name='亏钱')],
                   'counts': {'total': 2, 'JP': 1, 'SG': 1, 'HK': 0, 'other': 0},
                   'problems': ['亏钱：HTTPError: HTTP Error 429']}
        target = Path(self._tmp.name) / 'nodes-cache.json'
        target.write_text(json.dumps({'at': int(time.time()), 'payload': payload}),
                          encoding='utf-8')
        nodesource._MEM_CACHE = None
        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)):
            out = nodesource.load_nodes(refresh=False)
        self.assertEqual([node['id'] for node in out['nodes']], ['sub:良心云:1'])
        self.assertEqual(out['counts'],
                         {'total': 1, 'JP': 1, 'SG': 0, 'HK': 0, 'other': 0})
        self.assertEqual(out['problems'], [])

    def test_partial_failure_does_not_poison_cache(self):
        """一个源失败 + 另一个成功 → **不写缓存**，别把半份清单存下来。

        现场：订阅两家都被 429，db 源开着且成功，旧代码把「只有 db 的 107 条」
        写进了缓存 —— 接下来 5 分钟两张订阅卡片的条数都是 0，看着像节点全丢了。
        """
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True},
                {'name': '亏钱', 'url': 'https://b.example.com/api', 'enabled': True}]

        def fake_load_sub(name, url, timeout=15.0):
            if name == '良心云':
                return [_node(f'sub:{name}:1', 'JP', source_name=name)], ''
            return [], 'HTTPError: HTTP Error 429'

        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs, db_enabled=True)), \
                mock.patch.object(nodesource, 'load_sub', fake_load_sub), \
                mock.patch.object(nodesource, 'load_db',
                                  lambda path: ([_node('db:1', 'SG', source_name='v2rayN')], '')):
            nodesource.load_nodes(refresh=True)
        self.assertFalse((Path(self._tmp.name) / 'nodes-cache.json').exists())

    def test_success_writes_cache(self):
        """全部源成功 → 照常写缓存（别因为修上面的问题把缓存也关掉了）。"""
        subs = [{'name': '良心云', 'url': 'https://a.example.com/api', 'enabled': True}]
        with mock.patch.object(nodesource, 'settings',
                               lambda: self._settings(subs=subs)), \
                mock.patch.object(nodesource, 'load_sub',
                                  lambda *a, **k: ([_node('sub:良心云:1', 'JP',
                                                          source_name='良心云')], '')):
            nodesource.load_nodes(refresh=True)
        cached = json.loads((Path(self._tmp.name) / 'nodes-cache.json').read_text(encoding='utf-8'))
        self.assertEqual(len(cached['payload']['nodes']), 1)


if __name__ == '__main__':
    unittest.main()
