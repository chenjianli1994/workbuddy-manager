"""账号名显示：把腾讯返回的打码手机号还原成完整号码。

腾讯对「没设过昵称」的账号，`nickname` 就返回打码手机号（`150****9915`），完整
号码只在 accessToken 的 JWT 载荷里（`preferred_username`）。凭证文件里存的也是
打码值，所以面板一路显示打码，用户没法从界面认出这是哪个号。

这里验证边界：能取到 11 位手机号就显示手机号（打码值与自定义昵称都算），
取不到时保留原昵称（邮箱、完整号码、无令牌）。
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
    """display_nickname：令牌里有手机号就用它，否则保留原昵称。"""

    PHONE_TOKEN = _jwt({'preferred_username': '19519750954'})

    def test_masked_phone_is_restored(self) -> None:
        self.assertEqual(
            wb2api.display_nickname('195****0954', self.PHONE_TOKEN), '19519750954')

    def test_custom_nickname_becomes_phone(self) -> None:
        """用户自己设的昵称也换成手机号 —— 昵称看不出是哪个号。

        2026-12-12 用户要求：列表里「皮娃子」「海绵宝宝的菠萝屋」这类自定义昵称
        同样要显示手机号，否则一排号只认得出头像首字。
        """
        for nick in ('岁月静好', '皮娃子', '姐姐1', '海绵宝宝的菠萝屋'):
            with self.subTest(nick=nick):
                self.assertEqual(
                    wb2api.display_nickname(nick, self.PHONE_TOKEN), '19519750954')

    def test_custom_nickname_kept_when_no_phone(self) -> None:
        """取不到手机号时自定义昵称原样保留，不能被空串吞掉。"""
        for nick in ('岁月静好', '皮娃子'):
            with self.subTest(nick=nick):
                self.assertEqual(wb2api.display_nickname(nick, ''), nick)

    def test_full_phone_untouched(self) -> None:
        self.assertEqual(
            wb2api.display_nickname('19519750954', self.PHONE_TOKEN), '19519750954')

    def test_email_untouched(self) -> None:
        tok = _jwt({'preferred_username': 'a@gmail.com'})
        self.assertEqual(wb2api.display_nickname('a@gmail.com', tok), 'a@gmail.com')

    def test_masked_but_no_phone_keeps_original(self) -> None:
        """令牌里取不到完整号码时保留原值（打码值或自定义昵称）。"""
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
