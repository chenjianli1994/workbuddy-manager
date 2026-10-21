"""「节点探测面板」前端落地的静态守卫。

和 test_web_i18n.py 同一路数：不跑浏览器、不评判译文质量，只锁**机械可查**的
几件事，让面板被删掉/改名/键漏翻时在构建前就红：

1. `NodeScanPanel.tsx` 存在，且导出了 `NodeScanPanel`；
2. `api.ts` 里真有 `nodeApi`，且 8 个方法名一个不少（后端契约见
   docs/节点探测与线路生成.md 第 6 节）；
3. `ProxyPanel.tsx` 真的挂上了 `<NodeScanPanel`（只写 import 不渲染等于没上）；
4. 5 个语言的 `nodes.*` 叶子键集完全一致（多一个少一个都算错）；
5. 英文版 `nodes.*` 的值里没有汉字（复制粘贴中文原文最常见的症状）；
6. 占位符一致、无空译文；
7. 面板源码里写死的 `t('nodes.…')` 键都在字典里——反向也查一遍，
   字典里有但面板没用到的键视为残留（`nodes` 段只有这一个面板在用）。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]
_WEB = _ROOT / 'web'
_LOCALES_DIR = _WEB / 'lib' / 'i18n' / 'locales'
_SETTINGS_DIR = _WEB / 'components' / 'common' / 'settings'

_SOURCE = 'zh-CN'
_LOCALES = ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']

_PLACEHOLDER = re.compile(r'\{(\w+)\}')
_HAN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]')

# t('nodes.a.b') / t("nodes.a.b")：只认写死的字符串键。
_T_CALL_KEY = re.compile(r"""(?<![\w.$])t\(\s*['"](nodes\.[A-Za-z0-9_.]+)['"]""")

# 契约里的 8 个方法（顺序无所谓，只查存在）
_NODE_API_METHODS = [
    'sources',
    'saveSources',
    'list',
    'scan',
    'scanStatus',
    'cancel',
    'apply',
    'restartTunnel',
]


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8')


def _load(locale: str) -> dict:
    return json.loads(_read(_LOCALES_DIR / f'{locale}.json'))


def _leaf_keys(tree: dict, prefix: str = '') -> dict[str, str]:
    """递归收集叶子键 → 值。`nodes: {a: {b: 'x'}}` 记作 `nodes.a.b`。

    只认字符串叶子：`nodes` 段里若出现对象/数组，说明键集本身写错了结构，
    按叶子展开后仍会参与比对，不会静默放过。
    """
    out: dict[str, str] = {}
    for key, value in tree.items():
        full = f'{prefix}.{key}' if prefix else key
        if isinstance(value, dict):
            out.update(_leaf_keys(value, full))
        elif isinstance(value, str):
            out[full] = value
        else:
            # 非字符串叶子（数组/数字）也记一笔，值留空，让键集比对照常发现差异
            out[full] = ''
    return out


class NodeScanPanelFilesTest(unittest.TestCase):
    """文件存在性与组件导出。"""

    def test_panel_file_exists(self):
        path = _SETTINGS_DIR / 'NodeScanPanel.tsx'
        self.assertTrue(path.is_file(), f'缺少 {path}')
        self.assertGreater(path.stat().st_size, 2000, 'NodeScanPanel.tsx 小得不像实现')

    def test_panel_exports_component(self):
        src = _read(_SETTINGS_DIR / 'NodeScanPanel.tsx')
        self.assertIn(
            'export function NodeScanPanel', src,
            'NodeScanPanel.tsx 必须导出 `export function NodeScanPanel`（ProxyPanel 按名字引它）',
        )

    def test_panel_mounted_in_proxy_panel(self):
        src = _read(_SETTINGS_DIR / 'ProxyPanel.tsx')
        self.assertIn(
            '<NodeScanPanel', src,
            'ProxyPanel.tsx 里没有 <NodeScanPanel />——只 import 不渲染等于没挂上',
        )
        # import 与渲染都要有，缺一个就是半截改动
        self.assertRegex(
            src, r"import\s*\{\s*NodeScanPanel\s*\}\s*from",
            'ProxyPanel.tsx 缺少 NodeScanPanel 的 import',
        )


class NodeApiTest(unittest.TestCase):
    """api.ts 的 nodeApi 段与后端契约对齐。"""

    def setUp(self):
        self.src = _read(_WEB / 'lib' / 'api.ts')

    def test_node_api_exists(self):
        self.assertIn('export const nodeApi', self.src, 'api.ts 里没有 `export const nodeApi`')

    def test_node_api_has_all_methods(self):
        # 从 `export const nodeApi` 到下一个顶层 `export const` 之间取方法名
        start = self.src.index('export const nodeApi')
        tail = self.src[start + len('export const nodeApi'):]
        end = tail.find('\nexport const ')
        block = tail if end < 0 else tail[:end]
        missing = [m for m in _NODE_API_METHODS if not re.search(rf'\b{m}\s*:', block)]
        self.assertEqual(missing, [], f'nodeApi 缺少方法：{missing}')

    def test_node_api_paths(self):
        """8 个端点路径写死在这里：契约（文档第 6 节）改了就该连带改测试。"""
        start = self.src.index('export const nodeApi')
        tail = self.src[start + len('export const nodeApi'):]
        end = tail.find('\nexport const ')
        block = tail if end < 0 else tail[:end]
        for path in [
            '/api/nodes/sources',
            '/api/nodes/list',
            '/api/nodes/scan',
            '/api/nodes/scan/cancel',
            '/api/nodes/apply',
            '/api/nodes/tunnel/restart',
        ]:
            self.assertIn(path, block, f'nodeApi 里没有端点 {path}')


class NodesLocaleTest(unittest.TestCase):
    """`nodes.*` 段的多语言一致性。"""

    def setUp(self):
        self.locales = {loc: _load(loc) for loc in _LOCALES}
        for loc, data in self.locales.items():
            self.assertIn('nodes', data, f'{loc}.json 缺少顶层 `nodes` 段')
            self.assertIsInstance(data['nodes'], dict, f'{loc}.json 的 `nodes` 不是对象')

    def _leaves(self, loc: str) -> dict[str, str]:
        return _leaf_keys(self.locales[loc]['nodes'], 'nodes')

    def test_leaf_key_sets_identical(self):
        base = self._leaves(_SOURCE)
        self.assertGreater(len(base), 20, 'nodes 段键太少，疑似没写全')
        for loc in _LOCALES:
            if loc == _SOURCE:
                continue
            got = self._leaves(loc)
            extra = sorted(set(got) - set(base))
            missing = sorted(set(base) - set(got))
            self.assertEqual(
                (missing, extra), ([], []),
                f'{loc} 的 nodes.* 键集与 {_SOURCE} 不一致：缺 {missing}，多 {extra}',
            )

    def test_no_empty_translation(self):
        for loc in _LOCALES:
            empty = [k for k, v in self._leaves(loc).items() if not v.strip()]
            self.assertEqual(empty, [], f'{loc} 有空的 nodes.* 译文：{empty}')

    def test_placeholders_match_source(self):
        base = self._leaves(_SOURCE)
        for loc in _LOCALES:
            if loc == _SOURCE:
                continue
            for key, value in self._leaves(loc).items():
                want = set(_PLACEHOLDER.findall(base[key]))
                got = set(_PLACEHOLDER.findall(value))
                self.assertEqual(
                    got, want,
                    f'{loc} 的 {key} 占位符不一致：源 {sorted(want)} vs 译文 {sorted(got)}',
                )

    def test_english_has_no_han(self):
        han = [k for k, v in self._leaves('en').items() if _HAN.search(v)]
        self.assertEqual(han, [], f'en.json 的 nodes.* 里有汉字（没翻译）：{han}')

    def test_panel_keys_all_exist(self):
        """面板源码里写死的 t('nodes.…') 必须都在字典里，且字典里没有死键。"""
        src = _read(_SETTINGS_DIR / 'NodeScanPanel.tsx')
        used = set(_T_CALL_KEY.findall(src))
        self.assertGreater(len(used), 20, 'NodeScanPanel.tsx 里的 nodes.* 键太少，疑似扫描失效')
        have = set(self._leaves(_SOURCE))
        missing = sorted(used - have)
        self.assertEqual(missing, [], f'面板用了但字典里没有的键：{missing}')
        unused = sorted(have - used)
        self.assertEqual(unused, [], f'字典里有但面板没用的死键：{unused}')


if __name__ == '__main__':
    unittest.main()
