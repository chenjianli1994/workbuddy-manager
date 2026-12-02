"""账号列表「权重」列：上游 /status 的 pick_score 必须原样透传。

为什么值得钉住：`merge_pool_status` 是**逐字段白名单**式的合并（每加一个上游字段
都要在这里写一行），漏写不会报错 —— 前端只是永远显示「—」，看起来像上游没给。
本轮就踩过一次：上游 `/status` 已经 29/29 有 `pick_score`，面板列表里却是 0/29，
因为合并在白名单里没有它。

第二个要钉的是「没有」与「为 0」的区别：不在池里的号、或上游没给这个字段时，
这里是 `None` 而不是 `0`。0 分是一个真实存在且很糟的分数（余额耗尽 + 无到期档），
拿它代表「不知道」会让用户以为这个号被彻底放弃了。
"""

import unittest
from unittest import mock

from server.services import wb2api

UID_A = 'aaaaaaaa-1111-2222-3333-444444444444'
UID_B = 'bbbbbbbb-1111-2222-3333-444444444444'
UID_C = 'cccccccc-1111-2222-3333-444444444444'


def _accounts():
    return [
        {'uid': UID_A, 'nickname': '甲号'},
        {'uid': UID_B, 'nickname': '乙号'},
        {'uid': UID_C, 'nickname': '丙号'},
    ]


class MergePickScoreTest(unittest.TestCase):
    def _merge(self, status_accounts):
        accounts = _accounts()
        status = {'accounts': status_accounts}
        with mock.patch.object(wb2api, '_session_dead_cached', return_value=set()):
            wb2api.merge_pool_status(accounts, status)
        return accounts

    def test_pick_score_is_passed_through(self):
        rows = self._merge([
            {'uid': UID_A, 'credits': 1000, 'pick_score': 21.43},
            {'uid': UID_B, 'credits': 500, 'pick_score': 6.31},
        ])
        self.assertEqual(rows[0]['pick_score'], 21.43)
        self.assertEqual(rows[1]['pick_score'], 6.31)

    def test_zero_score_stays_zero_not_none(self):
        """0 分是一个真实分数（余额耗尽），不能被当成「没有」抹成 None。"""
        rows = self._merge([
            {'uid': UID_A, 'credits': 0, 'pick_score': 0},
            {'uid': UID_B, 'credits': 500, 'pick_score': 15.4},
        ])
        self.assertEqual(rows[0]['pick_score'], 0)
        self.assertIsNotNone(rows[0]['pick_score'])

    def test_missing_field_becomes_none(self):
        """上游没给这个字段（旧版二进制）时是 None，交给前端显示 —。"""
        rows = self._merge([{'uid': UID_A, 'credits': 1000}])
        self.assertIsNone(rows[0]['pick_score'])

    def test_account_outside_pool_has_no_score(self):
        """上游没加载这个号：整个分支 continue 掉，不该凭空造一个 0 分。"""
        rows = self._merge([{'uid': UID_A, 'credits': 1000, 'pick_score': 21.4}])
        self.assertEqual(rows[0]['pick_score'], 21.4)
        self.assertNotIn('pick_score', rows[2])
        self.assertFalse(rows[2]['in_pool'])

    def test_score_survives_disabled_account(self):
        """停用号也有分 —— 它不进池是健康检查挡的，不是分数为 0。"""
        rows = self._merge([
            {'uid': UID_B, 'credits': 500, 'pick_score': 11.0,
             'disabled': True, 'disabled_reason': '12153 session dead'},
        ])
        self.assertTrue(rows[1]['disabled'])
        self.assertEqual(rows[1]['pick_score'], 11.0)


if __name__ == '__main__':
    unittest.main()
