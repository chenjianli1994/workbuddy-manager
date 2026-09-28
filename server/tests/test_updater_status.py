"""更新状态判定的回归测试。

背景：管理端更新最后一步是 `systemctl restart`，而 systemd 默认
KillMode=control-group 会把更新进程（连同一个 cgroup 里的所有进程）一起终止。
旧逻辑一看到「标记运行中但进程没了」就判为「异常中断」，
于是更新明明成功、界面却显示「更新未完成」。

这里覆盖两条判定证据：
  1. 状态里记了目标版本，且已部署版本等于它
  2. 日志里出现「管理端已更新到 X，重启服务以生效」且 X 等于已部署版本

运行：python -m unittest discover -s server/tests -t . -v
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import updater  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]


class UpdateLanded(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = updater.current_version

    def tearDown(self) -> None:
        updater.current_version = self._orig

    def _at(self, version: str) -> None:
        updater.current_version = lambda: version  # type: ignore[assignment]

    def test_target_version_matches(self) -> None:
        self._at('v1.0.5')
        self.assertTrue(updater._update_landed({'target_version': '1.0.5', 'logs': []}))

    def test_target_version_mismatch(self) -> None:
        self._at('v1.0.4')
        self.assertFalse(updater._update_landed({'target_version': '1.0.5', 'logs': []}))

    def test_legacy_worker_without_target_version_uses_log(self) -> None:
        """旧版脚本不写 target_version，靠日志行兜底（过渡兼容）。"""
        self._at('v1.0.5')
        status = {
            'target_version': '',
            'logs': [
                {'text': '== 更新管理端 =='},
                {'text': '管理端已更新到 v1.0.5，重启服务以生效'},
                {'text': '$ systemctl restart workbuddy-web'},
            ],
        }
        self.assertTrue(updater._update_landed(status))

    def test_log_version_does_not_match_current(self) -> None:
        """日志说更新到了 X，但磁盘上还是旧版本 → 仍算失败。"""
        self._at('v1.0.4')
        status = {
            'logs': [{'text': '管理端已更新到 v1.0.5，重启服务以生效'}],
        }
        self.assertFalse(updater._update_landed(status))

    def test_no_evidence_is_failure(self) -> None:
        self._at('v1.0.4')
        self.assertFalse(updater._update_landed({'logs': []}))


class VersionCompare(unittest.TestCase):
    """版本比较必须是「严格更新」，否则回滚场景会冒出降级提示。

    真实事故：更新到 v1.0.5 后，6 小时缓存里还存着 v1.0.4，
    旧逻辑用「不相等」判断，于是界面显示「管理端：v1.0.5 → v1.0.4」。
    """

    def test_newer_detected(self) -> None:
        for remote, current in [
            ('v1.0.5', 'v1.0.4'),
            ('1.0.10', '1.0.9'),   # 数字段按数值比，不能按字符串
            ('v1.1.0', 'v1.0.99'),
            ('v2.0.0', 'v1.99.99'),
            ('v1.0.1', 'v1.0'),
        ]:
            self.assertTrue(updater._version_newer(remote, current), f'{remote} > {current}')

    def test_equal_is_not_an_update(self) -> None:
        for a, b in [('v1.0.5', '1.0.5'), ('1.0.5', 'v1.0.5'), ('v1.0', 'v1.0.0')]:
            self.assertFalse(updater._version_newer(a, b), f'{a} == {b}')

    def test_older_is_not_an_update(self) -> None:
        """降级（当前版本领先于远端）不能提示更新——这就是本次事故。"""
        for remote, current in [
            ('v1.0.4', 'v1.0.5'),
            ('v1.0.9', 'v1.0.10'),
            ('v1.0', 'v1.1'),
        ]:
            self.assertFalse(updater._version_newer(remote, current), f'{remote} < {current}')

    def test_unparseable_never_claims_update(self) -> None:
        self.assertFalse(updater._version_newer('latest', 'v1.0.5'))
        self.assertFalse(updater._version_newer('v1.0.5', 'unknown'))
        self.assertFalse(updater._version_newer('', 'v1.0.5'))

    def test_prerelease_suffix_ignored(self) -> None:
        self.assertTrue(updater._version_newer('v1.0.6-rc1', 'v1.0.5'))
        self.assertFalse(updater._version_newer('v1.0.5-rc1', 'v1.0.5'))


class UpstreamChanges(unittest.TestCase):
    """上游「领先多少个提交 + 逐条说明」的解析。

    动机：原先只显示最新一条提交，看不出这批更新累积了几处改动，
    也分不出是功能还是修复（用户明确问过「上游更新了什么」）。
    """

    def setUp(self) -> None:
        self._orig = updater._gh_get

    def tearDown(self) -> None:
        updater._gh_get = self._orig

    def _fake(self, payload, raises=None):
        def _get(url, timeout=15):
            if raises:
                raise raises
            return payload
        updater._gh_get = _get  # type: ignore[assignment]

    def _compare(self, commits, ahead=None, total=None):
        return {
            'ahead_by': ahead if ahead is not None else len(commits),
            'total_commits': total if total is not None else len(commits),
            'commits': commits,
        }

    @staticmethod
    def _c(sha, msg, date='2026-09-13T08:00:00Z'):
        return {'sha': sha, 'commit': {'message': msg, 'committer': {'date': date}}}

    def test_parses_ahead_and_subjects(self) -> None:
        self._fake(self._compare([
            self._c('a' * 40, 'fix: 修复一' + chr(10) + chr(10) + '详细说明'),
            self._c('b' * 40, 'feat: 新功能'),
        ]))
        r = updater._fetch_upstream_changes('o/r', 'x' * 40, 'y' * 40)
        self.assertEqual(r['ahead'], 2)
        self.assertEqual(len(r['changes']), 2)
        # 最新的在前
        self.assertTrue(r['changes'][0]['sha'].startswith('b'))
        # 只取首行
        self.assertEqual(r['changes'][1]['subject'], 'fix: 修复一')

    def test_changes_capped(self) -> None:
        commits = [self._c(f'{i:040x}', f'c{i}') for i in range(30)]
        self._fake(self._compare(commits, ahead=30, total=30))
        r = updater._fetch_upstream_changes('o/r', 'x' * 40, 'y' * 40)
        self.assertEqual(len(r['changes']), updater._CHANGES_LIMIT)
        self.assertTrue(r['truncated'], '超出上限应标记截断')

    def test_same_sha_short_circuits(self) -> None:
        """同一版本不必请求 compare。"""
        self._fake({'commits': []})
        r = updater._fetch_upstream_changes('o/r', 'a' * 40, 'a' * 40)
        self.assertEqual(r['ahead'], 0)
        self.assertEqual(r['changes'], [])

    def test_network_error_degrades_silently(self) -> None:
        """拿不到变更列表不能影响版本检测本身。"""
        self._fake(None, raises=RuntimeError('boom'))
        r = updater._fetch_upstream_changes('o/r', 'x' * 40, 'y' * 40)
        self.assertEqual(r['ahead'], 0)
        self.assertEqual(r['changes'], [])

    def test_malformed_payload_is_safe(self) -> None:
        for payload in ({}, {'commits': None}, {'commits': 'x'}, []):
            self._fake(payload)
            r = updater._fetch_upstream_changes('o/r', 'x' * 40, 'y' * 40)
            self.assertIsInstance(r['changes'], list)

    def test_missing_sha_returns_empty(self) -> None:
        self._fake({'commits': []})
        self.assertEqual(updater._fetch_upstream_changes('o/r', '', 'y' * 40)['ahead'], 0)


if __name__ == '__main__':
    unittest.main()

class GithubApiAuth(unittest.TestCase):
    """GitHub API 的认证与错误文案。

    为什么值得钉：未认证只有 **60 次/小时/IP**，实测撞到 403
    （`API rate limit exceeded for <ip>`）后，界面只能拿上一次缓存的结果显示，
    而 403 有「限流」与「没权限」两种含义 —— 用户需要知道该等一会儿还是去配 token。
    """

    def setUp(self) -> None:
        self._orig_urlopen = updater.urllib.request.urlopen
        self._orig_env = {k: updater.os.environ.get(k) for k in
                          ('WB_GITHUB_TOKEN', 'GITHUB_TOKEN')}

    def tearDown(self) -> None:
        updater.urllib.request.urlopen = self._orig_urlopen
        for k, v in self._orig_env.items():
            if v is None:
                updater.os.environ.pop(k, None)
            else:
                updater.os.environ[k] = v

    def _capture(self) -> dict:
        """替换 urlopen，返回它收到的 Request 头。"""
        seen: dict = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"tag_name": "v1.2.3"}'

        def fake(req, timeout=None):  # type: ignore[no-untyped-def]
            seen['headers'] = {k.lower(): v for k, v in req.header_items()}
            seen['url'] = req.full_url
            return _Resp()

        updater.urllib.request.urlopen = fake  # type: ignore[assignment]
        return seen

    def test_token_sent_when_configured(self) -> None:
        updater.os.environ['WB_GITHUB_TOKEN'] = 'ghp_demo'
        seen = self._capture()
        updater._gh_get('https://api.github.com/repos/x/y/releases/latest')
        self.assertEqual(seen['headers'].get('authorization'), 'Bearer ghp_demo')

    def test_no_auth_header_without_token(self) -> None:
        updater.os.environ.pop('WB_GITHUB_TOKEN', None)
        updater.os.environ.pop('GITHUB_TOKEN', None)
        seen = self._capture()
        updater._gh_get('https://api.github.com/repos/x/y/releases/latest')
        self.assertNotIn('authorization', seen['headers'],
                         '没配 token 时不该编一个空 Authorization 头')

    def test_github_token_env_fallback(self) -> None:
        """也认标准的 GITHUB_TOKEN（CI/服务器上通常已经有这个变量）。"""
        updater.os.environ.pop('WB_GITHUB_TOKEN', None)
        updater.os.environ['GITHUB_TOKEN'] = 'ghs_ci'
        seen = self._capture()
        updater._gh_get('https://api.github.com/repos/x/y/releases/latest')
        self.assertEqual(seen['headers'].get('authorization'), 'Bearer ghs_ci')

    def test_403_message_says_rate_limit_and_token(self) -> None:
        """403 不能只说「HTTP 403」：那看不出是限流还是没权限、更不知道怎么修。"""
        import urllib.error
        msg = updater._gh_error_text(urllib.error.HTTPError(
            'https://api.github.com/x', 403, 'Forbidden', {}, None))
        self.assertIn('403', msg)
        self.assertIn('WB_GITHUB_TOKEN', msg)

    def test_404_message_is_about_missing_release(self) -> None:
        """404 = 仓库没有 Release（还没发过版），不是限流，别混成一句。"""
        import urllib.error
        msg = updater._gh_error_text(urllib.error.HTTPError(
            'https://api.github.com/x', 404, 'Not Found', {}, None))
        self.assertNotIn('限流', msg)


class VersionBadgeContractTest(unittest.TestCase):
    """顶栏版本徽章的契约（用户反馈：看不到当前版本、也不知道有没有新版）。

    颜色即结论：绿=已是最新、橙=有更新、灰=还没查出结果（未检测/失败）。
    灰必须是**独立**的一档 —— 把「查不到」画成绿色等于撒谎。
    """

    def _badge(self) -> str:
        return (_ROOT / 'web' / 'components' / 'common' / 'layout' / 'VersionBadge.tsx').read_text(
            encoding='utf-8')

    def test_rendered_on_every_page(self) -> None:
        layout = (_ROOT / 'web' / 'app' / '(main)' / 'layout.tsx').read_text(encoding='utf-8')
        self.assertIn('VersionBadge', layout, '版本徽章没挂到主布局上（那就又藏起来了）')

    def test_reads_both_current_version_and_update_check(self) -> None:
        src = self._badge()
        self.assertIn('systemApi.versions()', src, '没取当前版本')
        self.assertIn('systemApi.checkUpdate()', src, '没查有没有新版本')
        self.assertIn('has_any', src, '没读「任一有更新」这个判据')

    def test_three_colour_states(self) -> None:
        src = self._badge()
        self.assertIn('emerald', src, '缺少「已是最新」的绿色')
        self.assertIn('amber', src, '缺少「有更新」的橙色')
        self.assertIn('bg-muted', src, '缺少「未知」的中性色')
        # 绿色只在**确认**过、且没有一侧查不动时用；橙/绿/灰三档的判据都要在
        # （折叠空白后再断言，免得被换行/缩进绊住）
        flat = ' '.join(src.split())
        self.assertIn('check && !unchecked ? ', flat,
                      '绿色没有以「确实查过、且没有查询失败」为前提')
        self.assertIn('manager.error', flat, '没有把「管理端查不动」算进未知')
        self.assertIn('upstream.error', flat, '没有把「上游查不动」算进未知')

    def test_tooltip_explains_each_side(self) -> None:
        """悬停要分开说管理端与上游，并给出失败原因（403 限流与仓库不存在处置不同）。"""
        src = self._badge()
        for key in ('version.managerLatest', 'version.managerUpdate',
                    'version.upstreamLatest', 'version.upstreamUpdate'):
            self.assertIn(key, src, f'缺少 {key}')
        # 「查不动」要独立表述：不能说成「已是最新」（403 限流与真没更新是两件事）
        for key in ('version.managerUnknown', 'version.upstreamUnknown'):
            self.assertIn(key, src, f'缺少 {key}')
        self.assertIn('manager.error', src, '没有把检测失败原因带出来')

class FailureCacheTtl(unittest.TestCase):
    """失败结果的缓存时长要短得多（成功 6 小时 / 失败 10 分钟）。

    为什么单独钉：网络抖动、限流、代理临时挂掉都会自愈。若失败也按 6 小时缓存，
    用户把网修好、甚至配好了 token，界面还会「灰」上半天 —— 而这正是他刚动手
    解决的问题，看起来就像改了没用。
    """

    def setUp(self) -> None:
        self._orig_read = updater._read_cache
        self._orig_fetch = updater._fetch_remote_versions
        self._orig_write = updater._write_cache
        self.calls = 0

    def tearDown(self) -> None:
        updater._read_cache = self._orig_read            # type: ignore[assignment]
        updater._fetch_remote_versions = self._orig_fetch  # type: ignore[assignment]
        updater._write_cache = self._orig_write          # type: ignore[assignment]

    def _with_cache(self, age: float, error: str) -> bool:
        """给定「上次检测距今 age 秒、错误字段为 error」的缓存，返回这次是否重新查了。"""
        updater._read_cache = lambda: {                       # type: ignore[assignment]
            'checked_at': int(time.time() - age),
            'manager': {'latest': '', 'url': '', 'error': error},
            'upstream': {'latest': '', 'date': '', 'subject': '', 'error': error},
        }
        updater._write_cache = lambda data: None              # type: ignore[assignment]

        def fetch() -> dict:
            self.calls += 1
            return {'checked_at': int(time.time()),
                    'manager': {'latest': '', 'url': '', 'error': ''},
                    'upstream': {'latest': '', 'date': '', 'subject': '', 'error': ''}}

        updater._fetch_remote_versions = fetch               # type: ignore[assignment]
        self.calls = 0
        updater.check_updates(force=False)
        return self.calls == 1

    def test_failed_result_retried_after_ten_minutes(self) -> None:
        self.assertTrue(self._with_cache(updater.VERSION_RETRY_TTL + 30, 'HTTP 403'),
                        '失败结果过了 10 分钟还不重试，界面会一直灰着')

    def test_failed_result_not_retried_immediately(self) -> None:
        """刚失败过就别立刻再打一次：额度本来就紧张。"""
        self.assertFalse(self._with_cache(60, 'HTTP 403'))

    def test_success_cached_for_six_hours(self) -> None:
        self.assertFalse(self._with_cache(3600, ''),
                         '成功结果不该按短 TTL 反复重查（未认证只有 60 次/小时）')

    def test_retry_ttl_is_much_shorter(self) -> None:
        self.assertLess(updater.VERSION_RETRY_TTL, updater.VERSION_CACHE_TTL / 10)

