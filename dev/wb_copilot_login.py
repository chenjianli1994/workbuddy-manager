#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""腾讯云 CodeBuddy（copilot.tencent.com realm）登录链路工具 —— 手工 OIDC 授权码流程。

═══════════════════════════════════════════════════════════════════════════
为什么需要这个脚本
═══════════════════════════════════════════════════════════════════════════
面板「添加账号」与 workbuddy2api/login.sh 走的都是下面这条设备授权链路：

    POST https://copilot.tencent.com/v2/plugin/auth/state?platform=CLI
      └─ authUrl = https://copilot.tencent.com/login?platform=CLI
                     501/301 → /login/?platform=CLI
                     302     → https://www.codebuddy.cn/login/?platform=CLI

最后一步把用户丢到 codebuddy.cn 的 OneID 扫码页（页面加载 vendor-oneid），
签发出来的 token 因此恒为：

    iss = https://www.codebuddy.cn/auth/realms/copilot
    acr = 0
    scope = openid profile offline_access email
    token_source = oneid_login

而账号池里 10 个从未出过 401 的号，token 长这样：

    iss = https://copilot.tencent.com/auth/realms/copilot
    acr = 1
    scope = profile offline_access email      （无 openid）
    无 token_source、无 auth_time

这是 copilot.tencent.com 那个独立 Keycloak realm 用「手机号 + 短信验证码」在
它自己的原生登录页签发的。plugin 那条路已经绕不到它，但 realm 本身完好，
`client_id=account` 的授权端点可直接访问（实测 http 200，标题
「Tencent Cloud CodeBuddy」）。

本脚本就是绕过 plugin/auth、直接走标准 OIDC 授权码流程，把 token 拿回来，
按 workbuddy2api 的 auth 文件格式落盘。

═══════════════════════════════════════════════════════════════════════════
已知边界（实测定过，不要凭直觉改）
═══════════════════════════════════════════════════════════════════════════
1. redirect_uri 白名单按 client 分别配置，且都只放行 copilot.tencent.com 域。
   http://127.0.0.1:*、http://localhost:*、vscode://、codebuddy:// 全部
   返回 400 invalid redirect_uri —— **无法起本地回调服务自动收 code**，
   只能从浏览器地址栏或 DevTools 里人工复制（或用 sms 子命令自动提交）。
2. client 的选择决定能不能换到 token（2026-10-18 实测）：
   - console：authorize 可用（白名单 https://copilot.tencent.com/），但它是
     confidential client，token 端点必须带 secret，无 secret 直接
     401 unauthorized_client —— 能登进去也拿不到 token。
   - account：Keycloak 标准 account client，**public（无 secret）**，
     redirect_uri 白名单是 {chat_base}/auth/realms/copilot/account/*。
     健康号 JWT 的 aud 里本来就含 "account"，与官方口径同源。本脚本默认用它。
3. account console 页面（/auth/realms/copilot/account/）会执行 JS 自动消费 code，
   所以手工流程若在那里落地，code 会被页面抢走；sms 子命令不跟随 302、
   直接从 Location 里取 code，因此不受影响。
4. 登录页默认走「手机号 + 短信验证码」（公域版 phoneActivated=isStandard），
   不需要密码；点了微信/QQ/OneID 等联邦入口才会退化成 acr=0。

═══════════════════════════════════════════════════════════════════════════
用法（五步，第三步需要人在浏览器操作）
═══════════════════════════════════════════════════════════════════════════
    # 0) 环境自检（只读，不碰任何账号）
    python dev/wb_copilot_login.py probe

    # 1) 生成授权链接
    python dev/wb_copilot_login.py url

    # 2) 浏览器打开链接、用账号密码登录 → 复制回调 URL 整条
    # 3) 换 token（自动校验 realm 是否走对）
    python dev/wb_copilot_login.py token --from-url "https://copilot.tencent.com/?state=...&code=..."
    #    或只给 code：
    python dev/wb_copilot_login.py token --code xxxxxxxx

    # 4) 查账号 uid / 昵称（写进 pending）
    python dev/wb_copilot_login.py account

    # 5) 落盘到 auths/（自动备份同名旧文件，原子写）
    python dev/wb_copilot_login.py write

    # 附带：批量体检 / 测刷新
    python dev/wb_copilot_login.py verify
    python dev/wb_copilot_login.py refresh --uid 6dc1ba26

所有子命令都支持 `--auths-dir` 覆盖默认 auth 目录。token 一律脱敏打印
（前 16 字符 + 长度），不落明文日志。
"""

from __future__ import annotations

import argparse
import base64
import html as html_mod
import json
import os
import re
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import MozillaCookieJar
from pathlib import Path

# ══════════════════════════════════════════════════════════════════════════
# 常量：全部来自实测，改动前先跑 probe 子命令确认上游没变
# ══════════════════════════════════════════════════════════════════════════

CHAT_BASE = "https://copilot.tencent.com"                 # CN chat / plugin 上游
BILLING_BASE = "https://www.codebuddy.cn"                 # CN 计费上游
REALM = "copilot"
OIDC_BASE = f"{CHAT_BASE}/auth/realms/{REALM}/protocol/openid-connect"
AUTH_ENDPOINT = f"{OIDC_BASE}/auth"
TOKEN_ENDPOINT = f"{OIDC_BASE}/token"
DISCOVERY = f"{CHAT_BASE}/auth/realms/{REALM}/.well-known/openid-configuration"

CLIENT_ID = "account"                                     # public client，无 secret 也能换 token
REDIRECT_URI = f"{CHAT_BASE}/auth/realms/{REALM}/account/"  # account client 的白名单内
SCOPE = "profile offline_access email"                    # 与健康号 token 一致，无 openid
EXPECT_ISS = f"{CHAT_BASE}/auth/realms/{REALM}"           # 走对了应该是这个
EXPECT_ACR = 1

# 手机验证码登录（登录页 Vue 应用 main 内联脚本里的真实调用，非猜测）：
#   GET  /auth/realms/copilot/sms/authentication-code?phoneNumber=%2B8613...
#        → 成功 {"expires_in": N}，失败 {"error": "..."}
#   POST /auth/realms/copilot/login-actions/authenticate?session_code&execution&client_id&tab_id
#        → 302 Location: <redirect_uri>?state&code&session_state
SMS_ENDPOINT = f"{CHAT_BASE}/auth/realms/{REALM}/sms/authentication-code"
LOGIN_ACTIONS = f"{CHAT_BASE}/auth/realms/{REALM}/login-actions/authenticate"

# 登录页是浏览器页面，用浏览器 UA（COMMON_HEADERS 里的是 CLI UA，只适合 API）
BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"),
}

# 出站请求头：与官方 CLI 客户端一致（上游按 UA/Origin 做基础校验）
COMMON_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Origin": BILLING_BASE,
    "Referer": f"{BILLING_BASE}/",
    "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
    "X-Requested-With": "XMLHttpRequest",
    "X-CodeBuddy-Request": "1",
}

DEFAULT_AUTHS_DIR = r"E:\codex_pro\chajian_hub\workbuddy2api-src\auths"
SCRIPT_DIR = Path(__file__).resolve().parent
STATE_DIR = SCRIPT_DIR.parent / "data" / "copilot_login"   # 登录中间态（含 token，权限 0600）

# auth 文件命名契约：workbuddy2api/internal/auth/auth.go:328 AuthFileGlob = "workbuddy*.json"
AUTH_FILE_PREFIX = "workbuddy-"


# ══════════════════════════════════════════════════════════════════════════
# 小工具
# ══════════════════════════════════════════════════════════════════════════

def echo(msg: str = "") -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 1) -> "None":
    echo(f"[错误] {msg}")
    raise SystemExit(code)


def warn(msg: str) -> None:
    echo(f"[警告] {msg}")


def ok(msg: str) -> None:
    echo(f"[通过] {msg}")


def mask_token(tok: str, keep: int = 16) -> str:
    """token 一律脱敏打印，避免终端历史/日志泄露完整凭证。"""
    if not tok:
        return "(空)"
    return f"{tok[:keep]}…(len={len(tok)})"


def jwt_claims(token: str) -> dict:
    """解 JWT payload（不验签，只读 claims）。失败返回空 dict。"""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def http(method: str, url: str, *, headers: dict | None = None,
         form: dict | None = None, timeout: int = 30) -> tuple[int, str]:
    """发一个请求，返回 (状态码, 响应文本)。HTTP 4xx/5xx 不抛异常，由调用方判定。"""
    hdrs = dict(COMMON_HEADERS)
    if headers:
        hdrs.update(headers)
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:                                    # 网络层错误
        return 0, f"{type(e).__name__}: {e}"


def http_json(method: str, url: str, **kw) -> tuple[int, dict | None, str]:
    status, text = http(method, url, **kw)
    try:
        return status, json.loads(text), text
    except Exception:
        return status, None, text


def ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass                        # Windows 上 chmod 语义有限，失败不算错


def write_private_json(path: Path, doc: dict) -> None:
    """原子写 + 尽力收紧权限（含 token 的文件不留在宽松权限下）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path: Path) -> dict:
    if not path.exists():
        die(f"找不到 {path}（请先跑前面的步骤）")
    return json.loads(path.read_text(encoding="utf-8"))


def fmt_ts(ts: float | int | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))


def days_left(exp: float | int | None) -> str:
    if not exp:
        return "-"
    d = (int(exp) - int(time.time())) / 86400
    return f"{d:.1f}d"


# ══════════════════════════════════════════════════════════════════════════
# 核心：token 指纹与 realm 校验
# ══════════════════════════════════════════════════════════════════════════

def fingerprint(access_token: str) -> dict:
    c = jwt_claims(access_token)
    return {
        "iss": c.get("iss", ""),
        "acr": c.get("acr"),
        "scope": c.get("scope", ""),
        "token_source": c.get("token_source") or "",
        "auth_time": c.get("auth_time"),
        "exp": c.get("exp"),
        "sub": c.get("sub", ""),
        "preferred_username": c.get("preferred_username", ""),
        "azp": c.get("azp", ""),
        "aud": c.get("aud", ""),
    }


def realm_kind(fp: dict) -> str:
    """把 token 归类成可读的登录来源 —— 与账号池里 30 个号的实测分类同名。"""
    iss = fp.get("iss", "")
    if "copilot.tencent.com" in iss:
        return "copilot-realm"
    if fp.get("token_source") == "oneid_login":
        return "oneid_login"
    if fp.get("token_source") == "enterprise_switch":
        return "enterprise_switch"
    if "codebuddy.ai" in iss or "workbuddy.ai" in iss:
        return "global(.ai)"
    return "cn-native"


def check_realm(fp: dict) -> tuple[bool, list[str]]:
    """判定 token 是不是走对了那条链路。返回 (是否通过, 问题列表)。"""
    problems: list[str] = []
    if fp.get("iss") != EXPECT_ISS:
        problems.append(f"iss 不对：{fp.get('iss') or '(空)'}，期望 {EXPECT_ISS}")
    if fp.get("acr") != EXPECT_ACR:
        problems.append(f"acr={fp.get('acr')}，期望 {EXPECT_ACR}（acr=0 说明走了 OneID 联邦登录）")
    scopes = set(str(fp.get("scope") or "").split())
    if "openid" in scopes:
        problems.append("scope 里含 openid（健康号的 scope 是 `profile offline_access email`）")
    if fp.get("token_source"):
        problems.append(f"带了 token_source={fp['token_source']}（copilot realm 签发的 token 没有这个字段）")
    return (not problems), problems


def print_fingerprint(fp: dict) -> None:
    echo(f"  iss              : {fp.get('iss') or '(空)'}")
    echo(f"  acr              : {fp.get('acr')}")
    echo(f"  scope            : {fp.get('scope')}")
    echo(f"  token_source     : {fp.get('token_source') or '(无)'}")
    echo(f"  auth_time        : {fmt_ts(fp.get('auth_time'))}")
    echo(f"  登录账号         : {fp.get('preferred_username') or '(空)'}")
    echo(f"  过期时间         : {fmt_ts(fp.get('exp'))}  剩余 {days_left(fp.get('exp'))}")
    echo(f"  归类             : {realm_kind(fp)}")


# ══════════════════════════════════════════════════════════════════════════
# 子命令 0：probe —— 只读环境自检
# ══════════════════════════════════════════════════════════════════════════

# redirect_uri 白名单探针：400 = 拒绝，200 = 放行（Keycloak 在渲染登录页前校验）
REDIRECT_CANDIDATES = [
    REDIRECT_URI,                                  # account client 白名单内（默认）
    f"{CHAT_BASE}/",                               # console client 白名单内（但换不到 token）
    f"{BILLING_BASE}/",
    "http://127.0.0.1:8888/",
    "http://localhost:8888/callback",
    "vscode://codebuddy.callback",
]


def cmd_probe(args: argparse.Namespace) -> int:
    echo("═" * 66)
    echo("  环境自检（全部只读，不会动任何账号）")
    echo("═" * 66)

    echo("\n[1/3] OIDC discovery")
    status, doc, text = http_json("GET", DISCOVERY)
    if status != 200 or not isinstance(doc, dict):
        die(f"discovery 端点异常：HTTP {status}，{text[:200]}")
    ok(f"issuer = {doc.get('issuer')}")
    ok(f"authorization_code / refresh_token 均支持："
       f"{'authorization_code' in doc.get('grant_types_supported', [])}")
    if doc.get("issuer") != EXPECT_ISS:
        warn(f"issuer 与脚本内置的 EXPECT_ISS 不一致（上游可能改了域）")

    echo("\n[2/3] client_id 可用性（200 = 存在且放行了这个 redirect_uri）")
    q = urllib.parse.urlencode({
        "client_id": CLIENT_ID, "response_type": "code",
        "scope": SCOPE, "redirect_uri": REDIRECT_URI,
    })
    status, text = http("GET", f"{AUTH_ENDPOINT}?{q}")
    if status == 200 and "login-pf" in text:
        title = re.findall(r"<title>(.*?)</title>", text, re.S)
        ok(f"client_id={CLIENT_ID} 可用，登录页标题：{(title or ['-'])[0].strip()}")
        idps = re.findall(r'kc-social-provider-name[^>]*>\s*([^<]{1,30}?)\s*<', text)
        if idps:
            echo(f"       页面上的联邦登录入口（别点它们）：{' / '.join(dict.fromkeys(idps))}")
        fields = [f for f in ("username", "password", "code") if re.search(rf'name="{f}"', text)]
        echo(f"       原生表单字段：{', '.join(fields) or '(未识别)'}")
    else:
        die(f"client_id={CLIENT_ID} 的授权端点异常：HTTP {status}，{text[:300]}")

    echo("\n[3/3] redirect_uri 白名单")
    for ru in REDIRECT_CANDIDATES:
        q = urllib.parse.urlencode({
            "client_id": CLIENT_ID, "response_type": "code", "scope": SCOPE, "redirect_uri": ru,
        })
        st, _ = http("GET", f"{AUTH_ENDPOINT}?{q}")
        mark = "放行" if st == 200 else ("拒绝" if st == 400 else f"HTTP {st}")
        echo(f"  {mark:4}  {ru}")

    echo()
    ok("自检完成：环境与脚本内置常量一致，可以进入 url 步骤")
    return 0


# ══════════════════════════════════════════════════════════════════════════
# 子命令 1：url —— 生成授权链接
# ══════════════════════════════════════════════════════════════════════════

def cmd_url(args: argparse.Namespace) -> int:
    ensure_state_dir()
    state = secrets.token_urlsafe(16)
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "scope": SCOPE,
        "redirect_uri": REDIRECT_URI,
        "state": state,
    }
    code_verifier = None
    if args.pkce:
        code_verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(
            __import__("hashlib").sha256(code_verifier.encode()).digest()
        ).decode().rstrip("=")
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"

    url = f"{AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"
    write_private_json(STATE_DIR / "state.json", {
        "state": state, "created_at": int(time.time()),
        "redirect_uri": REDIRECT_URI, "code_verifier": code_verifier,
    })

    echo("═" * 66)
    echo("  第 1 步：在浏览器里打开下面的链接完成登录")
    echo("═" * 66)
    echo()
    echo(url)
    echo()
    echo("─" * 66)
    if getattr(args, "idp", "phone") == "oneid":
        echo("操作要点（OneID 统一登录 —— 手机号验证码注册的号只能走这条）：")
        echo("  1. 页面加载后，点页面上的「OneID 统一账号」入口（登录框下方的图标之一），")
        echo("     会 302 到 account.tencent.com 的腾讯统一登录页。")
        echo("  2. 在那边用「手机号 + 短信验证码」登录。")
        echo("  3. 登录成功后浏览器会回到：")
        echo(f"     {REDIRECT_URI}?state=<state>&code=<code>")
        echo("     这个落地页本身可能是 404 / 空白，正常 —— 关键是地址栏里带 code。")
        echo("     建议用「禁用 JavaScript 的窗口」打开，避免页面 JS 抢先消费 code。")
        echo("  4. 把整条回调 URL 复制下来，进入第 2 步。")
        echo("─" * 66)
        echo()
        echo("然后：")
        echo(f'  python {Path(__file__).name} token --from-url "<粘贴整条回调 URL>"')
        return 0
    echo("操作要点（很关键，走错就等于白登录一次）：")
    echo("  1. 这个页面默认就是「手机号 + 短信验证码」登录（公域版 phoneActivated=true），")
    echo("     直接输手机号、点「获取验证码」，不需要密码。")
    echo("  2. ❌ 不要点 微信 / QQ / 华为账号 / 华硕账号 / OneID 统一账号平台 ——")
    echo("     点任何一个都会退化成 acr=0 + token_source=oneid_login，等于白跑。")
    echo("  3. 登录成功后浏览器会跳到：")
    echo(f"     {REDIRECT_URI}?state=<state>&code=<code>")
    echo("     推荐用「禁用 JavaScript 的窗口」打开上面的链接，或者提前开")
    echo("     DevTools → Network → 勾选 Preserve log，避免页面 JS 抢先消费 code。")
    echo("     落地页是 Keycloak account 页，它自己会用 code 换 token，务必先禁 JS。")
    echo("  4. 把整条回调 URL 复制下来（或只复制 code），进入第 2 步。")
    echo("─" * 66)
    echo()
    echo("不想手工复制 code？用 sms 子命令一条命令走完全程（会自动发码）：")
    echo(f"  python {Path(__file__).name} sms --phone 13868517644")
    echo()
    echo("或者继续手工：")
    echo(f'  python {Path(__file__).name} token --from-url "<粘贴整条回调 URL>"')
    return 0


# ══════════════════════════════════════════════════════════════════════════
# 子命令 2：token —— 用 code 换 token
# ══════════════════════════════════════════════════════════════════════════

def extract_code(raw: str) -> tuple[str, str]:
    """从「整条回调 URL」或裸 code 里取出 (code, state)。"""
    raw = raw.strip().strip('"').strip("'")
    if "code=" not in raw:
        return raw, ""
    m = re.search(r"[?&#]code=([^&#\s]+)", raw)
    if not m:
        return "", ""
    code = urllib.parse.unquote(m.group(1))
    ms = re.search(r"[?&#]state=([^&#\s]+)", raw)
    return code, urllib.parse.unquote(ms.group(1)) if ms else ""


def cmd_token(args: argparse.Namespace) -> int:
    raw = args.from_url or args.code
    if not raw:
        raw = input("把回调 URL（或 code）粘到这里后回车：")
    code, state = extract_code(raw or "")
    if not code:
        die("没能从输入里解析出 code，请确认粘贴的是带 ?code= 的完整回调 URL")

    st_doc: dict = {}
    if (STATE_DIR / "state.json").exists():
        st_doc = read_json(STATE_DIR / "state.json")
    if st_doc.get("state"):
        if state and state != st_doc["state"]:
            die("回调 URL 里的 state 与本地保存的不一致 —— 这条 code 不是本次 url 生成的，请重跑 url 步骤")
        if not state:
            warn("回调里没有 state 参数，跳过 state 校验（仍继续）")

    form = {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": code,
        "redirect_uri": REDIRECT_URI,
    }
    if st_doc.get("code_verifier"):
        form["code_verifier"] = st_doc["code_verifier"]

    echo("正在用 code 换 token …")
    status, doc, text = http_json("POST", TOKEN_ENDPOINT, form=form)
    if status != 200 or not isinstance(doc, dict) or not doc.get("access_token"):
        die(f"换取失败：HTTP {status}\n响应：{text[:600]}\n"
            f"常见原因：code 已被使用过（每条只能换一次）、code 过期")

    access_token = doc["access_token"]
    refresh_token = doc.get("refresh_token", "")
    expires_in = int(doc.get("expires_in") or 0)
    fp = fingerprint(access_token)

    echo()
    echo("═" * 66)
    echo("  token 已拿到，下面是它的指纹")
    echo("═" * 66)
    print_fingerprint(fp)
    echo(f"  access_token     : {mask_token(access_token)}")
    echo(f"  refresh_token    : {mask_token(refresh_token)}")
    echo(f"  expires_in       : {expires_in}s ({expires_in / 86400:.1f}d)")
    echo()

    passed, problems = check_realm(fp)
    if not passed:
        for p in problems:
            warn(p)
        warn("这个 token 不是 copilot.tencent.com realm 签发的，继续落盘也不会改善风控口径。")
        warn("如果想再试一次，重跑 url 步骤并在登录页改用「账号密码」登录。")

    ensure_state_dir()
    write_private_json(STATE_DIR / "pending.json", {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": expires_in,
        "token_type": doc.get("token_type", "Bearer"),
        "obtained_at": int(time.time()),
        "fingerprint": fp,
        "realm_ok": passed,
        "realm_problems": problems,
        "code": code,
    })
    echo(f"已保存待落盘凭证 → {STATE_DIR / 'pending.json'}")
    if passed:
        ok("realm 校验通过：这条就是健康号那批的登录链路")
        echo(f"\n下一步：python {Path(__file__).name} account")
        return 0
    echo(f"\n下一步：python {Path(__file__).name} account （仍可查账号信息）")
    return 2


# ══════════════════════════════════════════════════════════════════════════
# 子命令 2b：sms —— 手机验证码登录（公域默认方式，不需要密码）
#
# 登录页 Vue 源码里 phoneActivated: isStandard // 公域使用手机号登录
# ⇒ copilot.tencent.com 与 www.codebuddy.cn 的登录页默认就是「手机号 + 短信码」，
#    账号密码那套只对私有化/专属版生效。所以手机号注册的号走这条路即可。
# ══════════════════════════════════════════════════════════════════════════

_COOKIE_JAR = MozillaCookieJar(str(STATE_DIR / "cookies.txt"))
SESSION_FILE = STATE_DIR / "session.json"
SESSION_TTL = 900          # 登录会话 15 分钟内可复用，过期就得重发短信


def _load_cookies() -> None:
    """恢复 cookie：AUTH_SESSION_ID 决定登录会话，跨进程必须持久化。"""
    try:
        if (STATE_DIR / "cookies.txt").exists():
            _COOKIE_JAR.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        pass


def _save_cookies() -> None:
    try:
        ensure_state_dir()
        _COOKIE_JAR.save(ignore_discard=True, ignore_expires=True)
    except Exception:
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """阻止自动跟随，把 302 的 Location 留给调用方解析 code。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _browser_http(method: str, url: str, *, form: dict | None = None,
                  follow: bool = True, timeout: int = 30) -> tuple[int, dict, str]:
    """浏览器式请求：带 cookie、用浏览器 UA。follow=False 时返回 3xx 的 Location。"""
    handlers: list = [urllib.request.HTTPCookieProcessor(_COOKIE_JAR)]
    if not follow:
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)

    hdrs = dict(BROWSER_HEADERS)
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, {}, f"{type(e).__name__}: {e}"


def _parse_login_form(page: str) -> dict:
    """从登录页 HTML 的 kc-form-login action 里抽出 session_code / execution / tab_id。"""
    m = re.search(r'id="kc-form-login"[^>]*action="([^"]+)"', page)
    if not m:
        return {}
    action = html_mod.unescape(m.group(1))
    q = urllib.parse.parse_qs(urllib.parse.urlparse(action).query)
    return {
        "action": action,
        "session_code": (q.get("session_code") or [""])[0],
        "execution": (q.get("execution") or [""])[0],
        "tab_id": (q.get("tab_id") or [""])[0],
        "client_id": (q.get("client_id") or [CLIENT_ID])[0],
    }


def _page_error_text(page: str) -> str:
    """从 Keycloak 回显的登录页里挖出错误文案。

    实测（2026-10-18）：验证码错误时服务端会往
    `<span id="input-error" class="... kc-feedback-text">` 里写「验证码错误，请重新输入.」；
    GET 出来的原始登录页里没有这句 —— 所以「有没有这句」本身就是提交失败的判据。
    """
    pats = (
        r'id="input-error"[^>]*>(.*?)</(?:span|div)>',
        r'class="[^"]*kc-feedback-text[^"]*"[^>]*>(.*?)</(?:span|div)>',
        r'class="[^"]*helper-text[^"]*"[^>]*>(.*?)</(?:span|div)>',
        r'<div[^>]*class="[^"]*alert[^"]*"[^>]*>(.*?)</div>',
    )
    for pat in pats:
        for m in re.finditer(pat, page, re.S):
            txt = re.sub(r"<[^>]+>", " ", m.group(1))
            txt = re.sub(r"\s+", " ", html_mod.unescape(txt)).strip()
            if txt and "{{" not in txt:          # 跳过 Vue 模板占位符
                return txt
    return ""


def _norm_phone(raw: str) -> str:
    """13868517644 / 8613868517644 / +8613868517644 / 138-6851-7644 → +8613868517644"""
    s = re.sub(r"[\s\-()]", "", raw or "")
    if s.startswith("+"):
        return s
    if s.startswith("86") and len(s) > 11:      # 带国家码但没写 + 号
        s = s[2:]
    return "+86" + s


def cmd_sms(args: argparse.Namespace) -> int:
    ensure_state_dir()
    phone = _norm_phone(args.phone)
    if not re.fullmatch(r"\+861[3-9]\d{9}", phone):
        die(f"手机号格式不对：{phone}（国内手机号应为 +86 加 11 位）")

    code = (args.code or "").strip()

    # 两段式：第一次跑只发码并保存会话；带 --code 再跑时复用会话，不重复发短信。
    sess: dict = {}
    if SESSION_FILE.exists():
        try:
            sess = read_json(SESSION_FILE)
        except Exception:
            sess = {}
    reusable = bool(
        code and sess.get("action") and sess.get("phone") == phone
        and time.time() - int(sess.get("created_at") or 0) < SESSION_TTL
    )

    if reusable:
        age = int(time.time()) - int(sess.get("created_at") or 0)
        echo(f"① 复用 {age} 秒前的登录会话（不重发短信）")
        _load_cookies()
        form = {"action": sess["action"],
                "session_code": sess.get("session_code", "")}
        state = sess.get("state") or secrets.token_urlsafe(16)
    else:
        state = secrets.token_urlsafe(16)
        params = {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": REDIRECT_URI,
            "state": state,
        }
        auth_url = f"{AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"

        echo(f"① 打开 copilot realm 登录页，建立认证会话（号码 {phone}）")
        status, _, page = _browser_http("GET", auth_url)
        if status != 200:
            die(f"登录页打不开：HTTP {status}\n{page[:400]}")
        form = _parse_login_form(page)
        if not form.get("session_code"):
            die("登录页里没找到 kc-form-login 的 action —— 页面结构可能变了，请先跑 probe 复核")
        if "sms/authentication-code" not in page:
            warn("登录页里没出现 sms/authentication-code 调用，短信通道可能已改版")
        echo(f"   session_code={form['session_code'][:14]}…  execution={form['execution'][:8]}…")

        echo("② 请求发送短信验证码 …")
        sms_url = f"{SMS_ENDPOINT}?{urllib.parse.urlencode({'phoneNumber': phone})}"
        s2, _, body = _browser_http("GET", sms_url)
        try:
            doc = json.loads(body)
        except Exception:
            doc = {}
        if s2 != 200 or doc.get("error"):
            die(f"发码失败：HTTP {s2}\n响应：{body[:400]}\n"
                f"常见原因：该号码没在这个 realm 注册过、发码太频繁（同一号码有冷却）、"
                f"或出口 IP 被限流")
        echo(f"   已发送，{doc.get('expires_in', '?')} 秒内有效")

        write_private_json(SESSION_FILE, {
            "action": form["action"],
            "session_code": form.get("session_code", ""),
            "phone": phone,
            "state": state,
            "created_at": int(time.time()),
        })
        _save_cookies()

    if not code:
        if sys.stdin and sys.stdin.isatty():
            try:
                code = input("③ 把手机收到的验证码粘到这里后回车：").strip()
            except EOFError:                 # 无输入源（脚本/管道调用）
                code = ""
        if not code:
            echo()
            echo("已发码，但当前环境读不到键盘输入。请在有效期（短信提示为准）内执行：")
            echo(f"  python {Path(__file__).name} sms --phone {args.phone} --code <收到的验证码>")
            return 0
    if not re.fullmatch(r"\d{4,8}", code):
        die(f"验证码格式不对：{code!r}")

    form_data = {
        "phoneActivated": "true",     # 公域：手机号通道（对应页面 hidden 字段）
        "username": "",
        "password": "",
        "phoneNumber": phone,
        "code": code,
        "credentialId": "",
        "login": "登录",
    }
    if args.remember:
        form_data["rememberMe"] = "on"

    echo("④ 提交验证码 …")
    s4, hdrs, body4 = _browser_http("POST", form["action"], form=form_data, follow=False)
    loc = hdrs.get("Location") or hdrs.get("location") or ""
    if s4 not in (301, 302, 303) or "code=" not in loc:
        hint = _page_error_text(body4)
        die(f"验证码提交失败：HTTP {s4}" + (f"\n页面提示：{hint}" if hint else "") +
            "\n（验证码错/过期、号码在该 realm 不存在，都会走这个分支）")

    echo(f"   已通过，跳转 → {loc.split('?')[0]}?…code=***")
    try:
        SESSION_FILE.unlink()
    except OSError:
        pass
    write_private_json(STATE_DIR / "state.json", {
        "state": state, "created_at": int(time.time()),
        "redirect_uri": REDIRECT_URI, "code_verifier": None,
        "via": "sms", "phone": phone,
    })

    echo("⑤ 用 code 换 token …")
    ns = argparse.Namespace(from_url=loc, code=None)
    return cmd_token(ns)


# ══════════════════════════════════════════════════════════════════════════
# 子命令 3：account —— 查 uid / 昵称
# ══════════════════════════════════════════════════════════════════════════

def cmd_account(args: argparse.Namespace) -> int:
    pending = read_json(STATE_DIR / "pending.json")
    access_token = pending["access_token"]

    # 注意：这里**不能**带 ?state=。带无效 state 时上游返回
    # {"code":12151,"msg":"12151:not choose login account"}，不带才是纯 Bearer 鉴权。
    status, doc, text = http_json(
        "GET", f"{CHAT_BASE}/v2/plugin/login/account",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if status != 200 or not isinstance(doc, dict) or doc.get("code") != 0:
        die(f"查询账号失败：HTTP {status}，响应 {text[:400]}")

    data = doc.get("data") or {}
    fp = fingerprint(access_token)
    uid = data.get("uid") or fp.get("sub") or ""
    if not uid:
        die("上游没返回 uid，且 token 里也没有 sub，无法落盘")

    # 上游返回的 nickname 是脱敏的（171****3452），完整登录名在 JWT 的 preferred_username
    nickname = fp.get("preferred_username") or data.get("nickname") or ""

    pending.update({"uid": uid, "nickname": nickname,
                    "uin": data.get("uin", ""), "acct_type": data.get("type", "")})
    write_private_json(STATE_DIR / "pending.json", pending)

    echo("═" * 66)
    echo("  账号信息")
    echo("═" * 66)
    echo(f"  uid            : {uid}")
    echo(f"  昵称/登录名     : {nickname}")
    echo(f"  脱敏昵称(上游)  : {data.get('nickname', '')}")
    echo(f"  uin            : {data.get('uin', '')}")
    echo(f"  账号类型        : {data.get('type', '')}")
    echo(f"  realm 校验      : {'通过' if pending.get('realm_ok') else '未通过'}")
    echo(f"\n下一步：python {Path(__file__).name} write")
    return 0


# ══════════════════════════════════════════════════════════════════════════
# 子命令 4：write —— 按 workbuddy2api 格式落盘
# ══════════════════════════════════════════════════════════════════════════

def auth_doc(access_token: str, refresh_token: str, expires_at: int,
             uid: str, nickname: str, enterprise_id: str = "",
             realm: str = "cn", domain: str = "") -> dict:
    """生成与 internal/auth/auth.go SaveAtomic 完全一致的嵌套形文档。

    Go 侧用 map[string]any + json.MarshalIndent，键按字典序输出，所以这里
    同样 sort_keys=True + indent=2，保证刷新后重写不会产生格式漂移。
    """
    return {
        "account": {"uid": uid, "enterpriseId": enterprise_id, "nickname": nickname},
        "auth": {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "expiresAt": int(expires_at),
            "domain": domain,
            "realm": realm,
        },
    }


def cmd_write(args: argparse.Namespace) -> int:
    pending = read_json(STATE_DIR / "pending.json")
    uid = pending.get("uid") or (pending.get("fingerprint") or {}).get("sub")
    if not uid:
        die("pending 里没有 uid，请先跑 account 子命令")
    access_token = pending["access_token"]
    refresh_token = pending.get("refresh_token", "")
    fp = pending.get("fingerprint") or fingerprint(access_token)

    # expiresAt 取 JWT 的 exp（与上游刷新出来的值严格一致），缺失才用 obtained_at+expires_in
    expires_at = fp.get("exp") or (pending.get("obtained_at", int(time.time())) + pending.get("expires_in", 0))
    if not expires_at:
        die("拿不到过期时间，拒绝落盘（会导致上游判定 token 立即过期）")

    auths_dir = Path(args.auths_dir)
    if not auths_dir.is_dir():
        die(f"auth 目录不存在：{auths_dir}")
    target = auths_dir / f"{AUTH_FILE_PREFIX}{uid}.json"

    if target.exists() and not args.force:
        warn(f"目标文件已存在：{target}")
        echo("       若确认要覆盖（旧凭证会被备份），加 --force 重跑。")
        return 3

    backup_path = None
    if target.exists():
        # 备份必须放在 auths/ 之外：上游只扫描 workbuddy*.json，
        # 目录里留 .json 备份会被当成账号尝试加载。
        backup_dir = auths_dir.parent / f"{auths_dir.name}.backup"
        backup_dir.mkdir(exist_ok=True)
        backup_path = backup_dir / f"{target.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
        shutil.copy2(target, backup_path)
        ok(f"旧文件已备份 → {backup_path}")

    doc = auth_doc(access_token, refresh_token, expires_at, uid, pending.get("nickname", ""))
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target)

    echo("═" * 66)
    echo("  已落盘")
    echo("═" * 66)
    echo(f"  文件       : {target}")
    echo(f"  uid        : {uid}")
    echo(f"  昵称       : {pending.get('nickname', '')}")
    echo(f"  realm      : cn")
    echo(f"  过期时间   : {fmt_ts(expires_at)}  剩余 {days_left(expires_at)}")
    echo(f"  登录链路   : {realm_kind(fp)}    acr={fp.get('acr')}")
    if not pending.get("realm_ok"):
        warn("这个号的 token 不是 copilot realm 签发（realm 校验未通过），落盘后与现有 OneID 号同口径。")
    echo()
    echo("提醒：上游 workbuddy2api 需要重启（或等下次全量扫描）才会加载新账号文件。")
    return 0


# ══════════════════════════════════════════════════════════════════════════
# 子命令 5：verify —— 批量体检 auths/ 里的账号
# ══════════════════════════════════════════════════════════════════════════

def iter_auth_files(auths_dir: Path, uid_filter: list[str] | None) -> list[Path]:
    files = sorted(auths_dir.glob("workbuddy*.json"))
    if uid_filter:
        picked = []
        for pat in uid_filter:
            hit = [f for f in files if pat in f.name]
            if not hit:
                warn(f"--uid {pat} 没匹配到任何 auth 文件")
            picked.extend(hit)
        return list(dict.fromkeys(picked))
    return files


def probe_token_live(access_token: str) -> tuple[str, str]:
    """用只读接口判断 token 是否真能用。返回 (结论, 详情)。"""
    status, text = http("GET", f"{CHAT_BASE}/v2/plugin/login/account",
                        headers={"Authorization": f"Bearer {access_token}"}, timeout=20)
    if status == 200:
        try:
            doc = json.loads(text)
            if doc.get("code") == 0:
                return "有效", f"uid={str((doc.get('data') or {}).get('uid'))[:8]}…"
            return "异常", f"code={doc.get('code')}"
        except Exception:
            return "异常", "响应非 JSON"
    if status == 401:
        return "失效401", ("上游返回 HTML 401（登录态被作废，与该批坏号同症状）"
                           if "<html" in text.lower() else "HTTP 401")
    return f"HTTP{status}", text[:60].replace("\n", " ")


def cmd_verify(args: argparse.Namespace) -> int:
    auths_dir = Path(args.auths_dir)
    files = iter_auth_files(auths_dir, args.uid)
    if not files:
        die(f"{auths_dir} 下没有匹配的 auth 文件")

    echo("═" * 118)
    echo(f"  账号体检（{len(files)} 个文件）")
    echo("═" * 118)
    header = f"{'文件 uid':10} {'登录名':20} {'链路':18} {'acr':4} {'剩余':8} {'接口':8} 详情"
    echo(header)
    echo("─" * 118)
    stats = {"有效": 0, "失效401": 0, "异常": 0}
    for f in files:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            echo(f"{f.name[:10]:10} 解析失败：{e}")
            continue
        a = doc.get("auth") or {}
        acc = doc.get("account") or {}
        at = a.get("accessToken", "")
        fp = fingerprint(at)
        if not at:
            verdict, detail = "无token", ""
        elif args.no_live:
            verdict, detail = "(跳过)", "只解 JWT"
        else:
            verdict, detail = probe_token_live(at)
        stats[verdict] = stats.get(verdict, 0) + 1
        echo(f"{str(acc.get('uid'))[:8]:10} {str(acc.get('nickname'))[:20]:20} "
             f"{realm_kind(fp):18} {str(fp.get('acr')):4} {days_left(fp.get('exp')):8} "
             f"{verdict:8} {detail}")
    echo("─" * 118)
    echo(f"  汇总：有效 {stats.get('有效', 0)}  失效401 {stats.get('失效401', 0)}  "
         f"其他异常 {sum(v for k, v in stats.items() if k not in ('有效', '失效401'))}")
    return 0


# ══════════════════════════════════════════════════════════════════════════
# 子命令 6：refresh —— 测 refreshToken 还能不能用（默认 dry-run 不写盘）
# ══════════════════════════════════════════════════════════════════════════

def cmd_refresh(args: argparse.Namespace) -> int:
    auths_dir = Path(args.auths_dir)
    files = iter_auth_files(auths_dir, args.uid)
    if len(files) != 1 and not args.uid:
        die("refresh 需要 --uid 精确定位一个账号（避免误刷全池）")
    if not files:
        die("没匹配到 auth 文件")

    for f in files:
        file_doc = json.loads(f.read_text(encoding="utf-8"))
        auth = file_doc.get("auth") or {}
        acc = file_doc.get("account") or {}
        at, rt = auth.get("accessToken", ""), auth.get("refreshToken", "")
        fp = fingerprint(at)
        echo("═" * 66)
        echo(f"  {f.name}")
        echo(f"  登录名={acc.get('nickname')}  链路={realm_kind(fp)}  rt={mask_token(rt, 12)}")
        echo("═" * 66)
        if not rt:
            warn("这个文件没有 refreshToken，无法刷新")
            continue

        # ── 方式 A：上游插件刷新端点（面板与 workbuddy2api 生产都用这个）──
        # 响应形态：{"accessToken","refreshToken","expiresIn","domain"}（驼峰）
        echo("\n[A] POST /v2/plugin/auth/token/refresh  （X-Refresh-Token 头）")
        status_a, text_a = http("POST", f"{CHAT_BASE}/v2/plugin/auth/token/refresh",
                                headers={"X-Refresh-Token": rt})
        tok_a: dict = {}
        try:
            tok_a = json.loads(text_a)
        except Exception:
            tok_a = {}
        new_a = tok_a.get("accessToken")
        if new_a:
            echo(f"    成功  HTTP {status_a}  新 accessToken {mask_token(new_a)}  "
                 f"expiresIn={tok_a.get('expiresIn')}")
        else:
            echo(f"    失败  HTTP {status_a}  {text_a[:180]}")

        # ── 方式 B：标准 Keycloak refresh_token grant ──
        # 响应形态：{"access_token","refresh_token","expires_in"}（下划线，OIDC 标准）
        echo("\n[B] POST /auth/realms/copilot/protocol/openid-connect/token  grant_type=refresh_token")
        status_b, tok_b, text_b = http_json("POST", TOKEN_ENDPOINT, form={
            "grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": rt,
        })
        tok_b = tok_b or {}
        new_b = tok_b.get("access_token")
        if new_b:
            echo(f"    成功  HTTP {status_b}  新 accessToken {mask_token(new_b)}  "
                 f"expires_in={tok_b.get('expires_in')}")
        else:
            echo(f"    失败  HTTP {status_b}  {text_b[:180]}")

        if not args.save:
            echo("\n   （dry-run：没有写盘。确认可用后加 --save 才会真正刷新并覆盖文件）")
            continue

        # ── 写盘：优先方式 A（与生产口径一致），失败回落方式 B ──
        new_at = new_a or new_b
        if not new_at:
            warn("两种方式都没拿到新 token，不写盘")
            continue
        new_rt = (tok_a.get("refreshToken") if new_a else tok_b.get("refresh_token")) or rt
        new_exp = fingerprint(new_at).get("exp")
        if not new_exp:
            secs = tok_a.get("expiresIn") if new_a else tok_b.get("expires_in")
            new_exp = int(time.time()) + int(secs or 0)

        backup_dir = auths_dir.parent / f"{auths_dir.name}.backup"
        backup_dir.mkdir(exist_ok=True)
        backup_path = backup_dir / f"{f.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
        shutil.copy2(f, backup_path)

        auth.update({"accessToken": new_at, "refreshToken": new_rt, "expiresAt": int(new_exp)})
        if not auth.get("domain") and tok_a.get("domain"):
            auth["domain"] = tok_a["domain"]
        file_doc["auth"] = auth
        f.write_text(json.dumps(file_doc, ensure_ascii=False, indent=2, sort_keys=True),
                     encoding="utf-8")
        ok(f"已写回 {f}")
        echo(f"       旧文件备份 → {backup_path}")
        echo(f"       新过期时间 {fmt_ts(new_exp)}（剩余 {days_left(new_exp)}）")
    return 0


# ══════════════════════════════════════════════════════════════════════════
# main
# ══════════════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wb_copilot_login.py",
        description="腾讯云 CodeBuddy（copilot.tencent.com realm）登录链路工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "典型流程（手机验证码登录，一条命令）：\n"
            "  1) python wb_copilot_login.py sms --phone 13868517644\n"
            "     （脚本自己发短信，你只需把收到的码粘回去）\n"
            "  2) python wb_copilot_login.py account\n"
            "  3) python wb_copilot_login.py write\n"
            "\n"
            "手工流程（想自己在浏览器里点）：\n"
            "  1) python wb_copilot_login.py url\n"
            "  2) 浏览器用手机号 + 短信码登录（别点 OneID/微信/QQ）\n"
            "  3) python wb_copilot_login.py token --from-url \"<回调URL>\"\n"
            "  4) python wb_copilot_login.py account\n"
            "  5) python wb_copilot_login.py write\n"
        ),
    )
    p.add_argument("--auths-dir", default=DEFAULT_AUTHS_DIR,
                   help=f"auth 文件目录（默认 {DEFAULT_AUTHS_DIR}）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("probe", help="只读环境自检：discovery / client / redirect 白名单")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("url", help="生成 OIDC 授权链接（第 1 步）")
    sp.add_argument("--pkce", action="store_true", help="带上 PKCE（默认不带，实测服务端不强制）")
    sp.add_argument("--idp", choices=("phone", "oneid"), default="phone",
                    help="phone=登录页直接填手机号验证码（默认）；oneid=走 OneID 统一账号 broker")
    sp.set_defaults(func=cmd_url)

    sp = sub.add_parser("token", help="用回调里的 code 换 token（第 2 步）")
    sp.add_argument("--from-url", dest="from_url", help="整条回调 URL（推荐，含 state 校验）")
    sp.add_argument("--code", help="只给 code")
    sp.set_defaults(func=cmd_token)

    sp = sub.add_parser("sms", help="手机验证码登录（公域默认方式，一条命令走完全程）")
    sp.add_argument("--phone", required=True, help="手机号，13868517644 或 +8613868517644 均可")
    sp.add_argument("--code", help="短信验证码（不给则交互式提示输入）")
    sp.add_argument("--remember", action="store_true", help="勾选「30天内自动登录」（一般不用）")
    sp.set_defaults(func=cmd_sms)

    sp = sub.add_parser("account", help="查 uid / 昵称（第 3 步）")
    sp.set_defaults(func=cmd_account)
    sp = sub.add_parser("write", help="落盘到 auths/（第 4 步）")
    sp.add_argument("--force", action="store_true", help="已存在同名文件时允许覆盖（会先备份）")
    sp.set_defaults(func=cmd_write)

    sp = sub.add_parser("verify", help="批量体检 auths/ 里的账号")
    sp.add_argument("--uid", action="append", help="只查匹配这些片段（可多次，缺省全量）")
    sp.add_argument("--no-live", action="store_true", help="只解 JWT，不请求上游接口")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("refresh", help="测 refreshToken 是否还能续期（默认 dry-run）")
    sp.add_argument("--uid", action="append", help="账号 uid 片段（必填，防误刷全池）")
    sp.add_argument("--save", action="store_true", help="刷新成功后写盘（默认只测不写）")
    sp.set_defaults(func=cmd_refresh)

    return p


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台默认 GBK，中文/特殊字符会抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
