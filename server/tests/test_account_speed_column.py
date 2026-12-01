"""账号页「速率」列的数据源：最近 N 次调用的 tok/s 中位数。

被测算的是 `speedhealth.collect_recent`。它与同目录 `test_account_speed.py`
测的 `collect()` 是**两个不同的口径**，别混：

  · `collect()` 服务 `speed-health` 那套自动降权 —— 按**时间窗**取样、要求
    `completion_tokens >= 300`、拿池内中位数当基准做相对比较；
  · `collect_recent()` 只服务账号页这一列 —— 按**条数**取样、不设 token 门槛、
    直接给绝对值。

三条用例专门钉住这里容易写错的地方：

1. 截断看的是**条数**，不是时间远近（五条同一秒内的样本，limit=2 取最新两条）；
2. 同一 uid8 的多个标签要**合并**（昵称改过或账号重导过时，日志里会同时存在
   `旧昵称(1a2b3c4d)` 与 `新昵称(1a2b3c4d)`，不合并样本就被摊成两份）；
3. 生成耗时非正的记录要**跳过**，不能算成 0 tok/s —— 0 会被读成「这个号卡住了」。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.services import speedhealth  # noqa: E402


def _row(account, ts, tokens, latency, first):
    return {'account': account, 'ts': ts, 'completion_tokens': tokens,
            'latency_ms': latency, 'ft': first}


class CollectRecentTest(unittest.TestCase):
    def _run(self, rows, limit=30):
        with mock.patch.object(speedhealth.db, 'query', return_value=rows):
            return speedhealth.collect_recent(limit)

    def test_median_ignores_first_token_wait(self):
        # 甲：1000 / (5000-1000ms) = 250、2000 / 4000ms = 500 → 中位数 375
        # 乙：500 / 10000ms = 50
        out = self._run([
            _row('甲(71fe70be)', 300, 1000, 5000, 1000),
            _row('甲(71fe70be)', 299, 2000, 5000, 1000),
            _row('乙(ca9f482f)', 298, 500, 10000, 0),
        ])
        self.assertEqual(out['71fe70be'], {'rate': 375.0, 'samples': 2})
        self.assertEqual(out['ca9f482f'], {'rate': 50.0, 'samples': 1})

    def test_limit_is_counted_in_rows_not_seconds(self):
        # 五条同一秒内的样本，速率分别 250/500/750/1000/1250；limit=2 只取最新
        # 两条（ts=1004 与 1003）→ 1250 与 1000 → 中位数 1125，
        # 而不是五条全取的 750
        rows = [_row('甲(71fe70be)', 1000 + i, 1000 * (i + 1), 5000, 1000)
                for i in range(5)]
        out = self._run(rows, limit=2)
        self.assertEqual(out['71fe70be']['samples'], 2)
        self.assertEqual(out['71fe70be']['rate'], 1125.0)

    def test_merges_labels_of_same_uid(self):
        # 同一 uid8 两种昵称，各 2 条；limit=3 时合并后取最新 3 条：
        # ts=102（750）、101（500）、100（250）→ 中位数 500
        rows = [
            _row('旧名(71fe70be)', 100, 1000, 5000, 1000),
            _row('旧名(71fe70be)', 99, 1000, 5000, 1000),
            _row('新名(71fe70be)', 102, 3000, 5000, 1000),
            _row('新名(71fe70be)', 101, 2000, 5000, 1000),
        ]
        out = self._run(rows, limit=3)
        self.assertEqual(out['71fe70be']['samples'], 3)
        self.assertEqual(out['71fe70be']['rate'], 500.0)

    def test_skips_rows_without_uid(self):
        out = self._run([
            _row('没有 uid 的标签', 100, 1000, 5000, 1000),
            _row('甲(71fe70be)', 99, 1000, 5000, 1000),
        ])
        self.assertEqual(list(out), ['71fe70be'])

    def test_skips_rows_with_non_positive_generation_time(self):
        # latency <= first_token、或 completion 为 0：算不出速率，跳过而不是给 0
        out = self._run([
            _row('甲(71fe70be)', 100, 1000, 1000, 1000),
            _row('甲(71fe70be)', 99, 0, 5000, 1000),
        ])
        self.assertEqual(out, {})

    def test_empty_table(self):
        self.assertEqual(self._run([]), {})


if __name__ == '__main__':
    unittest.main()
