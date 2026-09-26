"""账号导入：把外部工具导出的账号 JSON 归一化成上游 auth 文件。

背景
----
面板原先只有「扫码添加」一条纳号路径。手里已经有一批凭证时（例如 `auto_take`
这类脚本工具导出的 JSON），只能一条条重新扫码——而凭证本身早就在了。

## 支持的形状

顶层是**数组**（一个文件放多个账号）或**单个对象**：

    [{"access_token": "...", "refresh_token": "...", "uid": "...",
      "phone": "19232311754", "nickname": "19232311754",
      "created_at": 1789578199, "source": "auto_take"}]

字段名两种写法都认（`access_token` / `accessToken`、`refresh_token` /
`refreshToken`、`enterprise_id` / `enterpriseId`）：前者是 auto_take 这类脚本
工具的 snake_case 落盘，后者是官方插件与 `.info` 的 camelCase 形状，用户手里
两种都可能出现，没必要让他先手工改名。

## 三处推断（都在本端做，不额外要求用户填）

  · **expiresAt**：这类导出通常不带有效期（auto_take 就没有），取 accessToken
    的 JWT `exp`；文件里给了 `expires_at` 就用它（毫秒/秒都认）。两处都取不到
    就**拒绝这一条**——宁可明确报错，也不写一条有效期未知的账号：面板的有效期
    进度条、自动续期（不足 3 天）全都要靠这个字段，缺了它账号看起来永远健康。
  · **realm**：显式 `realm` 优先；否则按**发证方**（JWT `iss` 主机）判——
    `*.workbuddy.ai` 与 `www.codebuddy.ai` 是国际产品 → global，其余 → cn。
    按发证方而不是按用户所在地区：决定端点的是这张凭证能被哪个站接受。
  · **domain**：显式 `domain` 优先；否则按发证主机写回，只有 CN 插件
    （`copilot.tencent.com`）留空——它与 login.sh / 扫码路径的落盘一致（那条
    路径拿到的 domain 本来就是空的），其余站点签发的 token 需要出站 X-Domain
    与其发证站一致，写空反而会让上游拿不到正确的域。

## 落盘

写文件走的仍是 `tencent.write_auth_file`——**唯一的写入关口**：uid 字符集校验、
目录穿越防护、原子替换、已有 `device_token` 的保留都在那条路径上。导入不另开
一条写路径，否则这些保护会各写一份、迟早对不上。
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlsplit

from . import tencent, wb2api

# 一个凭证文件只有几 KB（accessToken + refreshToken 约 2 KB），1 MiB 已是数量级
# 上的宽裕；上限存在的意义是拦住「误选了一个大文件」把服务端拖住。
MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 20
MAX_ACCOUNTS = 200

# ms 与 s 的分界：现在(2026)的秒级时间戳约 1.8e9、毫秒级约 1.8e12，
# 1e11 两边都不沾，判错的风险为零。
_MS_THRESHOLD = 10 ** 11

# 发证主机 → 写回的 domain（见模块 docstring 的 domain 一节）。
_ISSUER_DOMAINS = {
    'copilot.tencent.com': '',
    'www.codebuddy.cn': 'www.codebuddy.cn',
    'www.workbuddy.cn': 'www.workbuddy.cn',
    'www.codebuddy.ai': 'www.codebuddy.ai',
    'www.workbuddy.ai': 'www.workbuddy.ai',
}
# 国际产品的发证主机：这几个签发的凭证属于国际版端点。
_GLOBAL_HOSTS = {'www.codebuddy.ai', 'www.workbuddy.ai', 'workbuddy.ai'}


class ImportRejected(Exception):
    """本次导入整体被拒（文件数超限、载荷不是文件清单等）。

    单条账号/单个文件的问题**不**抛这个异常：那些走结果里的 error 字段，
    一个文件里的坏条目不该连累同批的好账号。
    """


def _claims(token: str) -> dict:
    """该 accessToken 的 JWT 载荷（复用 `wb2api.jwt_claims`：**不验签**）。

    不验签是有意的：验签需要腾讯的 JWKS，而这张凭证是不是真的有效由上游用
    真实请求判定（导入不代替它）。这里读出的信息只用于落盘时的路由与展示，
    读错的最坏结果是账面上归错版本，不会让一个假 token 变成可用的账号。
    """
    return wb2api.jwt_claims(token)


def _issuer_host(claims: dict) -> str:
    iss = claims.get('iss')
    if not isinstance(iss, str) or not iss:
        return ''
    try:
        return (urlsplit(iss).hostname or '').lower()
    except ValueError:
        return ''


def _pick(entry: dict, *names: str):
    """按顺序取第一个非空字段（兼容 snake_case / camelCase 两种写法）。"""
    for name in names:
        value = entry.get(name)
        if value is not None and value != '':
            return value
    return None


def _expires_at(entry: dict, claims: dict) -> int:
    raw = _pick(entry, 'expires_at', 'expiresAt', 'expire_at')
    if raw is not None:
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            raise ImportRejected(f'expires_at 不是数字：{raw!r}') from None
        return value // 1000 if value > _MS_THRESHOLD else value
    exp = claims.get('exp')
    if isinstance(exp, int) and exp > 0:
        return exp
    raise ImportRejected(
        '无法确定有效期：accessToken 不是可解析的 JWT，文件里也没有 expires_at'
    )


def _domain_for(host: str) -> str:
    if host in _ISSUER_DOMAINS:
        return _ISSUER_DOMAINS[host]
    # 国际 WorkBuddy 的其它子域（如 api.workbuddy.ai）原样保留：它们的 X-Domain
    # 必须与发证站同域，写空会让出站请求丢掉这个声明。
    if host == 'workbuddy.ai' or host.endswith('.workbuddy.ai'):
        return host
    return ''


def _realm_for(explicit, domain: str, host: str) -> str:
    value = str(explicit or '').strip().lower()
    if value in ('cn', 'global'):
        return value
    for candidate in (host, domain.lower()):
        if candidate in _GLOBAL_HOSTS or candidate.endswith('.workbuddy.ai'):
            return 'global'
    return 'cn'


def normalize(entry: object) -> dict:
    """把一条导出记录归一化成 `tencent.write_auth_file` 要的扁平结构。

    失败时抛 `ImportRejected`，消息直接面向用户（说清这条缺了什么、该怎么办）。
    """
    if not isinstance(entry, dict):
        raise ImportRejected('这一条不是 JSON 对象')
    uid = str(_pick(entry, 'uid', 'user_id', 'userId') or '').strip()
    if not uid:
        raise ImportRejected('缺少 uid')
    label = f'账号 {uid[:12]}'
    token = str(_pick(entry, 'access_token', 'accessToken', 'token') or '').strip()
    if not token:
        raise ImportRejected(f'{label} 缺少 access_token（没有它这条凭证不可用）')
    refresh = str(_pick(entry, 'refresh_token', 'refreshToken') or '').strip()
    if not refresh:
        raise ImportRejected(
            f'{label} 缺少 refresh_token —— 只有 accessToken 的凭证过期后无法续期，'
            f'纳管进来只会变成一个到期即失效的账号；请用带 refresh_token 的导出文件'
        )

    claims = _claims(token)
    host = _issuer_host(claims)
    domain = str(_pick(entry, 'domain', 'site') or '').strip() or _domain_for(host)
    expires_at = _expires_at(entry, claims)

    warning = ''
    if expires_at <= int(time.time()):
        warning = '该账号的 accessToken 已过期，纳管后用「刷新令牌」续期即可'

    return {
        'uid': uid,
        'nickname': str(_pick(entry, 'nickname', 'phone', 'name') or '').strip(),
        'access_token': token,
        'refresh_token': refresh,
        'expires_at': expires_at,
        'domain': domain,
        'realm': _realm_for(_pick(entry, 'realm', 'region'), domain, host),
        'enterprise_id': str(_pick(entry, 'enterprise_id', 'enterpriseId') or '').strip(),
        'warning': warning,
    }


def _entries_of(data: object) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    raise ImportRejected('JSON 顶层既不是数组也不是对象')


def _import_one(name: str, content: object) -> dict:
    """导入单个文件；结果里的 error 只描述**这个文件**的问题。"""
    result: dict = {'name': name, 'ok': False, 'added': 0, 'updated': 0,
                    'accounts': [], 'error': ''}
    if not isinstance(content, str):
        result['error'] = '文件内容缺失或不是文本'
        return result
    if len(content.encode('utf-8')) > MAX_FILE_BYTES:
        result['error'] = f'文件超过 {MAX_FILE_BYTES // 1024} KiB，请确认选对了文件'
        return result

    try:
        data = json.loads(content)
    except ValueError as exc:
        result['error'] = f'不是合法的 JSON：{exc}'
        return result
    try:
        entries = _entries_of(data)
    except ImportRejected as exc:
        result['error'] = str(exc)
        return result
    if not entries:
        result['error'] = '文件里没有账号'
        return result
    if len(entries) > MAX_ACCOUNTS:
        result['error'] = f'单个文件最多 {MAX_ACCOUNTS} 个账号，当前 {len(entries)} 个'
        return result

    errors: list[str] = []
    for index, entry in enumerate(entries, start=1):
        try:
            flat = normalize(entry)
            # 同一文件里重复 uid 时后一条覆盖前一条（与「同 uid 重导」同一语义）。
            filename, existed = tencent.write_auth_file(flat)
        except ImportRejected as exc:
            errors.append(f'第 {index} 条：{exc}')
            continue
        except ValueError as exc:  # uid 形态异常（write_auth_file 的校验）
            errors.append(f'第 {index} 条：{exc}')
            continue
        except OSError as exc:
            errors.append(
                f'第 {index} 条：写入账号文件失败：{exc}'
                f'（检查账号目录的权限）'
            )
            continue
        result['accounts'].append({
            'uid': flat['uid'],
            'nickname': flat['nickname'],
            'realm': flat['realm'],
            'file': filename,
            'status': 'updated' if existed else 'added',
            'warning': flat['warning'],
        })
        result['updated' if existed else 'added'] += 1

    result['ok'] = not errors
    result['error'] = '；'.join(errors)
    return result


def import_files(files: object) -> dict:
    """导入一批文件，返回逐文件结果与合计。

    合计口径：`ok` 是**完全成功**的文件数，`failed` 是有条目写不进去的文件数，
    added/updated 按账号数计（一个文件里 3 个账号就是 3）。
    """
    if not isinstance(files, list) or not files:
        raise ImportRejected('没有收到文件')
    if len(files) > MAX_FILES:
        raise ImportRejected(f'一次最多导入 {MAX_FILES} 个文件，当前 {len(files)} 个')

    results = []
    for item in files:
        raw = item if isinstance(item, dict) else {}
        name = str(raw.get('name') or '').strip()[:120] or '未命名文件'
        results.append(_import_one(name, raw.get('content')))

    return {
        'files': results,
        'total': len(results),
        'ok': sum(1 for r in results if r['ok']),
        'failed': sum(1 for r in results if not r['ok']),
        'added': sum(r['added'] for r in results),
        'updated': sum(r['updated'] for r in results),
    }
