"""账号名显示：把腾讯返回的打码手机号还原成完整号码。

腾讯对「没设过昵称」的账号，`nickname` 就返回打码手机号（`150****9915`），完整
号码只在 accessToken 的 JWT 载荷里（`preferred_username`）。凭证文件里存的也是
打码值，所以面板一路显示打码，用户没法从界面认出这是哪个号。

这里验证三条边界：只还原真打码的、自定义昵称/邮箱/完整号码一律不动。
"""
from __future__ import annotations

import base64
import json
import unittest

from server.services import wb2api


def _jwt(payload: dict) -> str:
    """造一个只含载荷的假 JWT（签名段随便给，解码不验签）。"""
    body = base64.urlsafe_b64encode(
        json.dumps(payload).encode('utf-8')).decode('ascii').rstrip('=')
    return f'header.{body}.signature'


class PhoneFromTokenTest(unittest.TestCase):
    def test_reads_china_mobile_from_preferred_username(self) -> None:
        tok = _jwt({'preferred_username': '19519750954', 'sub': 'u1'})
        self.assertEqual(wb2api.phone_from_token(tok), '19519750954')

    def test_rejects_email_username(self) -> None:
        """国际版账号的 preferred_username 是邮箱，绝不能当手机号。"""
        tok = _jwt({'preferred_username': 'chenjianli1994@gmail.com'})
        self.assertEqual(wb2api.phone_from_token(tok), '')

    def test_rejects_non_mobile_digits(self) -> None:
        """长度或号段不对的数字也不认（假号、工号之类）。"""
        for bad in ('1951975095', '195197509544', '12519750954', '21951975095'):
            with self.subTest(bad=bad):
                self.assertEqual(
                    wb2api.phone_from_token(_jwt({'preferred_username': bad})), '')

    def test_undecodable_token_returns_empty(self) -> None:
        for bad in ('', 'not-a-jwt', 'a.b', 'a.!!!.c'):
            with self.subTest(bad=bad):
                self.assertEqual(wb2api.phone_from_token(bad), '')

    def test_missing_username_returns_empty(self) -> None:
        self.assertEqual(wb2api.phone_from_token(_jwt({'sub': 'u1'})), '')


class DisplayNicknameTest(unittest.TestCase):
    """display_nickname 只动「昵称本身是打码手机号」这一种。"""

    PHONE_TOKEN = _jwt({'preferred_username': '19519750954'})

    def test_masked_phone_is_restored(self) -> None:
        self.assertEqual(
            wb2api.display_nickname('195****0954', self.PHONE_TOKEN), '19519750954')

    def test_custom_nickname_untouched(self) -> None:
        """用户自己设的昵称不含 `****`，原样返回（哪怕令牌里有手机号）。"""
        for nick in ('岁月静好', '皮娃子', '姐姐1'):
            with self.subTest(nick=nick):
                self.assertEqual(wb2api.display_nickname(nick, self.PHONE_TOKEN), nick)

    def test_full_phone_untouched(self) -> None:
        self.assertEqual(
            wb2api.display_nickname('19519750954', self.PHONE_TOKEN), '19519750954')

    def test_email_untouched(self) -> None:
        tok = _jwt({'preferred_username': 'a@gmail.com'})
        self.assertEqual(wb2api.display_nickname('a@gmail.com', tok), 'a@gmail.com')

    def test_masked_but_no_phone_keeps_original(self) -> None:
        """令牌里取不到完整号码时保留打码值 —— 退回打码总比显示「未命名」强。"""
        self.assertEqual(wb2api.display_nickname('195****0954', ''), '195****0954')
        tok = _jwt({'preferred_username': 'a@gmail.com'})
        self.assertEqual(wb2api.display_nickname('195****0954', tok), '195****0954')

    def test_empty_nickname_falls_back_to_unnamed(self) -> None:
        self.assertEqual(wb2api.display_nickname('', ''), '未命名')
        self.assertEqual(wb2api.display_nickname(None, ''), '未命名')

    def test_masked_email_prefix_not_mistaken(self) -> None:
        """邮箱也可能被打码（`abc***@gmail.com`），但没有手机号可还原时不动。"""
        self.assertEqual(
            wb2api.display_nickname('abc***@gmail.com', ''), 'abc***@gmail.com')


if __name__ == '__main__':
    unittest.main()
