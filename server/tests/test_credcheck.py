"""登录凭证体检（`services/credcheck`）的行为测试。

这一批测的是「**怎么判定才算掉线**」，因为两种误判的代价都很实在：
  · 把一次网络超时记成掉线 → 用户去重新扫码，白白丢掉一个还能用的号；
  · 把腾讯明确回的 401 当「暂时不可用」→ 那个号一直挂着「在线」，每次请求都失败，
    而它往往已经被手动停用、上游 err_total 永远是 0，谁都不会去看它。

持久化那一层（`account_credentials`）也一并钉住：`ok` 存的是 0/1，读出来必须是
bool —— 前端写的是 `credential_ok === false`，拿到 0 就永远不成立。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.services import credcheck


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._db, self._auth = config.DB_PATH, config.AUTH_DIR
        config.DB_PATH = root / 'manager.db'
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir(parents=True, exist_ok=True)
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH, config.AUTH_DIR = self._db, self._auth
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass


class ClassifyTest(unittest.TestCase):
    """判定口径：只有腾讯**明确**拒绝才算掉线。"""

    def test_success_is_ok(self) -> None:
        self.assertEqual(credcheck.classify(True, '好'), 'ok')

    def test_401_html_is_invalid(self) -> None:
        msg = ('上游返回 code=401 <html><head><title>401 Authorization Required</title>'
               '</head></html>')
        self.assertEqual(credcheck.classify(False, msg), 'invalid')

    def test_bare_401_token_markers_are_invalid(self) -> None:
        for msg in ('401 Unauthorized', 'invalid_token', 'token revoked',
                    '{"error":"invalid token"}'):
            with self.subTest(msg=msg):
                self.assertEqual(credcheck.classify(False, msg), 'invalid')

    def test_timeout_is_unknown(self) -> None:
        # 关键回归：超时曾经被写成「掉线」，用户据此重新扫码，丢掉还能用的号
        for msg in ('ConnectTimeout', 'All connection attempts failed',
                    'ProxyError: General SOCKS server failure', '上游返回 code=502'):
            with self.subTest(msg=msg):
                self.assertEqual(credcheck.classify(False, msg), 'unknown')


class ProbePayloadTest(unittest.TestCase):
    def test_maps_nested_auth_file(self) -> None:
        raw = {
            'account': {'uid': 'u1', 'enterpriseId': 'e1'},
            'auth': {'accessToken': 'tok', 'domain': 'copilot.tencent.com', 'realm': 'global'},
            'device_token': 'dt',
            'proxy': 'jp1',
        }
        got = credcheck.probe_payload(raw)
        # 七个「协议字段」按值严格比对。
        self.assertEqual({k: got[k] for k in (
            'access_token', 'uid', 'enterprise_id', 'domain', 'realm',
            'device_token', 'proxy')}, {
            'access_token': 'tok',
            'uid': 'u1',
            'enterprise_id': 'e1',
            'domain': 'copilot.tencent.com',
            'realm': 'global',
            'device_token': 'dt',
            'proxy': 'jp1',
        })
        # 另外三个键必须与 routers/accounts.py::_auth_dict 同构存在——
        # `server/services/tencent.py` 只在 `'_risk_auth_dir' in auth` 时才查
        # `accountrisk.paused(...)`，缺了它面板探测会绕过上游的刷新限流暂停表。
        self.assertIn('nickname', got)
        self.assertIn('proxy_session', got)
        self.assertEqual(got['_risk_auth_dir'], str(config.AUTH_DIR))
        # 传了 directory（多分组探测）时必须用它，而不是默认 auth_dir。
        self.assertEqual(
            credcheck.probe_payload(raw, Path('/tmp/group-auths'))['_risk_auth_dir'],
            str(Path('/tmp/group-auths')))

    def test_tolerates_missing_sections(self) -> None:
        payload = credcheck.probe_payload({})
        self.assertEqual(payload['access_token'], '')
        self.assertIsNone(payload['realm'])


class StorageTest(_DbCase):
    def test_roundtrip_converts_to_bool(self) -> None:
        db.set_account_credential('u1', False, 'code=401')
        got = db.account_credentials()
        self.assertIs(got['u1']['ok'], False)
        self.assertEqual(got['u1']['error'], 'code=401')
        self.assertGreater(got['u1']['checked_at'], 0)

    def test_overwrite_keeps_one_row(self) -> None:
        db.set_account_credential('u1', False, 'code=401')
        db.set_account_credential('u1', True, '')
        got = db.account_credentials()
        self.assertEqual(len(got), 1)
        self.assertIs(got['u1']['ok'], True)

    def test_delete(self) -> None:
        db.set_account_credential('u1', True)
        db.delete_account_credential('u1')
        self.assertEqual(db.account_credentials(), {})

    def test_delete_missing_is_noop(self) -> None:
        db.delete_account_credential('nope')  # 不抛


def _raw(uid: str, nickname: str = '') -> dict:
    return {'account': {'uid': uid, 'nickname': nickname or uid},
            'auth': {'accessToken': 't', 'domain': 'copilot.tencent.com'}}


class VerifyTest(_DbCase, unittest.IsolatedAsyncioTestCase):
    """`verify` 只把**确定**的结果落库，且一个账号炸掉不影响整批。"""

    async def test_records_only_definitive_results(self) -> None:
        answers = {
            'ok1': (True, '好'),
            'dead': (False, '上游返回 code=401 <html>401 Authorization Required</html>'),
            'slow': (False, 'ConnectTimeout'),
        }

        async def fake_probe(payload):  # noqa: ANN001
            return answers[payload['uid']]

        entries = [{'file': f'{u}.json', 'raw': _raw(u)} for u in answers]
        with mock.patch.object(credcheck.tencent, 'probe_account', fake_probe):
            results = await credcheck.verify(entries, concurrency=2)

        stored = db.account_credentials()
        self.assertEqual(set(stored), {'ok1', 'dead'})       # 超时那条不落库
        self.assertIs(stored['ok1']['ok'], True)
        self.assertIs(stored['dead']['ok'], False)
        self.assertEqual({r['uid']: r['status'] for r in results},
                         {'ok1': 'ok', 'dead': 'invalid', 'slow': 'unknown'})

    async def test_probe_exception_does_not_break_batch(self) -> None:
        async def fake_probe(payload):  # noqa: ANN001
            if payload['uid'] == 'boom':
                raise RuntimeError('连接被重置')
            return True, '好'

        entries = [{'file': 'boom.json', 'raw': _raw('boom')},
                   {'file': 'fine.json', 'raw': _raw('fine')}]
        with mock.patch.object(credcheck.tencent, 'probe_account', fake_probe):
            results = await credcheck.verify(entries, concurrency=2)

        self.assertEqual({r['uid']: r['status'] for r in results},
                         {'boom': 'unknown', 'fine': 'ok'})
        self.assertEqual(set(db.account_credentials()), {'fine'})

    async def test_summary_counts_and_names(self) -> None:
        results = [
            {'file': 'a.json', 'uid': 'a', 'nickname': '甲', 'status': 'ok', 'message': ''},
            {'file': 'b.json', 'uid': 'b', 'nickname': '乙', 'status': 'invalid',
             'message': 'code=401'},
            {'file': 'c.json', 'uid': 'c', 'nickname': '丙', 'status': 'unknown',
             'message': 'ConnectTimeout'},
        ]
        summary = credcheck.summarize(results)
        self.assertEqual(
            (summary['total'], summary['ok'], summary['invalid'], summary['unknown']),
            (3, 1, 1, 1),
        )
        self.assertEqual([x['uid'] for x in summary['invalid_accounts']], ['b'])
        self.assertEqual([x['uid'] for x in summary['unknown_accounts']], ['c'])


if __name__ == '__main__':
    unittest.main()
