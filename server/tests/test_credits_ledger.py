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
    #
    # 口径 = 当天「积分变动」流水的合计（落库的，不是进程内累加）。
    # 这里全部用**真实的记账路径**（记余额）造数据，不手写流水行。
    def test_today_gain_sums_the_days_increases(self) -> None:
        """今天的各笔增加要加起来。"""
        self._get()                       # 基线 1000
        self.value = 1100
        self._get(force=True)             # +100
        self.value = 1400
        self._get(force=True)             # +300
        self.assertEqual(credits.today_gains().get('89374120'), 400)

    def test_today_gain_ignores_spending(self) -> None:
        """消耗不减：今天赚 100、用掉 60，仍然是「获取 100」。"""
        self._get()
        self.value = 1100
        self._get(force=True)             # +100
        self.value = 1040
        self._get(force=True)             # 用掉 60
        self.assertEqual(credits.today_gains().get('89374120'), 100)

    def test_today_gain_survives_restart(self) -> None:
        """**重启后仍要记得重启前赚的**（这是线上那个「一直显示 今日 +0」的根因）。

        改这段之前用的是「进程内累加当天增量」：重启后第一次观测把当时余额当成
        当天基线，之前赚的全不算 —— 而那正是每天早上的签到收益，之后账号只在被
        消耗，于是当天增量永远是 0。流水是落库的，重启不影响它。
        """
        self._get()
        self.value = 1300
        self._get(force=True)             # +300（重启前赚的）
        credits.invalidate()              # 等价于进程重启：内存态清空
        db._conn.close()
        db._conn = None
        db.connect()
        self.assertEqual(credits.today_gains().get('89374120'), 300)

    def test_today_gain_counts_gain_earned_before_first_observation(self) -> None:
        """当天第一次观测**之前**赚到的也要算（本次线上问题的直接复现）。

        流水行由更早的一次观测写下（这里直接落一条 ts=今天上午的行），
        当前进程从没「看着」这笔钱进账，但它确实属于今天。
        """
        db.add_task_logs([{
            'ts': db.day_start_ts() + 7 * 3600,   # 今天 07:00 记下的收益
            'uid': '89374120', 'kind': 'credit', 'level': 'credit',
            'credits': 100, 'message': '余额 +100（1000 → 1100）',
            'dedup_key': 'credit|89374120|1100|seed',
        }])
        self.assertEqual(credits.today_gains().get('89374120'), 100)

    def test_today_gain_excludes_yesterday(self) -> None:
        """昨天赚的不算今天（按本地日界拆分）。"""
        db.add_task_logs([{
            'ts': db.day_start_ts() - 3600,       # 昨天 23:00
            'uid': '89374120', 'kind': 'credit', 'level': 'credit',
            'credits': 500, 'message': '余额 +500（500 → 1000）',
            'dedup_key': 'credit|89374120|1000|yesterday',
        }])
        self.assertNotIn('89374120', credits.today_gains())
        self.assertEqual(credits.today_gains().get('89374120', 0), 0)

    def test_same_balance_on_another_day_is_a_new_gain(self) -> None:
        """换了天又涨到**同一个余额值**，那是新的一笔收益，不能被去重挡住。

        去重键只带余额（`credit|uid|余额`）时它会被当成重复丢掉 —— 而账号的余额
        长期在同一个区间里起落（每天签到 +100、被调用消耗、再签到），这个碰撞
        一点都不罕见，丢了就等于当天的收益少算一笔。所以键里带上本地日期。
        """
        db.add_task_logs([{
            'ts': db.day_start_ts() - 3600, 'uid': '89374120', 'kind': 'credit',
            'level': 'credit', 'credits': 100, 'message': '余额 +100（1100 → 1200）',
            # 昨天那一笔：同样的 uid、同样的余额终值，只是日期不同
            'dedup_key': f'credit|89374120|1200|{db.day_of(db.day_start_ts() - 3600)}',
        }])
        self.value = 1100
        self._get()                       # 今天的基线：1100
        self.value = 1200
        self._get(force=True)             # 又涨到 1200
        today_rows = [l for l in db.list_task_logs(limit=10, kind='credit')
                      if l['ts'] >= db.day_start_ts()]
        self.assertEqual(len(today_rows), 1, '今天这一笔被昨天的去重键挡掉了')
        self.assertEqual(credits.today_gains().get('89374120'), 100)

    def test_today_gain_reports_zero_for_an_account_with_no_gain(self) -> None:
        """今天没赚到 → 0（不是缺字段）：界面显示灰色的「今日 +0」。"""
        self._get()
        self.assertEqual(credits.today_gains().get('89374120', 0), 0)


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
        accounts.wb2api.list_auth_accounts = lambda *_a, **_k: [  # type: ignore[assignment]
            {'file': '89374120.json', 'uid': '89374120', 'nickname': '甲'}
        ]
        accounts.wb2api.read_account_file = lambda f, *_a, **_k: {  # type: ignore[assignment]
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

    def test_failed_query_reports_zero(self) -> None:
        """查询失败也照常给 0：这个数字来自落库的流水，与本次查询成败无关。

        （先前实现返回 None 表示「不知道」，界面会整个不显示。现在口径是
        「今天记到了多少」，没记到就是 0。）

        """
        async def failing(auth: dict):
            return False, None, 'network down', []

        tencent.fetch_credits = failing  # type: ignore[assignment]
        out = self._refresh(force=False)
        self.assertEqual(out['meta']['89374120']['today'], 0)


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

    def test_only_a_number_is_rendered(self) -> None:
        """拿到数字才渲染（后端现在总给数字，这条是防御：字段缺失/旧响应不炸）。

        服务端口径是「今天记到了多少积分」，没记到就是 0，界面显示灰色的
        `今日 +0`；万一字段没来（旧版服务、响应缺项），就不显示，别硬画。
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
