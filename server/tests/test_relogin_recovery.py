"""重登之后要把两种「过期状态」清掉，否则修好了还显示坏的。

2026-11-28 反馈：掉线的号重登之后徽章还是红的，只有手动点一次「测试」才转绿。
原因是两套状态各自独立，谁都没人去动：

  · 面板 `account_credentials` 里的 `ok=0` —— 只在体检 / 手动测试时写入，
    换凭证不会重算；
  · 上游 `manual_disabled` —— 体检自动停用时置位，换凭证也不会消失，
    号就永远停在池外。

下面把「该清的清、该留的留」两个方向都钉住：**运维手动摘的号不能被重登擅自
启用** —— 那是人的决定，重登只说明凭证换了，不说明他想让这个号回来。
"""
from __future__ import annotations

import asyncio
import inspect
import unittest
from pathlib import Path
from unittest import mock

from server.routers import accounts
from server.services import credcheck, wb2api

UID = '11111111-2222-3333-4444-555555555555'
BASE = 'http://127.0.0.1:7863'


class _Flags:
    """假的 `account_flags`：返回固定值并记下调用。"""

    def __init__(self, value):
        self.value = value
        self.calls: list[str] = []

    async def __call__(self, uid, *, base_url=None, api_key=None):
        self.calls.append(uid)
        return self.value


class _Manual:
    """假的 `set_manual_disabled`，记下每次调用的参数。"""

    def __init__(self, result=(True, '已通过上游状态位启用', 'ok')):
        self.result = result
        self.calls: list[tuple] = []

    async def __call__(self, uid, disabled, reason='', *, base_url=None, api_key=None):
        self.calls.append((uid, disabled, reason, base_url))
        return self.result


class ReleaseAutoDisableTest(unittest.TestCase):
    """`_release_auto_disable`：只解我们自己停的那一刀。"""

    def _run(self, flags_value, manual=None):
        flags = _Flags(flags_value)
        manual = manual or _Manual()
        with mock.patch.object(wb2api, 'account_flags', flags), \
             mock.patch.object(wb2api, 'set_manual_disabled', manual):
            msg = asyncio.run(accounts._release_auto_disable(UID, base_url=BASE, api_key='k'))
        return msg, flags, manual

    def test_releases_auto_disable(self) -> None:
        """原因正是体检写的那句 → 解除，并给界面一句可读的说明。"""
        msg, _flags, manual = self._run({
            'disabled': False, 'manual_disabled': True,
            'manual_reason': credcheck.AUTO_DISABLE_REASON,
        })
        self.assertEqual(manual.calls, [(UID, False, '', BASE)])
        self.assertIn('放回调度', msg)

    def test_keeps_operator_manual_disable(self) -> None:
        """运维自己写的理由 → 一个字都不动，也不给提示。"""
        msg, _flags, manual = self._run({
            'disabled': False, 'manual_disabled': True,
            'manual_reason': '这个号先停两天，观察限流',
        })
        self.assertEqual(manual.calls, [])
        self.assertEqual(msg, '')

    def test_noop_when_not_disabled(self) -> None:
        """本来就在池子里 → 不调接口。"""
        msg, _flags, manual = self._run({
            'disabled': False, 'manual_disabled': False, 'manual_reason': '',
        })
        self.assertEqual(manual.calls, [])
        self.assertEqual(msg, '')

    def test_silent_when_state_unreadable(self) -> None:
        """上游读不到（还没收录 / 不可达）→ 静默跳过，不报错。"""
        msg, _flags, manual = self._run(None)
        self.assertEqual(manual.calls, [])
        self.assertEqual(msg, '')

    def test_failure_is_reported(self) -> None:
        """解除失败要把上游原话带回去 —— 用户需要知道为什么还红着。"""
        manual = _Manual((False, '上游未启用管理接口（admin.enabled=false 或版本较旧）', 'no_route'))
        msg, _flags, _m = self._run({
            'disabled': False, 'manual_disabled': True,
            'manual_reason': credcheck.AUTO_DISABLE_REASON,
        }, manual=manual)
        self.assertIn('未能解除', msg)
        self.assertIn('admin.enabled', msg)


class LoginClearsCredentialTest(unittest.TestCase):
    """登录落盘时必须清掉旧的体检结论。

    这里用源码断言而不是跑 `_save_and_finish`：那个函数要真的写 auth 文件、
    触发上游重载，搭一整套夹具的成本远高于它带来的信息 —— 而被漏掉的正是
    「有没有这一行调用」本身。
    """

    def test_save_and_finish_clears_credential(self) -> None:
        src = inspect.getsource(accounts._save_and_finish)
        self.assertIn('db.delete_account_credential(str(result[\'uid\']))', src)

    def test_clear_happens_after_file_written(self) -> None:
        """顺序要求：先落盘成功再清结论。反过来会在写盘失败时把结论白白丢掉。"""
        src = inspect.getsource(accounts._save_and_finish)
        written = src.index('write_auth_file')
        cleared = src.index('delete_account_credential')
        self.assertLess(written, cleared)


if __name__ == '__main__':
    unittest.main()