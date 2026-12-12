"""请求日志的「账号」回填（issue #69）。

为什么单独一个文件：这里的正确性**靠肉眼看不出来**——账号填错了，界面上照样
显示一个像模像样的名字（比如「Moonquakes(299e342b)」），只是它不是这一次的
那一个。两种错法都不会报错：

  1. **时区**：上游日志的 docker 时间戳是 UTC（`...Z`）。若按本地时区解析，
     在东八区会整体偏移 8 小时 → 匹配到 8 小时前那条请求的账号，或者干脆
     匹配不上（表现为「账号列一直是空的」）。
  2. **匹配窗口**：窗口开太大，会把邻近请求的账号抢过来；开太小又永远填不上。

另一件要钉住的是「填不上时的行为」：回填是旁路，取不到就该留空，
**不能猜**——猜错比留空更糟，因为它看起来是对的。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# 上游日志的原样样本（含中英文昵称的列宽对齐）
LINE_CN = ('2026-09-23T06:58:13.123895379Z | #971 | 14:58:13 | deepseek-v4.1-flash'
           '        | stream | 200 | uid=3a3a19b1       | TTFB=1083ms   | tok=20'
           '     | 15.3tok/s   | total=1.3s |')
LINE_EN = ('2026-09-23T06:58:21.402929620Z | #972 | 14:58:21 | deepseek-v4.1-flash'
           '        | stream | 200 | uid=299e342b   | TTFB=1031ms   | tok=17'
           '     | 13.5tok/s   | total=1.3s |')

# 上面两行的时间戳（UTC）——用于断言时区解析正确
TS_CN = 1790146693
TS_EN = 1790146701


class ParseTest(unittest.TestCase):
    """解析上游日志行。"""

    def test_parses_account_and_model(self) -> None:
        from server.services import accountlog
        got = accountlog.parse_request_lines([LINE_CN])
        self.assertEqual(len(got), 1, '正常的对话行必须被解析出来')
        self.assertEqual(got[0]['account'], '3a3a19b1')
        self.assertEqual(got[0]['model'], 'deepseek-v4.1-flash')

    def test_event_identity_survives_tail_and_distinguishes_subseconds(self) -> None:
        from server.services import accountlog
        other = LINE_CN.replace('123895379Z', '223895379Z')
        first, second = accountlog.parse_request_lines([LINE_CN, other])
        self.assertEqual(first['event_id'], accountlog.parse_request_lines([LINE_CN])[0]['event_id'])
        self.assertNotEqual(first['event_id'], second['event_id'])

    def test_timestamp_is_utc(self) -> None:
        """**核心**：docker 前缀是 UTC，解析必须按 UTC。

        按本地时区解会整体偏移（东八区差 8 小时），结果是账号被填到别的
        请求上——或者一条也填不上，而两种都不报错。
        """
        from server.services import accountlog
        got = accountlog.parse_request_lines([LINE_CN, LINE_EN])
        self.assertEqual([g['ts'] for g in got], [TS_CN, TS_EN])

    def test_skips_native_without_mtime(self) -> None:
        """原生行没有日期；没有 mtime 作为锚点时只能跳过，不能猜。"""
        from server.services import accountlog
        bare = LINE_CN.split(' ', 1)[1]
        self.assertEqual(accountlog.parse_request_lines([bare]), [])

    def test_native_timestamp_uses_local_date_not_utc(self) -> None:
        """原生行的时间必须落在**本机本地日期**上，不能套 docker 前缀那套 UTC。

        两种口径混用会整体偏 8 小时（东八区），账号就会被填到 8 小时前那条
        请求上 —— 界面上一切正常，只是名字是错的。
        """
        import datetime
        from server.services import accountlog
        bare = LINE_CN.split(' ', 1)[1]
        mtime = datetime.datetime(2026, 9, 23, 14, 58, 13).timestamp()
        got = accountlog.parse_request_lines_with_mtime([bare], mtime)
        self.assertEqual(len(got), 1, '原生行配上 mtime 必须能解析')
        # 这一行的账号字段是 `uid=3a3a19b1` 写法，归一后只留 uid8
        # （`昵称(uid8)` 那种写法会原样保留，见 test_native_timestamp_from_mtime_anchor）
        self.assertEqual(got[0]['account'], '3a3a19b1')
        self.assertEqual(got[0]['model'], 'deepseek-v4.1-flash')
        self.assertEqual(got[0]['ts'], int(mtime))
        # 行内时钟必须按**本机时区**解释：还原回本地墙上时间还得是 14:58:13。
        # 若把它当 UTC 解，东八区下会变成 22:58:13 —— 断言这样写才与本机时区无关
        # （本机恰好是 UTC 时，两种口径本来就相等，拿 TS_CN 比「不相等」会假失败）。
        local_clock = datetime.datetime.fromtimestamp(got[0]['ts']).strftime('%H:%M:%S')
        self.assertEqual(local_clock, '14:58:13', '行内时钟必须按本机时区解释，不能当 UTC')

    def test_native_timestamp_from_mtime_anchor(self) -> None:
        """原生模式用文件 mtime 锚定最后一行，按行内时钟回推。"""
        import datetime
        from server.services import accountlog
        lines = [
            '| #973 | 14:58:20 | deepseek-v4.1-flash | stream | 200 | A(aaaaaaaa) | TTFB=1ms | tok=1 | 1tok/s | total=1.0s |',
            '| #974 | 14:58:22 | deepseek-v4.1-flash | stream | 200 | B(bbbbbbbb) | TTFB=1ms | tok=1 | 1tok/s | total=1.0s |',
        ]
        mtime = datetime.datetime(2026, 9, 23, 14, 58, 22).timestamp()
        got = accountlog.parse_request_lines_with_mtime(lines, mtime)
        self.assertEqual([g['account'] for g in got], ['A(aaaaaaaa)', 'B(bbbbbbbb)'])
        self.assertEqual([g['ts'] - int(mtime) for g in got], [-2, 0])

    def test_native_midnight_rollover(self) -> None:
        """跨午夜时向左回推要减一天。"""
        import datetime
        from server.services import accountlog
        lines = [
            '| #1 | 23:59:59 | m | stream | 200 | A(1) | TTFB=1ms | tok=1 | 1tok/s | total=1s |',
            '| #2 | 00:00:01 | m | stream | 200 | B(2) | TTFB=1ms | tok=1 | 1tok/s | total=1s |',
        ]
        mtime = datetime.datetime(2026, 9, 24, 0, 0, 1).timestamp()
        got = accountlog.parse_request_lines_with_mtime(lines, mtime)
        self.assertEqual(got[0]['ts'], int(mtime) - 2)
        self.assertEqual(got[1]['ts'], int(mtime))


    def test_skips_non_chat_lines(self) -> None:
        """上游日志里混着调度器/池状态等行，不能被当成请求。"""
        from server.services import accountlog
        noise = [
            '2026-09-23T06:58:30.000000000Z 2026/09/23 14:58:30 [pool] 恢复来源=本地 state.json',
            '2026-09-23T06:58:31.000000000Z [watch] auths 目录监听已启用（每 5s 检查一次）',
            '2026-09-23T06:58:32.000000000Z school: ok (scripts/school_open_day_2026.py)',
            '',
        ]
        self.assertEqual(accountlog.parse_request_lines(noise), [])

    def test_skips_placeholder_account(self) -> None:
        """账号列是 `-` 时（上游没选出账号的异常情形）不解析，避免填个破折号进去。"""
        from server.services import accountlog
        line = LINE_CN.replace('uid=3a3a19b1', '          -          ')
        self.assertEqual(accountlog.parse_request_lines([line]), [])


class RequestCountsByAccountTest(unittest.TestCase):
    """按账号统计本日调用次数（账号管理页新增的那一列）。

    它建立在「账号列已回填」之上，所以和本文件同一主题：口径错了不会报错，
    只会显示一个像模像样的数字。
    """

    @classmethod
    def setUpClass(cls) -> None:
        from server import config, db
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / 'counts.db'
        db._conn = None
        db.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        from server import config, db
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def setUp(self) -> None:
        from server import db
        db.execute('DELETE FROM request_logs')

    def _log(self, ts: int, account: str | None) -> None:
        from server import db
        db.add_request_log(ts=ts, model='m', mapped_model='m', status=200,
                           stream=1, latency_ms=1, account=account)

    def test_counts_per_account(self) -> None:
        from server import db
        now = int(__import__('time').time())
        for _ in range(3):
            self._log(now, '甲(aaaa1111)')
        self._log(now, '乙(bbbb2222)')
        got = db.request_counts_by_account_since(db.day_start_ts())
        self.assertEqual(got, {'甲(aaaa1111)': 3, '乙(bbbb2222)': 1})

    def test_unbackfilled_rows_count_for_nobody(self) -> None:
        """`account` 还是空的行（回填还没跑到）不计入任何账号。

        摊给谁都算错 —— 而这个错误在界面上看不出来（数字只大了一点点）。
        """
        from server import db
        now = int(__import__('time').time())
        self._log(now, None)
        self._log(now, '')
        self._log(now, '甲(aaaa1111)')
        self.assertEqual(db.request_counts_by_account_since(db.day_start_ts()),
                         {'甲(aaaa1111)': 1})

    def test_excludes_yesterday(self) -> None:
        """昨天的不算今天（按本地日界）。"""
        from server import db
        self._log(db.day_start_ts() - 60, '甲(aaaa1111)')
        self._log(db.day_start_ts() + 60, '甲(aaaa1111)')
        self.assertEqual(db.request_counts_by_account_since(db.day_start_ts()),
                         {'甲(aaaa1111)': 1})


class AttachTest(unittest.TestCase):
    """把账号回填到 request_logs（db 层）。"""

    @classmethod
    def setUpClass(cls) -> None:
        from server import config, db
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / 'acct.db'
        db._conn = None
        db.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        from server import config, db
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def setUp(self) -> None:
        from server import db
        db.execute('DELETE FROM request_logs')
        db.execute('DELETE FROM request_account_matches')

    def _log(self, ts: int, model: str = 'deepseek-v4.1-flash') -> int:
        from server import db
        db.add_request_log(ts=ts, model=model, mapped_model=model, status=200,
                           stream=1, latency_ms=1000)
        return db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']

    def _account(self, row_id: int) -> str | None:
        from server import db
        return db.query_one('SELECT account FROM request_logs WHERE id = ?',
                            (row_id,))['account']

    def test_fills_matching_row(self) -> None:
        from server import db
        rid = self._log(TS_CN)
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': '6509授(3a3a19b1)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._account(rid), '6509授(3a3a19b1)')

    def test_matches_nearest_when_several_in_window(self) -> None:
        """窗口内有多条时选**最接近**的那条。

        本端记的 ts 是秒级（`int()` 截断），上游给的是纳秒 —— 两者永远不相等，
        所以只能就近匹配；不选最近的话，同一秒附近的请求会互相串号。

        两条候选的**距离必须不同**（差 1 秒 vs 差 3 秒），否则「最近」本身
        就有歧义，测不出排序是否真的生效。
        """
        from server import db
        far = self._log(TS_CN - 3)      # 与查询点差 3 秒（仍在 3 秒窗口边界内）
        near = self._log(TS_CN - 1)     # 与查询点差 1 秒
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(11111111)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._account(near), 'A(11111111)', '应选差 1 秒的那条')
        self.assertIsNone(self._account(far), '不该动差 3 秒的那条')

    def test_does_not_overwrite_already_filled(self) -> None:
        """已填过的行不再改。

        采集器每 15 秒读一次 `--tail`，同一行会被反复读到。若不限制
        `account IS NULL`，后读到的（可能匹配到了邻近的另一条）就会把先前的
        正确值覆盖掉——**宁可漏填，不可填错**。
        """
        from server import db
        rid = self._log(TS_CN)
        db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'FIRST(11111111)'}])
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'SECOND(22222222)'}])
        self.assertEqual(n, 0, '已填过的行不该被再次匹配')
        self.assertEqual(self._account(rid), 'FIRST(11111111)')

    def test_event_is_not_reused_for_neighbor_on_next_poll(self) -> None:
        from server import db
        first = self._log(TS_CN)
        neighbor = self._log(TS_CN + 1)
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)',
                 'event_id': 'event-1', 'source': 'docker:upstream'}
        self.assertEqual(db.attach_request_accounts([entry, entry]), 1)
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertEqual(self._account(first), 'A(1)')
        self.assertIsNone(self._account(neighbor))

    def test_consumption_survives_connection_restart(self) -> None:
        from server import db
        self._log(TS_CN)
        neighbor = self._log(TS_CN + 1)
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)'}
        self.assertEqual(db.attach_request_accounts([entry]), 1)
        db._conn.close()
        db._conn = None
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertIsNone(self._account(neighbor))

    def test_first_poll_after_upgrade_does_not_steal_legacy_event(self) -> None:
        from server import db
        first = self._log(TS_CN)
        db.execute('UPDATE request_logs SET account = ? WHERE id = ?', ('A(1)', first))
        neighbor = self._log(TS_CN + 1)
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)',
                 'event_id': 'legacy-event'}
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertIsNone(self._account(neighbor))
        self.assertEqual(db.query_one('SELECT count(*) n FROM request_account_matches')['n'], 1)

    def test_clear_request_logs_keeps_consumed_events(self) -> None:
        from server import db
        self._log(TS_CN)
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)'}
        self.assertEqual(db.attach_request_accounts([entry]), 1)
        db.execute('DELETE FROM request_logs')
        neighbor = self._log(TS_CN + 1)
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertIsNone(self._account(neighbor))

    def test_consumption_failure_rolls_back_account_update(self) -> None:
        from server import db
        row = self._log(TS_CN)
        db.execute("CREATE TRIGGER reject_account_match BEFORE INSERT ON request_account_matches "
                   "BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        try:
            entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)'}
            self.assertEqual(db.attach_request_accounts([entry]), 0)
            self.assertIsNone(self._account(row))
            self.assertEqual(db.query_one('SELECT count(*) n FROM request_account_matches')['n'], 0)
        finally:
            db.execute('DROP TRIGGER reject_account_match')
        self.assertEqual(db.attach_request_accounts([entry]), 1)

    def test_different_event_does_not_skip_closer_filled_row(self) -> None:
        from server import db
        first = self._log(TS_CN)
        neighbor = self._log(TS_CN + 1)
        db.execute('UPDATE request_logs SET account = ? WHERE id = ?', ('A(1)', first))
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'B(2)'}
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        self.assertIsNone(self._account(neighbor))

    def test_concurrent_polls_consume_event_once(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from server import db
        self._log(TS_CN)
        neighbor = self._log(TS_CN + 1)
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)',
                 'event_id': 'shared-event'}
        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(db.attach_request_accounts, [[entry], [entry]]))
        self.assertEqual(sum(counts), 1)
        self.assertIsNone(self._account(neighbor))

    def test_unmatched_event_can_retry_after_local_record_arrives(self) -> None:
        from server import db
        entry = {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)'}
        self.assertEqual(db.attach_request_accounts([entry]), 0)
        row = self._log(TS_CN)
        self.assertEqual(db.attach_request_accounts([entry]), 1)
        self.assertEqual(self._account(row), 'A(1)')

    def test_equidistant_candidates_are_not_guessed(self) -> None:
        from server import db
        left = self._log(TS_CN - 1)
        right = self._log(TS_CN + 1)
        self.assertEqual(db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'A(1)'}]), 0)
        self.assertIsNone(self._account(left))
        self.assertIsNone(self._account(right))

    def test_local_rejection_is_not_a_candidate_but_upstream_error_is(self) -> None:
        from server import db
        db.add_request_log(ts=TS_CN, model='m', status=429, account_expected=0)
        rejected = db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']
        db.add_request_log(ts=TS_CN + 1, model='m', status=429, account_expected=1)
        upstream = db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']
        self.assertEqual(db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'm', 'account': 'A(1)'}]), 1)
        self.assertIsNone(self._account(rejected))
        self.assertEqual(self._account(upstream), 'A(1)')

    def test_distinct_events_with_one_second_local_lag_both_match(self) -> None:
        """合成事件：上游 100/101，本地 101/102；已关联第一条不能挡住第二条。"""
        from server import db
        first = self._log(TS_CN + 1)
        second = self._log(TS_CN + 2)
        entries = [{'ts': TS_CN + i, 'model': 'deepseek-v4.1-flash',
                    'account': f'account-{i}', 'event_id': f'event-{i}'} for i in range(2)]
        self.assertEqual(db.attach_request_accounts(entries), 2)
        self.assertEqual(self._account(first), 'account-0')
        self.assertEqual(self._account(second), 'account-1')
        self.assertEqual(db.attach_request_accounts(entries), 0)

    def test_distinct_events_with_same_account_are_not_collapsed(self) -> None:
        from server import db
        self._log(TS_CN)
        self._log(TS_CN + 1)
        entries = [{'ts': TS_CN + i, 'model': 'deepseek-v4.1-flash',
                    'account': 'A(1)', 'event_id': f'event-{i}'} for i in range(2)]
        self.assertEqual(db.attach_request_accounts(entries), 2)

    def test_model_must_match(self) -> None:
        """模型对不上的不填：同一秒可能有别的模型的请求。"""
        from server import db
        rid = self._log(TS_CN, model='deepseek-v4-pro')
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'X(11111111)'}])
        self.assertEqual(n, 0)
        self.assertIsNone(self._account(rid))

    def test_outside_window_is_left_null(self) -> None:
        """超出窗口的留空——**不猜**。"""
        from server import db
        rid = self._log(TS_CN)
        n = db.attach_request_accounts(
            [{'ts': TS_CN + 60, 'model': 'deepseek-v4.1-flash', 'account': 'Y(11111111)'}])
        self.assertEqual(n, 0)
        self.assertIsNone(self._account(rid), '取不到就该留空，不能填一个看起来像的')

    def test_matches_mapped_model_too(self) -> None:
        """两边模型名都可能对得上：本端存的是**映射后**的名字，这里两者都试。"""
        from server import db
        db.add_request_log(ts=TS_CN, model='my-alias', mapped_model='deepseek-v4.1-flash',
                           status=200, stream=1, latency_ms=1000)
        rid = db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': 'M(11111111)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._account(rid), 'M(11111111)')

    def test_bad_entries_are_ignored(self) -> None:
        """畸形输入不能让回填抛异常（它是旁路，异常会打断整轮采集）。"""
        from server import db
        rid = self._log(TS_CN)
        n = db.attach_request_accounts([
            {'ts': 'not-a-number', 'model': 'x', 'account': 'A(1)'},
            {'ts': TS_CN, 'model': 'deepseek-v4.1-flash', 'account': ''},
            {'model': 'x', 'account': 'A(1)'},
            {},
        ])
        self.assertEqual(n, 0)
        self.assertIsNone(self._account(rid))

    def test_account_text_is_sanitized(self) -> None:
        """账号名来自外部日志，入库前清洗换行——否则能在日志页伪造出额外行。"""
        from server import db
        rid = self._log(TS_CN)
        db.attach_request_accounts(
            [{'ts': TS_CN, 'model': 'deepseek-v4.1-flash',
              'account': 'evil\ninjected(12345678)'}])
        got = self._account(rid)
        self.assertNotIn('\n', got or '')
        self.assertIn('injected', got or '')

    def test_blank_model_never_matches_blank_rows(self) -> None:
        """模型名为空的条目必须被丢掉，而不是匹配到「模型列也是空」的历史行。

        评审补的：`model = ''` 在 SQL 里是个**合法**条件，会命中那些模型为空的行
        （早期记录、或上游没回模型的试探请求）。真发生了就是把账号填到一条毫不相干
        的日志上——而且看起来完全正常。宁可漏填。
        """
        from server import db
        blank = self._log(TS_CN, model='')
        n = db.attach_request_accounts(
            [{'ts': TS_CN, 'model': '', 'account': '张叔叔(299e342b)'}])
        self.assertEqual(n, 0, '空模型名不该匹配任何行')
        self.assertIsNone(self._account(blank))

    def test_bool_ts_is_ignored(self) -> None:
        """`ts=True` 会被当成 epoch 1 —— 不是时间戳就别参与匹配。"""
        from server import db
        rid = self._log(TS_CN)
        n = db.attach_request_accounts(
            [{'ts': True, 'model': 'deepseek-v4.1-flash', 'account': 'A(12345678)'}])
        self.assertEqual(n, 0)
        self.assertIsNone(self._account(rid))


if __name__ == '__main__':
    unittest.main()

class ListAccountsCallsTodayTest(unittest.TestCase):
    """账号列表接口要带上「本日调用次数」（账号管理页那一列的数据源）。

    这里钉的是**映射**：请求日志里写的是 `昵称(uid8)`，账号表里是完整 uuid，
    两边只能靠 uid8 对上；按昵称匹配是错的（昵称会变、会重复），而错了不会报错 ——
    界面上只是数字挂到了别的号上。
    """

    UID = 'aaaa1111-2222-3333-4444-555566667777'

    def setUp(self) -> None:
        from server import config, db
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig_db, self._orig_auth = config.DB_PATH, config.AUTH_DIR
        config.DB_PATH = root / 'list.db'
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir(parents=True, exist_ok=True)
        db._conn = None
        db.connect()
        exp = int(time.time()) + 86400 * 30
        (config.AUTH_DIR / 'workbuddy-aaaa.json').write_text(json.dumps({
            'account': {'uid': self.UID, 'nickname': '甲', 'enterpriseId': 'e'},
            'auth': {'accessToken': 'tok', 'refreshToken': 'r', 'expiresAt': exp,
                     'domain': 'copilot.tencent.com', 'realm': 'cn'},
        }, ensure_ascii=False), encoding='utf-8')

    def tearDown(self) -> None:
        from server import config, db
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH, config.AUTH_DIR = self._orig_db, self._orig_auth
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _log(self, account: str | None, ts: int | None = None) -> None:
        from server import db
        db.add_request_log(ts=ts or int(time.time()), model='m', mapped_model='m',
                           status=200, stream=1, latency_ms=1, account=account)

    def _list(self) -> dict:
        from server.routers import accounts as A

        async def no_status(**kwargs: object) -> dict:
            # 多分组后 list_accounts 会带 base_url 调上游（每个分组一套实例）；
            # 这个桩只关心「不打真实上游」，参数照收。
            return {}

        # 上游状态这段是旁路（列表主要看本地账号文件）：这里不打真实上游，
        # 否则测试会依赖本机是否跑着 workbuddy2api
        with mock.patch.object(A.wb2api, 'get_status', no_status):
            return asyncio.run(A.list_accounts(user={'role': 'admin'}))

    def test_counts_are_mapped_to_the_account_by_uid8(self) -> None:
        for _ in range(4):
            self._log('甲(aaaa1111)')
        # 昵称变了（用户改名 / 上游改了标签），uid8 没变 —— 仍该算在同一个号上
        self._log('甲改名了(aaaa1111)')
        accounts = self._list()['accounts']
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['calls_today'], 5)

    def test_bare_uid8_label_still_counts(self) -> None:
        """老版本上游只打 uid8（不带昵称），一样要算上。"""
        self._log('aaaa1111')
        self.assertEqual(self._list()['accounts'][0]['calls_today'], 1)

    def test_other_accounts_do_not_leak_in(self) -> None:
        """别的账号的调用不能算到这个号头上。"""
        self._log('乙(bbbb2222)')
        self.assertEqual(self._list()['accounts'][0]['calls_today'], 0)

    def test_yesterdays_calls_are_not_counted(self) -> None:
        from server import db
        self._log('甲(aaaa1111)', ts=db.day_start_ts() - 3600)
        self._log('甲(aaaa1111)')
        self.assertEqual(self._list()['accounts'][0]['calls_today'], 1)

    def test_unbackfilled_rows_count_for_nobody(self) -> None:
        self._log(None)
        self.assertEqual(self._list()['accounts'][0]['calls_today'], 0)

    # ── 最近一次被调用的时刻（账号页「最近调用过的在前」排序的数据源）──────

    def test_last_called_is_the_latest_request(self) -> None:
        """取的是**最大**时间戳，不是第一条、也不是今天的条数。"""
        from server import db
        now = int(time.time())
        self._log('甲(aaaa1111)', ts=now - 7200)
        self._log('甲(aaaa1111)', ts=now - 60)
        self._log('甲(aaaa1111)', ts=now - 3600)
        self.assertEqual(self._list()['accounts'][0]['last_called'], now - 60)

    def test_last_called_spans_beyond_today(self) -> None:
        """跨天也算 —— 这是它和 `calls_today` 的关键差别。

        `calls_today` 有今天零点这个下界，所以「昨天调用过、今天没调用」的账号
        在那里是 0，看不出「它昨天还在干活」。排序要用后者才排得出「谁最近被用过」。
        """
        from server import db
        yesterday = db.day_start_ts() - 3600
        self._log('甲(aaaa1111)', ts=yesterday)
        row = self._list()['accounts'][0]
        self.assertEqual(row['last_called'], yesterday)
        self.assertEqual(row['calls_today'], 0, '今天确实没调用，两个字段应当不同')

    def test_last_called_null_when_no_record(self) -> None:
        """没有记录给 `None`，**不是 0**。

        0 是 1970 年：前端按降序排会把「不知道」排到最后（对），但一旦有人按升序
        排或直接格式化，就会显示成「1970 年调用过」—— 而事实是请求日志只留 90 天，
        这个号什么时候被用过我们不知道。
        """
        self.assertIsNone(self._list()['accounts'][0]['last_called'])

    def test_last_called_uses_uid8_like_calls_today(self) -> None:
        """映射口径必须与 `calls_today` 一致（同一个 uid8 归一化）。

        两列并排显示：若一个按 uid8 匹配、另一个按昵称，昵称改过之后就会出现
        「本日调用 5 次」与「最近调用 无记录」并排的荒谬组合，而且不报错。
        """
        from server import db
        now = int(time.time())
        self._log('甲改名了(aaaa1111)', ts=now - 30)
        row = self._list()['accounts'][0]
        self.assertEqual(row['calls_today'], 1)
        self.assertEqual(row['last_called'], now - 30)

    def test_last_called_ignores_other_accounts(self) -> None:
        self._log('乙(bbbb2222)')
        self.assertIsNone(self._list()['accounts'][0]['last_called'])

    def test_last_called_ignores_unbackfilled_rows(self) -> None:
        """没回填账号的请求摊给谁都算错 —— 两个字段都不计入。"""
        self._log(None)
        row = self._list()['accounts'][0]
        self.assertIsNone(row['last_called'])
        self.assertEqual(row['calls_today'], 0)
class UnmaskAccountTest(unittest.TestCase):
    """账号名按 uid8 换成手机号（打码值与自定义昵称都换）。

    上游日志里打的是**腾讯返回的昵称**，而「没设过昵称」的号拿到的就是打码
    手机号（`150****9915`）。不还原的话，日志页与统计页显示的名字跟账号页
    对不上 —— 同一批号在两个页面是两种名字，排查时会以为是两个账号。
    """

    def test_masked_phone_is_unmasked(self) -> None:
        from server.services import accountlog
        with mock.patch.object(accountlog, '_phone_map',
                               return_value={'71fe70be': '15057369915'}):
            self.assertEqual(accountlog._normalize_account('150****9915(71fe70be)'),
                             '15057369915(71fe70be)')

    def test_custom_nickname_becomes_phone(self) -> None:
        """自定义昵称也换成手机号 —— 两个页面必须显示同一套名字。

        2026-12-12 之前这里只还原打码值，于是「岁月静好」在日志页、手机号在账号页，
        排查时要对半天才发现是同一个号。
        """
        from server.services import accountlog
        with mock.patch.object(accountlog, '_phone_map',
                               return_value={'87075f93': '13800000000'}):
            self.assertEqual(accountlog._normalize_account('岁月静好(87075f93)'),
                             '13800000000(87075f93)')

    def test_mapping_without_phone_keeps_original(self) -> None:
        """映射表里只有手机号（`_phone_map` 就这么过滤），查不到就原样保留。"""
        from server.services import accountlog
        with mock.patch.object(accountlog, '_phone_map',
                               return_value={'87075f93': '13800000000'}):
            self.assertEqual(accountlog._normalize_account('皮娃子(c0d7e142)'),
                             '皮娃子(c0d7e142)')

    def test_no_mapping_keeps_masked(self) -> None:
        """查不到映射时保留打码值 —— 打码总比空着强（留空会让整行失去账号）。"""
        from server.services import accountlog
        with mock.patch.object(accountlog, '_phone_map', return_value={}):
            self.assertEqual(accountlog._normalize_account('150****9915(71fe70be)'),
                             '150****9915(71fe70be)')

    def test_uid_prefix_still_stripped(self) -> None:
        """`uid=<uid8>` 形态的容错不受影响。"""
        from server.services import accountlog
        with mock.patch.object(accountlog, '_phone_map', return_value={}):
            self.assertEqual(accountlog._normalize_account('uid=71fe70be'), '71fe70be')
