"""体检确认掉线 → 自动关掉面板（上游 `manual_disabled`）调度开关。

为什么单独一档测试：这里出错的两个方向代价都很高 ——
  · 该关没关：号已经 401，上游还把它当正常候选，每次请求先撞一次死号；
  · 不该关却关了：一次网络抖动把好号摘掉，等于替运维做了个他没要的决定。
所以三个分支（invalid / ok / unknown）必须各自钉死，auto_disable 的开关也要钉死。
"""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from server.services import credcheck, wb2api

UID = '11111111-2222-3333-4444-555555555555'
FILE = 'workbuddy-11111111.json'
BASE = 'http://127.0.0.1:7863'
OK_401 = ('上游返回 code=401 <html><head><title>401 Authorization Required</title>'
          '</head></html>')


def _entry(name: str = FILE, base_url: str | None = BASE) -> dict:
    return {'file': name, 'raw': {'account': {'uid': UID, 'nickname': '测试号'}}, 'base_url': base_url}


class _Probe:
    """按队列返回 `(ok, message)`，并记下被探测的入参。"""

    def __init__(self, *replies: tuple[bool, str]) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def __call__(self, payload: dict) -> tuple[bool, str]:
        self.calls.append(payload)
        return self.replies.pop(0) if self.replies else (True, '')


class _Manual:
    """假的 `set_manual_disabled`，记下每次调用的参数。"""

    def __init__(self, result=(True, '已通过上游状态位停用（签到与保活照常执行）', 'ok')) -> None:
        self.result = result
        self.calls: list[tuple] = []

    async def __call__(self, uid, disabled, reason='', *, base_url=None, api_key=None):
        self.calls.append((uid, disabled, reason, base_url))
        return self.result


def _run(*, probe: _Probe, manual: _Manual, entries: list[dict], auto_disable: bool = True):
    with mock.patch.object(credcheck.tencent, 'probe_account', probe), \
         mock.patch.object(wb2api, 'set_manual_disabled', manual), \
         mock.patch.object(credcheck.db, 'set_account_credential') as store:
        results = asyncio.run(credcheck.verify(entries, auto_disable=auto_disable))
    return results, manual, store


class TestAutoDisable(unittest.TestCase):
    def test_invalid_disables_upstream_account(self) -> None:
        """401 → 用上游状态位停用，理由写明是体检触发的（运维要能区分是谁关的）。"""
        probe, manual = _Probe((False, OK_401)), _Manual()
        results, manual, store = _run(probe=probe, manual=manual, entries=[_entry()])
        r = results[0]
        self.assertEqual(r['status'], 'invalid')
        self.assertTrue(r['disabled'])
        self.assertEqual(r['disable_detail'], 'ok')
        self.assertEqual(len(manual.calls), 1)
        uid, disabled, reason, base_url = manual.calls[0]
        self.assertEqual(uid, UID)
        self.assertIs(disabled, True)
        self.assertEqual(reason, credcheck.AUTO_DISABLE_REASON)
        self.assertEqual(base_url, BASE)
        # 体检结论照常落库（界面「已掉线」靠它）
        store.assert_called_once()
        self.assertEqual(store.call_args[0][0], UID)
        self.assertIs(store.call_args[0][1], False)

    def test_ok_never_touches_switch(self) -> None:
        probe, manual = _Probe((True, '')), _Manual()
        results, manual, _ = _run(probe=probe, manual=manual, entries=[_entry()])
        self.assertEqual(results[0]['status'], 'ok')
        self.assertEqual(manual.calls, [])
        self.assertNotIn('disabled', results[0])

    def test_unknown_never_touches_switch(self) -> None:
        """超时/代理故障不算掉线：既不能落库，更不能关号。"""
        probe, manual = _Probe((False, 'ConnectTimeout: timed out')), _Manual()
        results, manual, store = _run(probe=probe, manual=manual, entries=[_entry()])
        self.assertEqual(results[0]['status'], 'unknown')
        self.assertEqual(manual.calls, [])
        store.assert_not_called()

    def test_auto_disable_off_only_records(self) -> None:
        """排查「是不是误报」时用：只看不动作。"""
        probe, manual = _Probe((False, OK_401)), _Manual()
        results, manual, store = _run(probe=probe, manual=manual, entries=[_entry()],
                                      auto_disable=False)
        self.assertEqual(results[0]['status'], 'invalid')
        self.assertEqual(manual.calls, [])
        store.assert_called_once()

    def test_disable_failure_is_reported_not_raised(self) -> None:
        """上游没开 admin 接口（no_route）时，体检本身不能崩，失败原因要能看见。"""
        probe = _Probe((False, OK_401))
        manual = _Manual(result=(False, '上游路由不存在', 'no_route'))
        results, _, _ = _run(probe=probe, manual=manual, entries=[_entry()])
        r = results[0]
        self.assertEqual(r['status'], 'invalid')
        self.assertIs(r['disabled'], False)
        self.assertIn('no_route', r['disable_detail'])
        self.assertIn('上游路由不存在', r['disable_detail'])

    def test_disable_exception_does_not_break_batch(self) -> None:
        """某个号停用抛异常时，其余号照常处理。"""
        class _Boom(_Manual):
            async def __call__(self, uid, disabled, reason='', *, base_url=None, api_key=None):
                raise RuntimeError('connection reset')

        probe = _Probe((False, OK_401), (True, ''))
        entries = [_entry(), {'file': 'b.json',
                              'raw': {'account': {'uid': 'bbbb', 'nickname': 'B'}}, 'base_url': BASE}]
        results, _, _ = _run(probe=probe, manual=_Boom(), entries=entries)
        self.assertEqual([r['status'] for r in results], ['invalid', 'ok'])
        self.assertIs(results[0]['disabled'], False)
        self.assertIn('connection reset', results[0]['disable_detail'])


class TestSummarize(unittest.TestCase):
    def test_counts_disabled_separately(self) -> None:
        results = [
            {'file': 'a.json', 'uid': 'a', 'nickname': 'A', 'status': 'invalid',
             'message': '401', 'disabled': True, 'disable_detail': 'ok'},
            {'file': 'b.json', 'uid': 'b', 'nickname': 'B', 'status': 'invalid',
             'message': '401', 'disabled': False, 'disable_detail': 'no_route: x'},
            {'file': 'c.json', 'uid': 'c', 'nickname': 'C', 'status': 'ok', 'message': ''},
            {'file': 'd.json', 'uid': 'd', 'nickname': 'D', 'status': 'unknown', 'message': 'timeout'},
        ]
        s = credcheck.summarize(results)
        self.assertEqual((s['total'], s['ok'], s['invalid'], s['unknown']), (4, 1, 2, 1))
        self.assertEqual(s['disabled'], 1)
        self.assertEqual([a['uid'] for a in s['invalid_accounts']], ['a', 'b'])
        self.assertTrue(s['invalid_accounts'][0]['disabled'])
        self.assertIn('no_route', s['invalid_accounts'][1]['disable_detail'])


if __name__ == '__main__':
    unittest.main()
