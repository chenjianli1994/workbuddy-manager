"""账号导入（JSON 文件）：解析、归一化与落盘。

## 钉住的问题

面板原先只有「扫码添加」一条纳号路径。手里已经有一批凭证时（`auto_take`
这类工具导出的 JSON），用户唯一的办法是逐个重新扫码 —— 而凭证本来就在。
本功能补上文件导入，这里锁住它最容易出错的几处：

  1. **有效期只能自己推**：`auto_take` 的导出里没有 `expires_at`，而面板的
     有效期进度条与自动续期都靠它。取 accessToken 的 JWT `exp`——取不到就
     **拒绝这一条**，不能写一个有效期未知的账号（它看起来永远健康）。
  2. **版本按发证站判**：决定端点的是这张凭证能被哪个站接受，不是用户所在地。
     `copilot.tencent.com` → cn，`*.workbuddy.ai` / `www.codebuddy.ai` → global。
     `copilot.tencent.com` 的 domain 要留空（与 login.sh / 扫码路径一致）。
  3. **一个坏条目不能连累同批的好账号**：结果按文件给，错误指明第几条。
  4. **落盘唯一走 `tencent.write_auth_file`**：uid 字符集校验与目录穿越防护
     都在那条路径上，导入不能另开一条绕过它。

## 判据

断言尽量落在**可观测的产物**上（磁盘上的文件内容、接口返回、账号列表），
而不是内部函数调用：`normalize` 的中间结果只是手段，用户看到的是文件与列表。
"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.services import acctimport  # noqa: E402

NOW = int(time.time())
CN_ISS = 'https://copilot.tencent.com/auth/realms/copilot'
WORKBUDDY_ISS = 'https://www.workbuddy.ai/auth/realms/copilot'
CODEBUDDY_INTL_ISS = 'https://www.codebuddy.ai/auth/realms/copilot'
UID = '5cadcf5d-3bb2-4e3c-8b62-9ca90a1c9acf'


def _seg(obj: dict) -> str:
    raw = json.dumps(obj, separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def jwt(iss: str, exp: int = NOW + 3600, iat: int = NOW - 60) -> str:
    """造一个载荷可读的 JWT（服务端不验签，只解载荷，签名段随便给）。"""
    return f'{_seg({"alg": "RS256"})}.{_seg({"iss": iss, "iat": iat, "exp": exp})}.sig'


def entry(uid: str = UID, **overrides) -> dict:
    """`auto_take` 导出的一条（snake_case、无有效期、无 domain）。"""
    base = {
        'access_token': jwt(CN_ISS),
        'refresh_token': f'refresh-{uid}',
        'uid': uid,
        'phone': '19232311754',
        'nickname': '岁月静好',
        'created_at': NOW - 3600,
        'source': 'auto_take',
    }
    base.update(overrides)
    return base


def payload(*entries, name: str = '19232311754.json') -> list:
    return [{'name': name, 'content': json.dumps(list(entries), ensure_ascii=False)}]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self._orig = config.AUTH_DIR
        config.AUTH_DIR = self.dir

    def tearDown(self) -> None:
        config.AUTH_DIR = self._orig
        self._tmp.cleanup()

    def written(self, uid: str = UID) -> dict:
        path = self.dir / f'workbuddy-{uid}.json'
        self.assertTrue(path.is_file(), f'没有写出 {path.name}')
        return json.loads(path.read_text(encoding='utf-8'))


class NormalizeTest(Base):
    """归一化：把导出格式翻成上游 auth 文件（断言落在磁盘上的文件内容）。"""

    def test_autotake_entry_written_in_upstream_shape(self) -> None:
        out = acctimport.import_files(payload(entry()))

        self.assertEqual((out['total'], out['ok'], out['failed']), (1, 1, 0))
        self.assertEqual((out['added'], out['updated']), (1, 0))
        doc = self.written()
        self.assertEqual(doc['account'], {'uid': UID, 'enterpriseId': '', 'nickname': '岁月静好'})
        # expiresAt 来自 accessToken 的 exp（导出里没有这个字段）
        self.assertEqual(doc['auth']['expiresAt'], NOW + 3600)
        self.assertEqual(doc['auth']['accessToken'], entry()['access_token'])
        self.assertEqual(doc['auth']['refreshToken'], f'refresh-{UID}')
        # CN 插件凭证：domain 留空、realm=cn（与 login.sh / 扫码路径一致）
        self.assertEqual(doc['auth']['domain'], '')
        self.assertEqual(doc['auth']['realm'], 'cn')

    def test_phone_is_used_as_nickname_when_missing(self) -> None:
        """没有昵称就用手机号：否则列表里一行「没有名字」，认不出是哪个号。"""
        item = entry()
        item.pop('nickname')
        acctimport.import_files(payload(item))
        self.assertEqual(self.written()['account']['nickname'], '19232311754')

    def test_single_object_file_is_accepted(self) -> None:
        files = [{'name': 'one.json', 'content': json.dumps(entry())}]
        out = acctimport.import_files(files)
        self.assertEqual(out['added'], 1)

    def test_camel_case_keys_are_accepted(self) -> None:
        """官方插件 / .info 那种 camelCase 也要认（用户手里两种都可能）。"""
        item = {
            'accessToken': jwt(CN_ISS),
            'refreshToken': 'r',
            'uid': UID,
            'nickname': '甲',
            'enterpriseId': 'ent-1',
        }
        acctimport.import_files(payload(item))
        doc = self.written()
        self.assertEqual(doc['auth']['accessToken'], item['accessToken'])
        self.assertEqual(doc['account']['enterpriseId'], 'ent-1')

    def test_explicit_expires_at_milliseconds_converted(self) -> None:
        """文件里给的是毫秒（.info 那类）→ 必须落成秒，否则过期时间差 1000 倍。"""
        item = entry(expires_at=(NOW + 7200) * 1000)
        item.pop('access_token')
        item['access_token'] = jwt(CN_ISS)  # exp 仍可解出，但显式值优先
        acctimport.import_files(payload(item))
        self.assertEqual(self.written()['auth']['expiresAt'], NOW + 7200)

    def test_global_issuer_maps_to_global_realm(self) -> None:
        acctimport.import_files(payload(entry(access_token=jwt(WORKBUDDY_ISS))))
        doc = self.written()
        self.assertEqual(doc['auth']['realm'], 'global')
        self.assertEqual(doc['auth']['domain'], 'www.workbuddy.ai')

    def test_codebuddy_intl_issuer_is_global(self) -> None:
        """国际 CodeBuddy（codebuddy.ai）也是国际版产品，别归到国内池里。"""
        acctimport.import_files(payload(entry(access_token=jwt(CODEBUDDY_INTL_ISS))))
        doc = self.written()
        self.assertEqual(doc['auth']['realm'], 'global')
        self.assertEqual(doc['auth']['domain'], 'www.codebuddy.ai')

    def test_explicit_realm_and_domain_win(self) -> None:
        item = entry(realm='global', domain='www.codebuddy.cn')
        acctimport.import_files(payload(item))
        doc = self.written()
        self.assertEqual(doc['auth']['realm'], 'global')
        self.assertEqual(doc['auth']['domain'], 'www.codebuddy.cn')

    def test_expired_token_imported_with_warning(self) -> None:
        """过期凭证仍可纳管（refreshToken 还能换新），但必须提示用户。"""
        item = entry(access_token=jwt(CN_ISS, exp=NOW - 10, iat=NOW - 7200))
        out = acctimport.import_files(payload(item))
        self.assertEqual(out['added'], 1)
        warning = out['files'][0]['accounts'][0]['warning']
        self.assertIn('刷新', warning)

    def test_reimport_overwrites_same_uid(self) -> None:
        """再导一次是「覆盖」而不是「又多一个」：文件名按 uid 收敛。"""
        acctimport.import_files(payload(entry()))
        out = acctimport.import_files(payload(entry(refresh_token='new-refresh')))
        self.assertEqual((out['added'], out['updated']), (0, 1))
        self.assertEqual(self.written()['auth']['refreshToken'], 'new-refresh')
        self.assertEqual(len(list(self.dir.glob('*.json'))), 1)

    def test_multiple_accounts_in_one_file(self) -> None:
        other = 'c0d7e142-ff93-4b41-8404-afd599024b00'
        out = acctimport.import_files(payload(entry(), entry(uid=other, nickname='皮娃子')))
        self.assertEqual((out['added'], out['ok']), (2, 1))
        self.assertEqual(self.written(other)['account']['nickname'], '皮娃子')


class RejectTest(Base):
    """拒收：错误必须说清是哪一条、缺什么，且**不留下半个账号**。"""

    def test_missing_refresh_token_rejected(self) -> None:
        item = entry()
        item.pop('refresh_token')
        out = acctimport.import_files(payload(item))
        self.assertEqual((out['added'], out['ok']), (0, 0))
        self.assertIn('refresh_token', out['files'][0]['error'])
        self.assertEqual(list(self.dir.glob('*.json')), [])

    def test_missing_access_token_rejected(self) -> None:
        item = entry()
        item.pop('access_token')
        out = acctimport.import_files(payload(item))
        self.assertIn('access_token', out['files'][0]['error'])
        self.assertEqual(list(self.dir.glob('*.json')), [])

    def test_missing_uid_rejected(self) -> None:
        item = entry()
        item.pop('uid')
        out = acctimport.import_files(payload(item))
        self.assertIn('uid', out['files'][0]['error'])

    def test_undecodable_token_without_expiry_rejected(self) -> None:
        """既不是 JWT、又没写 expires_at → 有效期无从推断，明确拒绝。"""
        item = entry(access_token='not-a-jwt')
        out = acctimport.import_files(payload(item))
        self.assertIn('有效期', out['files'][0]['error'])
        self.assertEqual(list(self.dir.glob('*.json')), [])

    def test_bad_json_reported(self) -> None:
        out = acctimport.import_files([{'name': 'broken.json', 'content': '{not json'}])
        self.assertIn('JSON', out['files'][0]['error'])
        self.assertEqual(out['failed'], 1)

    def test_scalar_top_level_rejected(self) -> None:
        out = acctimport.import_files([{'name': 'x.json', 'content': '42'}])
        self.assertIn('数组', out['files'][0]['error'])

    def test_uid_path_traversal_rejected(self) -> None:
        """uid 来自文件（外部输入），不能成为写文件的路径穿越入口。"""
        item = entry(uid='../../escape')
        out = acctimport.import_files(payload(item))
        self.assertEqual(out['files'][0]['accounts'], [])
        self.assertIn('uid', out['files'][0]['error'])
        # 账号目录里一个文件都不该有（穿越成功的话会写到目录外或写成怪名字）
        self.assertEqual(list(self.dir.glob('*')), [])

    def test_partial_failure_keeps_good_account(self) -> None:
        """一个文件里混着坏条目：好的照样纳管，坏的在错误里说清第几条。"""
        bad = entry(uid='bbbb2222-0000-0000-0000-000000000002')
        bad.pop('refresh_token')
        out = acctimport.import_files(payload(entry(), bad))
        result = out['files'][0]
        self.assertEqual((result['added'], result['ok'], out['failed']), (1, 0, 1))
        self.assertIn('第 2 条', result['error'])
        self.assertEqual([a['uid'] for a in result['accounts']], [UID])
        self.assertTrue((self.dir / f'workbuddy-{UID}.json').is_file())

    def test_oversized_file_rejected(self) -> None:
        big = [{'name': 'big.json', 'content': 'x' * (acctimport.MAX_FILE_BYTES + 1)}]
        out = acctimport.import_files(big)
        self.assertIn('KiB', out['files'][0]['error'])

    def test_too_many_files_rejected(self) -> None:
        files = [{'name': f'{i}.json', 'content': '[]'} for i in range(acctimport.MAX_FILES + 1)]
        with self.assertRaises(acctimport.ImportRejected):
            acctimport.import_files(files)

    def test_empty_payload_rejected(self) -> None:
        with self.assertRaises(acctimport.ImportRejected):
            acctimport.import_files([])

    def test_empty_array_reported(self) -> None:
        out = acctimport.import_files([{'name': 'empty.json', 'content': '[]'}])
        self.assertIn('没有账号', out['files'][0]['error'])


class ApiTest(unittest.TestCase):
    """接口层：权限、形状校验，以及「导入的账号真的出现在账号列表里」。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig = (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE)
        config.AUTH_DIR = root / 'auths'
        config.DB_PATH = root / 'm.db'
        config.USERS_FILE = root / 'users.json'

        from server import db, security
        db._conn = None
        db.connect()
        self._db = db
        security.save_users({'secret': 'S' * 32, 'users': [
            {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('p')},
            {'username': 'viewer', 'role': 'viewer', 'pwd_hash': security.make_hash('p')},
        ], 'api_keys': []})

        from fastapi.testclient import TestClient
        from server.main import app
        self.c = TestClient(app)

    def tearDown(self) -> None:
        if self._db._conn is not None:
            self._db._conn.close()
        self._db._conn = None
        config.AUTH_DIR, config.DB_PATH, config.USERS_FILE = self._orig
        self._tmp.cleanup()

    def _login(self, username: str) -> None:
        self.assertEqual(
            self.c.post('/api/login', json={'username': username, 'password': 'p'}).status_code, 200)

    def test_import_then_account_appears_in_list(self) -> None:
        """可观测口径：导完之后账号**出现在账号列表里**（用户要看到的就是这个）。"""
        self._login('admin')
        body = {'files': payload(entry())}
        with mock.patch('server.services.reload.request_reload_or_restart') as reload_mock, \
                mock.patch('server.services.wb2api.get_status', new=mock.AsyncMock(return_value={})):
            resp = self.c.post('/api/accounts/import', json=body)
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            self.assertEqual((data['added'], data['failed']), (1, 0))
            # 上游加载是**后台**动作，但必须被请求过：否则账号在池里不存在
            reload_mock.assert_called_once()

            listing = self.c.get('/api/accounts')
        self.assertEqual(listing.status_code, 200, listing.text)
        accounts = listing.json()['accounts']
        self.assertEqual([a['uid'] for a in accounts], [UID])
        self.assertEqual(accounts[0]['realm'], 'cn')
        self.assertEqual(accounts[0]['nickname'], '岁月静好')

    def test_viewer_cannot_import(self) -> None:
        self._login('viewer')
        resp = self.c.post('/api/accounts/import', json={'files': payload(entry())})
        self.assertEqual(resp.status_code, 403)

    def test_bad_payload_shapes(self) -> None:
        self._login('admin')
        # 载荷不是对象（数组/字符串/数字）：FastAPI 的 body 类型校验直接 422，
        # 路由函数不会被调用
        for body in ([], 'nope', 42):
            resp = self.c.post('/api/accounts/import', json=body)
            self.assertEqual(resp.status_code, 422, f'{body!r} → {resp.status_code}')
        # files 不是数组：本端的形状校验，明确 400
        resp = self.c.post('/api/accounts/import', json={'files': 'nope'})
        self.assertEqual(resp.status_code, 400, resp.text)
        # 文件条目缺 content：逐文件报告（其余文件不受影响）
        resp = self.c.post('/api/accounts/import', json={'files': [{'name': 'x.json'}]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn('文本', resp.json()['files'][0]['error'])


if __name__ == '__main__':
    unittest.main()
