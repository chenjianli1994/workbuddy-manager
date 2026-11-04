"""密钥「事后复制 / 换发」的回归测试。

背景（用户原话）：「现在密钥这个界面我无法再次复制密钥」——旧实现只把哈希写进
`api_keys`，明文在创建弹窗关掉的那一刻就永久没了，用户只能删了重建（额度、IP
白名单、绑定上游全要重配）。

这里钉三件事：
  1. 新建的密钥能原样取回明文，且**列表接口不下发**明文；
  2. 本功能之前建的老密钥（`key_plain IS NULL`）取回来是 None —— 界面据此提示
     改用「换发」，而不是让人以为按钮坏了；
  3. 换发之后旧值立刻失效（同一个 token 再也解析不出密钥）。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, keysvc  # noqa: E402


class KeyRevealTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = d / 'k.db'
        config.USERS_FILE = d / 'users.json'
        config.STATIC_DIR = d / 'no-static'
        config.USERS_FILE.write_text('{"secret": "", "users": [], "api_keys": []}', encoding='utf-8')
        db._conn = None
        db.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def _new(self, name: str = 'reveal-test') -> dict:
        return keysvc.create_key(name)

    def test_created_key_can_be_revealed(self) -> None:
        created = self._new('reveal-ok')
        token = created['key']
        self.assertTrue(token.startswith(keysvc.TOKEN_PREFIX))

        found = keysvc.reveal_key(created['id'])
        self.assertIsNotNone(found)
        self.assertEqual(found['key'], token, '取回的明文必须与创建时一字不差')
        self.assertEqual(found['prefix'], token[:12])

    def test_list_never_exposes_plaintext(self) -> None:
        """列表可以告诉前端「能复制」，但绝不能把值带出去。"""
        created = self._new('reveal-list')
        row = [k for k in keysvc.list_keys() if k['id'] == created['id']][0]
        self.assertNotIn('key', row, '列表接口不许下发明文')
        self.assertNotIn('key_plain', row)
        self.assertTrue(row['recoverable'])

    def test_legacy_key_cannot_be_revealed(self) -> None:
        """功能引入前建的密钥只有哈希 —— 取回空串，recoverable 为假。

        官方 v2.11.9 把 `key_plain` 定成 `NOT NULL DEFAULT ''`，所以「没有明文」
        是空串而不是 NULL；接口层据此回 409（不是 404，行还在）。
        """
        created = self._new('reveal-legacy')
        db.execute("UPDATE api_keys SET key_plain = '' WHERE id = ?", (created['id'],))

        found = keysvc.reveal_key(created['id'])
        self.assertIsNotNone(found, '行还在，只是没有明文')
        self.assertEqual(found['key'], '')
        row = [k for k in keysvc.list_keys() if k['id'] == created['id']][0]
        self.assertFalse(row['recoverable'])

    def test_rotate_issues_new_value_and_kills_old(self) -> None:
        created = self._new('reveal-rotate')
        old_token = created['key']
        rotated = keysvc.rotate_key(created['id'])

        self.assertIsNotNone(rotated)
        self.assertNotEqual(rotated['key'], old_token, '换发必须给一个新值')
        self.assertEqual(rotated['prefix'], rotated['key'][:12])

        # 旧值立刻失效、新值可用：鉴权走的就是 key_hash 比对。
        self.assertIsNone(keysvc.resolve(old_token), '旧值必须立刻失效')
        self.assertIsNotNone(keysvc.resolve(rotated['key']))
        # 换发不新增行（额度、白名单、绑定上游都还在原来那行上）。
        self.assertEqual(len([k for k in keysvc.list_keys() if k['id'] == created['id']]), 1)

    def test_rotate_keeps_settings(self) -> None:
        created = self._new('reveal-keep')
        keysvc.update_key(created['id'], {'name': 'reveal-keep2', 'ip_allowlist': ['10.0.0.0/8']})
        keysvc.rotate_key(created['id'])
        row = [k for k in keysvc.list_keys() if k['id'] == created['id']][0]
        self.assertEqual(row['name'], 'reveal-keep2')
        self.assertEqual(row['ip_allowlist'], ['10.0.0.0/8'])

    def test_reveal_missing_id_returns_none(self) -> None:
        self.assertIsNone(keysvc.reveal_key(999999))
        self.assertIsNone(keysvc.rotate_key(999999))


if __name__ == '__main__':
    unittest.main()