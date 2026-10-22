"""面板侧出口线路总开关（`config.ACCOUNT_PROXY_ENABLED`）的行为。

2026-10-23 起临时关闭：签到 / 刷新 token / 扫码登录 / 余额查询这些面板自己发往腾讯的
请求一律直连，不再经过 jp1..jp6 / sg1 / sg2。

背景（实测）：8 条线路里 jp3 TLS 握手超时、jp4 的 SOCKS 直接回 `reply=1`、
jp1/jp6 握手 7~14s，而签到/刷新的 connect 超时只有 5 秒（`services/tencent.py`），
于是「一键签到」「刷新 token」成片失败，日志全是 `ConnectTimeout` /
`General SOCKS server failure`；cn 号直连 `copilot.tencent.com` 只要 ~120ms，
绕线路纯属多一层故障面。

注意：**上游那份不动**。`workbuddy2api/config.json` 的 `proxies` 段与 auth 文件里的
`proxy` 字段是国际版模型流量的出口链（直连 `www.workbuddy.ai` 会握手超时），与面板
这套是两条独立的链。本文件的断言只覆盖面板侧。
"""
import unittest
from unittest import mock

from server import config


class ProxySwitchTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, config, 'ACCOUNT_PROXY_ENABLED',
                        config.ACCOUNT_PROXY_ENABLED)

    def test_disabled_short_circuits_policy(self):
        """开关关掉时根本不进策略层：绑定线路、代理池、全局代理都不看。"""
        config.ACCOUNT_PROXY_ENABLED = False
        with mock.patch.object(
            config, 'resolve_account_proxy', return_value='socks5://1.2.3.4:1080',
        ) as spy:
            self.assertIsNone(config.account_proxy({'proxy': 'route-a'}))
            spy.assert_not_called()

    def test_disabled_tolerates_unknown_route(self):
        """关掉之后，坏掉的绑定不能再把签到/刷新带崩。

        以前 `resolve_account_proxy` 对不存在的线路直接抛 ValueError，一个残留的
        线路名就足以让这个号的签到与刷新永久失败 —— 这正是当时的现场表现。
        """
        config.ACCOUNT_PROXY_ENABLED = False
        with mock.patch.object(config, 'proxy_routes', return_value={}):
            self.assertIsNone(config.account_proxy({'proxy': 'ghost'}))

    def test_enabled_uses_policy(self):
        config.ACCOUNT_PROXY_ENABLED = True
        with mock.patch.object(
            config, 'resolve_account_proxy', return_value='socks5://1.2.3.4:1080',
        ):
            self.assertEqual(config.account_proxy({'proxy': 'route-a'}),
                             'socks5://1.2.3.4:1080')

    def test_policy_still_raises_for_unknown_route(self):
        """策略层本身没被改坏：开关打开时，绑定不存在的线路依旧要报错。"""
        config.ACCOUNT_PROXY_ENABLED = True
        with mock.patch.object(config, 'proxy_routes', return_value={}):
            with self.assertRaises(ValueError):
                config.resolve_account_proxy({'proxy': 'ghost'})

    def test_api_advertises_switch(self):
        """/api/proxies 必须把开关带出去，前端靠它决定整列渲不渲染。"""
        from server.routers import accounts as accounts_router

        config.ACCOUNT_PROXY_ENABLED = False
        self.assertIs(accounts_router.available_proxies({})['enabled'], False)
        config.ACCOUNT_PROXY_ENABLED = True
        self.assertIs(accounts_router.available_proxies({})['enabled'], True)


if __name__ == '__main__':
    unittest.main()
