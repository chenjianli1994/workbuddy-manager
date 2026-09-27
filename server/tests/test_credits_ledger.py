"""积分缓存与余额变动流水的回归测试。

要点：
  1. 缓存命中要能被识别（返回 cached 标记与缓存时长），否则界面会把
     滞后的数字当成刚查到的实时值。
  2. 余额增加必须留下流水——签到 / 活跃上报这些渠道上游不打日志，
     只能靠比对余额来覆盖。
  3. 首次见到账号只建立基线，不能把历史余额误报成「刚获得」。
  4. 同一次比对顺带累加出**今日获取了多少**（账号列表余额列显示的就是它），
     接口要把它与余额一起交出去，界面在「今天没赚到 0」与「今天还没查过 null」
     之间要分得清。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.routers import accounts  # noqa: E402
from server.services import credits, tencent  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]

AUTH = {'uid': '89374120', 'access_token': 'tok'}


class CreditsCacheAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'c.db'
        db._conn = None
        db.connect()
        credits.invalidate()
        db.set_setting(credits._SNAP_KEY, '{}')

        self._calls = 0
        self._orig_fetch = tencent.fetch_credits

        async def fake_fetch(auth: dict):
            self._calls += 1
            return True, self.value, 'ok', []

        self.value = 1000
        tencent.fetch_credits = fake_fetch  # type: ignore[assignment]

    def tearDown(self) -> None:
        tencent.fetch_credits = self._orig_fetch  # type: ignore[assignment]
        credits.invalidate()
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def _get(self, **kw):
        return asyncio.run(credits.get_credits(AUTH, **kw))

    # ── 缓存可见性 ──────────────────────────────────────
    def test_first_call_is_live(self) -> None:
        ok, value, msg, cached, age, _exp = self._get()
        self.assertTrue(ok)
        self.assertEqual(value, 1000)
        self.assertFalse(cached, '首次查询不应标记为缓存')
        self.assertIsNone(age)
        self.assertNotIn('缓存', msg)

    def test_second_call_reports_cache(self) -> None:
        self._get()
        ok, value, msg, cached, age, _exp = self._get()
        self.assertTrue(cached, 'TTL 内应命中缓存')
        self.assertEqual(value, 1000)
        self.assertIsNotNone(age)
        self.assertIn('缓存', msg)
        self.assertEqual(self._calls, 1, '命中缓存时不应重复请求腾讯')

    def test_force_bypasses_cache(self) -> None:
        self._get()
        ok, _, _, cached, age, _exp = self._get(force=True)
        self.assertFalse(cached)
        self.assertIsNone(age)
        self.assertEqual(self._calls, 2)

    # ── 余额变动流水 ────────────────────────────────────
    def test_first_balance_only_baselines(self) -> None:
        self._get()
        self.assertEqual(db.task_log_stats()['total'], 0, '首次只建基线，不记流水')

    def test_balance_increase_is_logged(self) -> None:
        self._get()                      # 基线 1000
        self.value = 1100
        self._get(force=True)
        logs = db.list_task_logs(limit=10, kind='credit')
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['credits'], 100)
        self.assertIn('1100', logs[0]['message'])
        self.assertEqual(db.task_log_stats()['total_credits'], 100)

    def test_balance_decrease_not_logged(self) -> None:
        """消耗不是「获取」，不应进流水。"""
        self._get()
        self.value = 900
        self._get(force=True)
        self.assertEqual(db.task_log_stats()['total'], 0)

    def test_balance_unchanged_not_logged(self) -> None:
        self._get()
        self._get(force=True)
        self.assertEqual(db.task_log_stats()['total'], 0)

    def test_multiple_gains_accumulate(self) -> None:
        """多次增加应各记一条，累计正确。"""
        self._get()                       # 1000
        self.value = 1100
        self._get(force=True)             # +100
        self.value = 1400
        self._get(force=True)             # +300
        logs = db.list_task_logs(limit=10, kind='credit')
        self.assertEqual(sorted(l['credits'] for l in logs), [100, 300])
        self.assertEqual(db.task_log_stats()['total_credits'], 400)

    def test_cached_call_does_not_double_log(self) -> None:
        self._get()
        self.value = 1200
        self._get(force=True)
        self._get()                       # 命中缓存
        self.assertEqual(db.task_log_stats()['total'], 1)

    def test_error_is_not_cached(self) -> None:
        async def failing(auth: dict):
            return False, None, 'network down', []

        tencent.fetch_credits = failing  # type: ignore[assignment]
        self._get()
        ok, _, _, cached, _, _exp = self._get()
        self.assertFalse(ok)
        self.assertFalse(cached, '失败结果不应被缓存')

    def test_snapshot_survives_separate_process_state(self) -> None:
        """快照存 settings 表：清掉内存缓存后仍能继续比对。"""
        self._get()
        credits.invalidate()
        self.value = 1050
        self._get()
        logs = db.list_task_logs(limit=10, kind='credit')
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['credits'], 50)

    # ── 今日获取的积分量 ────────────────────────────────
    def test_today_gain_accumulates_increases(self) -> None:
        """今日获取 = 当天各次**增加**之和（给账号列表的余额列用）。"""
        self._get()                       # 基线 1000
        self.value = 1100
        self._get(force=True)             # +100
        self.value = 1400
        self._get(force=True)             # +300
        self.assertEqual(credits.today_gain('89374120'), 400)

    def test_today_gain_ignores_spending(self) -> None:
        """消耗不减：今天赚了 100、用掉 60，仍然是「获取 100」。"""
        self._get()
        self.value = 1100
        self._get(force=True)             # +100
        self.value = 1040
        self._get(force=True)             # 用掉 60
        self.assertEqual(credits.today_gain('89374120'), 100)

    def test_today_gain_counts_revisited_balance(self) -> None:
        """余额回到见过的值**也要算**（与流水表分开的账）。

        流水按余额值去重（`credit|uid|余额`），所以「领 100 → 用掉 → 再领」这种
        回到过的余额第二次不会记流水；今日获取不能跟着一起少算 —— 那正是这笔
        单独累加的理由。
        """
        self._get()
        self.value = 1100
        self._get(force=True)             # +100（记了流水）
        self.value = 1000
        self._get(force=True)             # 用掉
        self.value = 1100
        self._get(force=True)             # 又 +100（流水被去重，不记）
        self.assertEqual(db.task_log_stats()['total'], 1, '流水按余额值去重')
        self.assertEqual(credits.today_gain('89374120'), 200, '今日获取要算满两次')

    def test_today_gain_resets_on_new_day(self) -> None:
        """跨天归零：昨天赚的不算进今天。"""
        with mock.patch.object(credits.db, 'day_of', return_value='2026-09-26'):
            self._get()                   # 昨天的基线 1000
            self.value = 1300
            self._get(force=True)         # 昨天 +300
            self.assertEqual(credits.today_gain('89374120'), 300)
        with mock.patch.object(credits.db, 'day_of', return_value='2026-09-27'):
            # 新的一天：这次观测到的增量（+300 是昨天赚的）不该算进今天，
            # 因为它是「上次观测到今天第一次观测」之间的增长 —— 而它发生在昨天。
            self.assertEqual(credits.today_gain('89374120'), None,
                             '新的一天在观测到之前不该报数')
            self.value = 1400
            self._get(force=True)
            self.assertEqual(credits.today_gain('89374120'), 100, '跨天只留今天的增量')

    def test_today_gain_unknown_uid_is_none(self) -> None:
        """没见过的账号返回 None（不是 0）：界面据此不显示，而不是显示一个像结论的 0。"""
        self.assertIsNone(credits.today_gain('never-seen'))
        self.assertIsNone(credits.today_gain(''))

    def test_today_gain_reads_legacy_int_snapshot(self) -> None:
        """老版本快照是裸整数：不能崩，且当天获取从 0 起算。"""
        db.set_setting(credits._SNAP_KEY, '{"89374120": 1000}')
        self.assertEqual(credits.today_gain('89374120'), None, '老快照没有日期可言')
        self.value = 1100
        self._get()
        self.assertEqual(credits.today_gain('89374120'), 100)


class RefreshCreditsReportsTodayGain(unittest.TestCase):
    """`/api/accounts/refresh-credits` 要把「今日获取」一起交出去。

    账号列表的余额列直接显示这个数（见 AccountsPageTodayGainTest），它必须与
    同一次响应里的余额**同源同时**：余额是刚查的、今日获取却来自另一次请求，
    用户会看到两个互相矛盾的数。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'c.db'
        db._conn = None
        db.connect()
        credits.invalidate()
        db.set_setting(credits._SNAP_KEY, '{}')

        self.value = 1000

        async def fake_fetch(auth: dict):
            return True, self.value, 'ok', []

        self._orig_fetch = tencent.fetch_credits
        tencent.fetch_credits = fake_fetch  # type: ignore[assignment]

        self._orig_list = accounts.wb2api.list_auth_accounts
        self._orig_read = accounts.wb2api.read_account_file
        accounts.wb2api.list_auth_accounts = lambda: [  # type: ignore[assignment]
            {'file': '89374120.json', 'uid': '89374120', 'nickname': '甲'}
        ]
        accounts.wb2api.read_account_file = lambda f: {  # type: ignore[assignment]
            'account': {'uid': '89374120', 'nickname': '甲', 'enterpriseId': ''},
            'auth': {'accessToken': 'tok', 'domain': '', 'realm': 'cn'},
        }

    def tearDown(self) -> None:
        tencent.fetch_credits = self._orig_fetch  # type: ignore[assignment]
        accounts.wb2api.list_auth_accounts = self._orig_list  # type: ignore[assignment]
        accounts.wb2api.read_account_file = self._orig_read  # type: ignore[assignment]
        credits.invalidate()
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def _refresh(self, force: bool) -> dict:
        return asyncio.run(accounts.refresh_all_credits(force=force, user={'role': 'admin'}))

    def test_meta_carries_the_increase_seen_today(self) -> None:
        self._refresh(force=False)          # 第一次只建基线
        self.value = 1120
        out = self._refresh(force=True)
        self.assertEqual(out['credits']['89374120'], 1120)
        self.assertEqual(out['meta']['89374120']['today'], 120)

    def test_zero_when_nothing_gained_yet(self) -> None:
        """今天观测到了、但还没赚到 → 0（界面显示「今日 +0」，那是个结论）。"""
        out = self._refresh(force=False)
        self.assertEqual(out['meta']['89374120']['today'], 0)

    def test_unknown_account_reports_null_not_zero(self) -> None:
        """今天一次都没观测到（这次查询失败了）→ null。

        界面据此不渲染，而不是显示一个像是结论的 +0：「没赚到」与「不知道」
        必须能分开。
        """
        async def failing(auth: dict):
            return False, None, 'network down', []

        tencent.fetch_credits = failing  # type: ignore[assignment]
        out = self._refresh(force=False)
        self.assertIsNone(out['meta']['89374120']['today'])


class AccountsPageTodayGainTest(unittest.TestCase):
    """账号列表的余额列要显示「今日获取」（用户反馈）。

    余额是**存量**（模型调用会把它花掉），只看它分不清「在养着」还是「在被用」；
    今日获取是**增量**，两个数一起看才知道这个号在不在赚。这里是前端契约：
    后端字段见 RefreshCreditsReportsTodayGain。
    """

    def _page(self) -> str:
        return (_ROOT / 'web' / 'app' / '(main)' / 'accounts' / 'page.tsx').read_text(
            encoding='utf-8')

    def _credits_body(self) -> str:
        page = self._page()
        seg = page[page.index('function renderCredits'):]
        return seg[:seg.index('\n  }')]

    def test_balance_cell_renders_today_gain(self) -> None:
        """余额旁边要挂上今日获取量。

        只改 `renderCredits` 一处即可覆盖桌面表格与移动端卡片 —— 两边都调它，
        这正是把它做成一个渲染函数的意义所在。
        """
        body = self._credits_body()
        self.assertIn('accounts.todayGain', body, '余额列没有显示今日获取')
        self.assertIn('meta?.today', body, '没读接口给的 today 字段')
        page = self._page()
        self.assertGreaterEqual(page.count('{renderCredits(a)}'), 2,
                                '余额列在两处渲染（桌面 / 移动）都要带上今日获取')

    def test_unknown_is_hidden_zero_is_shown(self) -> None:
        """「不知道」不显示，「今天确实是 0」要显示成 0。

        后端拿不到就是 null（今天还没观测到过这个号）；把它画成 `今日 +0` 等于
        编了一个结论 —— 用户会以为「今天一分没赚」，而实际情况可能是服务刚重启、
        还没查过。
        """
        body = self._credits_body()
        self.assertIn("typeof meta?.today === 'number'", body,
                      '缺少「只有拿到数字才渲染」的判断')

    def test_today_gain_is_not_dressed_as_balance(self) -> None:
        """今日获取不能用余额那套配色（红/琥珀代表余额告急，是另一件事）。

        余额染红是「快没得用了」的警报；今日获取少或为 0 完全正常（可能今天还没签到）。
        """
        body = self._credits_body()
        seg = body[body.index("accounts.todayGain'"):]
        self.assertNotIn('text-red-', seg[:400], '今日获取染红会被读成告警')


if __name__ == '__main__':
    unittest.main()
