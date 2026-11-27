"""登录凭证体检：把「这个号现在还能不能用」落成一条**持久事实**。

为什么不能靠上游 `/status` 推：上游只在**真的发过请求**之后才累加 `err_total`，
而被手动停用、或刚导入还没被选中的账号一次请求都不会发 —— 它已经被腾讯吊销了，
上游那边看起来却是「零错误、从未失败、一切正常」。实测本机就有 4 个这样的号：
`disabled=False`、`err_total` 为 0、令牌到期日还有 28 天，但它们对腾讯的每一个
请求都回 401。

唯一可靠的判据是**直接问腾讯**（复用 `tencent.probe_account`，与账号行上的
「测试」按钮同一份实现）。那是网络调用，不可能每次打开账号页都跑几十个，
所以结果落 `account_credentials` 表，界面据 `credential_ok === false` 判「已掉线」。

三类结果必须分开，混起来会造成两种相反的事故：
  · `ok`        —— 腾讯认了这张凭证；
  · `invalid`   —— 腾讯**明确**拒绝（401 / 凭证无效），确认掉线，可以记录；
  · `unknown`   —— 网络超时、代理故障、5xx —— 这**不能**记成掉线：把一次网络抖动
                  写成「凭证失效」，用户会去重新扫码，白白丢掉还能用的号。

## 探测到掉线就关掉调度开关

只把「已掉线」显示在界面上不够：上游选号只看它自己的 `disabled` / `manual_disabled`，
**不认识**面板这边的体检结论（两个独立进程，这条结论没有回传通路）。结果就是号已经
401 了，上游还把它当正常候选，每次请求先撞它一次再换号 —— 白花一次往返。

所以 `invalid` 之后直接调上游的 `manual_disabled`（`set_manual_disabled`），把该号从
对话流量的候选池里摘出来。只关 `invalid`：`unknown` 是没测准，不能据此动账号状态。

**不自动打开**：启用是人的判断（可能刚重新扫码、也可能故意先晾着）。自动停用的号在
界面上会显示成「已停用」，理由里写明是体检触发的，运维一眼能看出是自己摘的还是被关的。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Iterable

from server import config, db
from server.services import tencent, wb2api

# 自动停用时写给上游的 `manual_reason`。前缀「面板体检」让运维在账号页一眼区分
# 「我自己摘的流量」与「体检发现 401 被自动关掉的」。
AUTO_DISABLE_REASON = '面板体检：腾讯返回 401（凭证已失效，自动停用）'

# 并发上限：探测是到腾讯的一次轻量 GET，但本机经 TUN 出网、且面板是单进程 uvicorn，
# 并发太高会把连接池和 TLS 握手挤在一起（实测 6 路并发时出现过 socket 超时）。
_CONCURRENCY = 4

# 腾讯**明确**拒绝这张凭证的形态。`probe_account` 把非 200 的响应体也塞进 message，
# 401 会带着腾讯边缘节点那页 HTML（`401 Authorization Required`）。
_INVALID_MARKERS = ('code=401', '401 unauthorized', '401 authorization required',
                    'invalid_token', 'invalid token', 'token revoked', 'token has been revoked',
                    '凭证已失效', 'token 已失效')


def probe_payload(raw: dict, directory: Path | None = None) -> dict:
    """从账号文件拼出探测入参。

    与 `routers/accounts.py::account_test` 共用同一份口径（uid / enterpriseId /
    domain / realm 用来复刻上游请求头，device_token 走 `X-Device-Token`）——
    两处各拼一份的话，测试按钮说「通了」而体检说「掉线」只是时间问题。

    字段与 `routers/accounts.py::_auth_dict` **同构**（改一处必须改两处）：
    `_risk_auth_dir` 是上游「风控暂停」查表的键（`tencent.probe_account` 见它才
    查 `accountrisk.paused`），缺了它面板探测就会绕过暂停、撞墙重试；
    `nickname` / `proxy_session` 供旧版线路地址里的 `{account}` 会话模板算会话名。
    """
    acct = raw.get('account') or {}
    auth = raw.get('auth') or {}
    return {
        '_risk_auth_dir': str(directory or config.AUTH_DIR),
        'access_token': auth.get('accessToken', ''),
        'uid': acct.get('uid', ''),
        'nickname': str(acct.get('nickname') or ''),
        'enterprise_id': acct.get('enterpriseId', ''),
        'domain': auth.get('domain', ''),
        'realm': auth.get('realm'),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(raw.get('proxy') or ''),
        'proxy_session': str(raw.get('proxy_session') or ''),
    }


def classify(ok: bool, message: str) -> str:
    """把探测结果归成 `ok` / `invalid` / `unknown`。

    只有**明确**的凭证拒绝才算 `invalid`；其余失败一律 `unknown`（见模块注释）。
    """
    if ok:
        return 'ok'
    low = str(message or '').lower()
    if any(marker in low for marker in _INVALID_MARKERS):
        return 'invalid'
    return 'unknown'


async def _one(sem: asyncio.Semaphore, entry: dict) -> dict:
    raw = entry['raw']
    uid = str((raw.get('account') or {}).get('uid') or '')
    nickname = str((raw.get('account') or {}).get('nickname') or '')
    directory = entry.get('dir')
    async with sem:
        try:
            ok, message = await tencent.probe_account(probe_payload(raw, directory))
        except Exception as exc:  # noqa: BLE001 —— 探测失败不能中断整批
            ok, message = False, f'{type(exc).__name__}: {exc}'
    status = classify(ok, message)
    # message 原样保留（含 ok 时腾讯的响应摘要）：账号行的「测试」按钮把它直接显示给
    # 运维，清空会让「测试成功」后面什么都没有。掉线与否由 status 单独承载。
    return {
        'file': entry.get('file', ''),
        'uid': uid,
        'nickname': nickname,
        'status': status,
        'message': str(message or '')[:300],
        'base_url': entry.get('base_url'),
    }


async def _disable_one(result: dict) -> dict:
    """把体检确认掉线的号从上游候选池里摘掉（`manual_disabled`）。

    失败不抛：某个号停不掉只影响它自己，不该让整批体检崩掉。失败原因原样带回，
    调用方写进日志/返回值，运维能看出是「上游没开 admin 接口」还是网络问题。
    """
    uid = result.get('uid') or ''
    if not uid:
        result['disabled'] = False
        result['disable_detail'] = 'uid 为空'
        return result
    try:
        ok, msg, code = await wb2api.set_manual_disabled(
            uid, True, AUTO_DISABLE_REASON, base_url=result.get('base_url'))
    except Exception as exc:  # noqa: BLE001
        result['disabled'] = False
        result['disable_detail'] = f'{type(exc).__name__}: {exc}'
        return result
    result['disabled'] = bool(ok)
    result['disable_detail'] = 'ok' if ok else f'{code}: {msg}'
    return result


async def verify(entries: Iterable[dict], concurrency: int = _CONCURRENCY,
                 *, auto_disable: bool = True) -> list[dict]:
    """并发探测一批账号，把**确定性**结果写进 `account_credentials`，并关掉掉线号的调度开关。

    `entries` 每项形如 `{'file': 'workbuddy-xxx.json', 'raw': {...上游账号文件...}}`，
    可选 `'dir'`（该账号所属分组的 auth 目录，供风控暂停查表）与 `'base_url'`
    （该分组的上游地址，停用时打哪个实例）。
    返回逐账号结果（含 `unknown`），调用方据此报「成功 N / 掉线 M / 没测准 K」。

    `auto_disable=False` 只记录不动作（排查「体检结论是不是误报」时用）。
    """
    sem = asyncio.Semaphore(max(1, concurrency))
    results = await asyncio.gather(*(_one(sem, e) for e in entries))
    for r in results:
        if not r['uid'] or r['status'] == 'unknown':
            continue
        db.set_account_credential(r['uid'], r['status'] == 'ok', r['message'])
    if auto_disable:
        # 串行停用：上游 admin 接口是按 uid 逐条的，12 个号也就一两秒；
        # 并发放大会和探测抢连接池，且停用不是性能路径。
        for r in results:
            if r['status'] == 'invalid':
                await _disable_one(r)
    return list(results)


def summarize(results: list[dict]) -> dict:
    """统计一次体检：掉线 / 正常 / 没测准各多少，掉线的逐条列名（含是否已关掉调度）。"""
    invalid = [r for r in results if r['status'] == 'invalid']
    unknown = [r for r in results if r['status'] == 'unknown']
    return {
        'total': len(results),
        'ok': sum(1 for r in results if r['status'] == 'ok'),
        'invalid': len(invalid),
        'unknown': len(unknown),
        'disabled': sum(1 for r in invalid if r.get('disabled')),
        'invalid_accounts': [
            {'file': r['file'], 'uid': r['uid'], 'nickname': r['nickname'],
             'message': r['message'], 'disabled': bool(r.get('disabled')),
             'disable_detail': r.get('disable_detail', '')}
            for r in invalid
        ],
        'unknown_accounts': [
            {'file': r['file'], 'uid': r['uid'], 'nickname': r['nickname'], 'message': r['message']}
            for r in unknown
        ],
    }
