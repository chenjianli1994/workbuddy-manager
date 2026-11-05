"""账号回填的**范围**：默认分组与各分组上游互不越界。

背景（用户原话）：「本日调用没看到有记录到」—— 微信组那套独立实例（:7873）的请求
在账号页永远是 0。根因不是界面：面板只读默认实例那份 `server.out.log`，分组池的
请求行根本没被解析过，`request_logs.account` 一直是 NULL。

修好读取之后还有第二层风险：两套实例的日志是**两份文件**，同一个昵称/uid8 完全可能
同名，同模型、同一秒也可能撞上。不按上游限定范围，回填就会把 A 池的请求记到 B 池的
账号头上——错得很安静，而且会一直错下去。这里钉住的正是这层范围。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, keysvc  # noqa: E402

GROUP_UPSTREAM = 2
TS = 1793000000


class AccountLogScopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = d / 'scope.db'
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

    def setUp(self) -> None:
        # 官方 v2.11.10 引入 `request_account_matches` 做事件去重：本用例每轮重建
        # 同名行，而 SQLite 清表后 rowid 从头复用，残留的 match 记录会让
        # `NOT EXISTS(...)` 把新行误判成「已消费」—— 回填就静默地不生效。
        db.execute('DELETE FROM request_account_matches')
        db.execute('DELETE FROM request_logs')
        db.execute('DELETE FROM api_keys')

    # ---------- 工具 ----------

    def _key(self, name: str, upstream_id: int | None = None) -> int:
        created = keysvc.create_key(name=name)
        db.execute('UPDATE api_keys SET upstream_id = ? WHERE id = ?',
                   (upstream_id, created['id']))
        return int(created['id'])

    def _row(self, key_id: int | None, ts: int) -> int:
        db.execute(
            'INSERT INTO request_logs(ts, key_id, model, mapped_model, status, stream) '
            'VALUES(?, ?, ?, ?, 200, 0)',
            (ts, key_id, 'deepseek-v4.1-flash', 'deepseek-v4.1-flash'),
        )
        row = db.query_one('SELECT id FROM request_logs ORDER BY id DESC LIMIT 1')
        return int(row['id'])

    def _account_of(self, row_id: int) -> str | None:
        row = db.query_one('SELECT account FROM request_logs WHERE id = ?', (row_id,))
        return None if row is None else row['account']

    @staticmethod
    def _entries(ts: int, account: str) -> list[dict]:
        return [{'ts': ts, 'model': 'deepseek-v4.1-flash', 'account': account}]

    # ---------- 用例 ----------

    def test_group_fill_only_touches_group_keys(self) -> None:
        """分组上游的回填只能填**分组密钥**产生的行。

        默认分组那行时间戳更接近（差 1 秒），若范围写错就会先命中它——
        这正是「看起来有数、其实全错了」的形态。
        """
        default_row = self._row(self._key('默认密钥'), TS + 1)
        group_row = self._row(self._key('微信组', GROUP_UPSTREAM), TS)

        filled = db.attach_request_accounts(
            self._entries(TS, '19065030594(f948663b)'), upstream_id=GROUP_UPSTREAM)

        self.assertEqual(filled, 1)
        self.assertEqual(self._account_of(group_row), '19065030594(f948663b)')
        self.assertIsNone(self._account_of(default_row))

    def test_default_fill_leaves_group_rows_alone(self) -> None:
        """默认分组的回填不许碰分组密钥的行（即使它时间上更近）。"""
        group_row = self._row(self._key('微信组', GROUP_UPSTREAM), TS)
        default_row = self._row(self._key('默认密钥'), TS + 1)

        filled = db.attach_request_accounts(self._entries(TS, '皮娃子(c0d7e142)'))

        self.assertEqual(filled, 1)
        self.assertEqual(self._account_of(default_row), '皮娃子(c0d7e142)')
        self.assertIsNone(self._account_of(group_row))

    def test_same_second_rows_do_not_cross(self) -> None:
        """同一秒、同模型、两套池各一行：各归各的，不串号。"""
        default_row = self._row(self._key('默认密钥'), TS)
        group_row = self._row(self._key('微信组', GROUP_UPSTREAM), TS)

        db.attach_request_accounts(self._entries(TS, '分组号(abcdef12)'),
                                   upstream_id=GROUP_UPSTREAM)
        db.attach_request_accounts(self._entries(TS, '默认号(12345678)'))

        self.assertEqual(self._account_of(group_row), '分组号(abcdef12)')
        self.assertEqual(self._account_of(default_row), '默认号(12345678)')

    def test_keyless_rows_belong_to_default(self) -> None:
        """没有 key_id 的历史行（心跳、旧数据）算默认分组，分组回填不许填它。"""
        legacy = self._row(None, TS)

        self.assertEqual(
            db.attach_request_accounts(self._entries(TS, '分组号(abcdef12)'),
                                       upstream_id=GROUP_UPSTREAM), 0)
        self.assertIsNone(self._account_of(legacy))

        self.assertEqual(db.attach_request_accounts(self._entries(TS, '默认号(12345678)')), 1)
        self.assertEqual(self._account_of(legacy), '默认号(12345678)')

    def test_unknown_upstream_fills_nothing(self) -> None:
        """那个分组还没有密钥 → 一条都不该填（也别去填别人的）。"""
        default_row = self._row(self._key('默认密钥'), TS)
        self.assertEqual(
            db.attach_request_accounts(self._entries(TS, '分组号(abcdef12)'),
                                       upstream_id=99), 0)
        self.assertIsNone(self._account_of(default_row))

    def test_group_log_targets_skips_empty_path(self) -> None:
        """`upstreams.log_out_file` 留空的分组要跳过——否则会去读一个空路径。

        这里只钉纯函数的分支（真正读文件的行为由线上验证覆盖）：空路径不返回目标。
        """
        from server.services import accountlog
        from server import upstreamsvc

        db.execute('DELETE FROM upstreams')
        upstreamsvc.create_upstream(name='无日志分组', base_url='http://127.0.0.1:7899',
                                    log_out_file='')
        self.assertEqual(accountlog._group_log_targets(), [])

        upstreamsvc.create_upstream(name='有日志分组', base_url='http://127.0.0.1:7900',
                                    log_out_file=r'E:\tmp\server.out.log')
        targets = accountlog._group_log_targets()
        self.assertEqual(len(targets), 1)
        self.assertTrue(str(targets[0][1]).endswith('server.out.log'))

    def test_read_out_file_returns_empty_for_missing(self) -> None:
        """日志文件不在（分组实例没起）时返回空，而不是抛异常打断整轮回填。"""
        from server.services import accountlog

        lines, mtime = accountlog._read_out_file(Path(tempfile.gettempdir()) / '不存在的日志.log', 10)
        self.assertEqual(lines, [])
        self.assertIsNone(mtime)


if __name__ == '__main__':
    unittest.main()
