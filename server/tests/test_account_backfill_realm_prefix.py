"""上游日志的模型列带 realm 前缀时，账号回填仍要落到裸模型名的请求行上。

背景（2026-12-18 线上故障）：上游 0080 的跨域负载均衡让对话日志把模型写成
`cn:deepseek-v4.1-flash`，而面板 `request_logs.model` 记的是调用方传来的裸名
`deepseek-v4.1-flash`。回填按原样比对模型名，于是一条都对不上：账号列恒空、
账号页「本日调用」恒 0，且不报任何错 —— 这类失效只体现在数字上，没有异常可抓，
所以必须有用例钉住。
"""
from __future__ import annotations

import sqlite3
import time
import unittest
from unittest import mock

from server import db


class ModelVariantsTest(unittest.TestCase):
    def test_realm_prefix_expands(self) -> None:
        self.assertEqual(db._model_variants('cn:deepseek-v4.1-flash'),
                         ['cn:deepseek-v4.1-flash', 'deepseek-v4.1-flash'])
        self.assertEqual(db._model_variants('global:hy-image-3.5'),
                         ['global:hy-image-3.5', 'hy-image-3.5'])

    def test_bare_and_unknown_prefix_untouched(self) -> None:
        self.assertEqual(db._model_variants('deepseek-v4.1-flash'), ['deepseek-v4.1-flash'])
        # 第三方 `vendor:model` 不是 realm，原样返回，不做猜测
        self.assertEqual(db._model_variants('openai:gpt-4o'), ['openai:gpt-4o'])
        self.assertEqual(db._model_variants('cn:'), ['cn:'])


class RealmPrefixBackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            'CREATE TABLE request_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, '
            'model TEXT, mapped_model TEXT, account TEXT, account_expected INTEGER, '
            'status INTEGER, latency_ms INTEGER, completion_tokens INTEGER)')
        self.conn.execute(
            'CREATE TABLE request_account_matches (event_id TEXT PRIMARY KEY, '
            'request_log_id INTEGER, ts INTEGER)')
        self.addCleanup(self.conn.close)
        p1 = mock.patch.object(db, '_conn', self.conn)
        p1.start()
        self.addCleanup(p1.stop)
        # 单分组部署：不限定 key_id
        p2 = mock.patch.object(db, '_has_grouped_keys', lambda: False)
        p2.start()
        self.addCleanup(p2.stop)

    def _add(self, ts: int, model: str = 'deepseek-v4.1-flash', status: int = 200,
             account=None, tok: int | None = None) -> int:
        cur = self.conn.execute(
            'INSERT INTO request_logs(ts, model, mapped_model, account, account_expected, '
            'status, latency_ms, completion_tokens) VALUES(?,?,?,?,?,?,?,?)',
            (ts, model, model, account, 1, status, 2800, tok))
        self.conn.commit()
        return int(cur.lastrowid)

    def test_candidates_match_bare_name(self) -> None:
        ts = int(time.time())
        self._add(ts)
        rows = db._account_candidates(self.conn, ts, 'cn:deepseek-v4.1-flash')
        self.assertEqual(len(rows), 1, '带 realm 前缀的上游事件应命中裸模型名的请求行')

    def test_attach_fills_account(self) -> None:
        ts = int(time.time())
        rid = self._add(ts, tok=396)
        filled = db.attach_request_accounts([{
            'ts': ts, 'model': 'cn:deepseek-v4.1-flash',
            'account': '150****9915(71fe70be)', 'total_ms': 2800, 'tok': 396,
        }])
        self.assertEqual(filled, 1)
        row = self.conn.execute('SELECT account FROM request_logs WHERE id = ?', (rid,)).fetchone()
        self.assertEqual(row['account'], '150****9915(71fe70be)')

    def test_global_prefix_also_matches(self) -> None:
        ts = int(time.time())
        rid = self._add(ts, model='hy-image-3.5')
        filled = db.attach_request_accounts([{
            'ts': ts, 'model': 'global:hy-image-3.5', 'account': 'A(1)', 'total_ms': 2800,
        }])
        self.assertEqual(filled, 1)
        row = self.conn.execute('SELECT account FROM request_logs WHERE id = ?', (rid,)).fetchone()
        self.assertEqual(row['account'], 'A(1)')

    def test_plain_name_still_works(self) -> None:
        ts = int(time.time())
        self._add(ts)
        self.assertEqual(len(db._account_candidates(self.conn, ts, 'deepseek-v4.1-flash')), 1)


if __name__ == '__main__':
    unittest.main()
