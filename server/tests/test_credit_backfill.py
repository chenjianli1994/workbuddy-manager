"""积分收益「基线缺失」兜底与登录后强制观测（2026-12-09 海绵宝宝的菠萝屋）。

现场：号在 401 状态下整天查不到余额，快照基线停在更早的一天；重登时自动签到
成功、100 分也确实进了余额，但「今日 +N」一直显示 +0 —— 因为流水靠「前后两次
观测对比」得出，那笔积分在下次对比之前就已经在（新）基线里了，`increase` 恒为 0。

这里钉两件事：

  1. 基线缺失（`prev is None`）时按积分包的**到账时刻**补记今天到账的部分；
  2. 补记只当兜底用：今天已经记过流水的号不重复补、拿不到到账时刻的不补、
     落在未来或昨天的都不补。
"""
from __future__ import annotations

import inspect
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.routers import accounts  # noqa: E402
from server.services import credits  # noqa: E402


class BackfillWhenNoBaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'c.db'
        db._conn = None
        db.connect()
        credits.invalidate()
        db.set_setting(credits._SNAP_KEY, '{}')
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def _logs(self) -> list[dict]:
        return db.query('SELECT ts, uid, kind, credits, message, dedup_key '
                        'FROM task_logs ORDER BY id')

    def _pkg(self, amount: int, *, created: int, due_offset_days: int = 30) -> dict:
        return {
            'at': int(time.time()) + due_offset_days * 86400,
            'amount': amount,
            'created': created,
        }

    def test_backfill_counts_package_created_today_when_no_baseline(self) -> None:
        # 基线整个缺失（上午 401 从没观测成功过）
        income = credits.record_balance(
            'u1', '海绵宝宝', 4084, [self._pkg(100, created=int(time.time()))])
        self.assertEqual(income, 100, '基线缺失时按到账时刻补记今天的收益')
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['credits'], 100)
        self.assertIn('补记', logs[0]['message'])
        self.assertEqual(credits.today_gains().get('u1'), 100)

    def test_backfill_ignores_package_created_before_today(self) -> None:
        old = int(time.time()) - 3 * 86400
        self.assertIsNone(credits.record_balance(
            'u2', '二号', 4084, [self._pkg(100, created=old)]))
        self.assertEqual(self._logs(), [], '昨天到账的包不该算进今天')

    def test_backfill_ignores_package_created_in_the_future(self) -> None:
        future = int(time.time()) + 3600
        self.assertIsNone(credits.record_balance(
            'u3', '三号', 4084, [self._pkg(100, created=future)]))
        self.assertEqual(self._logs(), [])

    def test_backfill_ignores_unknown_created(self) -> None:
        # 旧补丁不带 CreateTime 时 created=0，无法判断到账日，宁可不记
        self.assertIsNone(credits.record_balance(
            'u4', '四号', 4084, [self._pkg(100, created=0)]))
        self.assertEqual(self._logs(), [])

    def test_backfill_skips_when_today_already_earned(self) -> None:
        db.add_task_logs([{
            'ts': int(time.time()),
            'uid': 'u5',
            'kind': 'credit',
            'level': 'credit',
            'credits': 100,
            'message': '签到 +100',
            'dedup_key': 'credit|u5|manual-seed',
        }])
        self.assertIsNone(credits.record_balance(
            'u5', '五号', 4084, [self._pkg(100, created=int(time.time()))]),
            '今天已有流水就不补，避免虚高')
        self.assertEqual(len(self._logs()), 1)

    def test_backfill_is_idempotent_across_repeat_observations(self) -> None:
        now = int(time.time())
        pkg = self._pkg(100, created=now)
        self.assertEqual(credits.record_balance('u6', '六号', 4084, [pkg]), 100)
        # 之后的观测：基线已经在，快照对比不出增量
        self.assertIsNone(credits.record_balance('u6', '六号', 4084, [pkg]))
        self.assertIsNone(credits.record_balance('u6', '六号', 4084, [pkg]))
        self.assertEqual(len(self._logs()), 1, '重复观测不该重复入账')

    def test_no_packages_still_returns_none(self) -> None:
        self.assertIsNone(credits.record_balance('u7', '七号', 4084))
        self.assertEqual(self._logs(), [])


class LoginRefetchesCreditsTest(unittest.TestCase):
    """重登 + 自动签到之后必须再观测一次余额 —— 否则基线断层依旧无法补救。

    签到代码在 `auth_poll`（`_save_and_finish` 只负责落盘与收尾，不碰签到）。
    """

    def test_auth_poll_refetches_after_checkin(self) -> None:
        src = inspect.getsource(accounts.auth_poll)
        self.assertIn('creditsvc.get_credits(', src)
        self.assertIn('force=True', src)
        # 位置：签到（add_checkin_log）之后
        self.assertLess(src.index('add_checkin_log'), src.index('creditsvc.get_credits('))


if __name__ == '__main__':
    unittest.main()
