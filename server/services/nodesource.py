"""节点源：订阅链接与 v2rayN 节点库 → 统一节点表 + sing-box outbound。

契约见 `docs/节点探测与线路生成.md`（**冻结**；要改先改代码里的调用点）。
本模块只负责「读」与「转换」，不探测、不起进程、不写上游配置：

  · 订阅：`base64(每行一条 vless / hysteria2 分享链接)`，也容忍直接给明文；
  · v2rayN：**只读**打开 `guiConfigs/guiNDB.db` 的 `ProfileItem` 表（缓存，会过时）；
  · 两条源都转成 4.1 的节点 dict，其中 `outbound` 是 sing-box 的 outbound 对象，
    **不带 `tag`、不带 `detour`** —— 那是调用方（探测 / 落地）的事。这里一旦加了
    tag，临时实例里就会指向一个不存在的 outbound（`detour: front` 同理，探测侧
    自己按需补）。

四条必须守住的性质（都踩过坑）：

1. **凭据不外泄**：订阅凭据有两种放法，两种都得挡 —— 查询参数（`?OwO=…`）和
   路径末段（xboard 面板的 `/api/v1/pq/<token>`）。对外一律走 `mask_url`；编辑时
   提交脱敏串回来，用 `keep_secret` 还原（**两处位置都要还原**，否则用户点一次
   「保存」就把订阅地址存坏了）。节点 `uuid` / `password` 只出现在 `outbound` 里，
   4.1 的其它字段一概不带。
2. **转不成 outbound 的节点照样列出来**：`usable=False` + `reason` 说清缺什么。
   实测 reality / hysteria2 经前置 socks 大概率失败，但那是**探测侧**的结论；
   源侧提前过滤掉就等于让界面无法解释「为什么少了 40 条」。
3. **信息行不进节点表**，而且有两种形态：一是订阅前几行「剩余流量 / 套餐到期」
   这类**纯文本行**（v2rayN 库里也存着同样两行）；二是**链接是真的、备注却是
   公告**——机场把公告写进第一条 vless 链接的 `#` 片段，链接仍指向那台真节点。
   后一种更阴险：它与真节点 host/path 完全相同，留下来就会在 apply 时撞车成两条
   重复线路。两道过滤共用同一套关键词。
4. **失败不静默**：订阅拉不动、db 不存在、某类节点全转不了，都要进 `problems`，
   而不是返回一个空列表让人以为「机场没节点了」。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from .. import config
from .tencent import _atomic_write_json

# 只测这三个区域（顺序即界面上的显示顺序）。
REGION_ORDER = ('JP', 'SG', 'HK')

# 两条实测订阅（2026-10-21，见文档第 2 节）。`url` 里的查询参数就是订阅凭据，
# 对外一律脱敏；这里存的是**默认值**，用户改过之后以库里的为准。
DEFAULT_SUBS = [
    {'name': '良心云',
     'url': 'https://liangxin.xyz/api/v1/liangxin?OwO=cf47efe925438fc497e5a44830e44eb3',
     'enabled': True},
    {'name': '亏钱',
     'url': 'https://dash.xn--cp3a08l.com/api/v1/pq/61723791a413806fc152016f62d03d72',
     'enabled': True},
]

MASK = '***'
# 凭据形状的路径末段：xboard / v2board 这类面板把订阅 token 放在**路径**里
# （`/api/v1/pq/61723791a413806fc152016f62d03d72`），只看查询参数会明文回显。
# 判定刻意收紧到「纯字母数字/下划线/连字符，且 ≥16 位」：正常路径段
# （`liangxin` 8 位、`api`、`v1`、`pq`）都不会被误伤。
CREDENTIAL_SEGMENT_RE = re.compile(r'[A-Za-z0-9_-]{16,}')
SETTINGS_KEY = 'node_scan'
# 节点表缓存的有效期（秒）。5 分钟足够点开面板不用等，又不至于拿半天前的旧表去探测。
CACHE_TTL = 300
# 某个源上一次失败后，这段时间内不再去打它（秒）。机场前面挂着 Cloudflare，
# 被限流时回 `429 / error code: 1015 / Retry-After: 5`：连着点刷新只会把窗口拖长。
# 60 秒足够让 1015 过去，用户再点一次「刷新列表」就能拿回全部节点。
RETRY_COOLDOWN = 60
# 订阅站的返回内容按 UA 变（有的给 clash yaml、有的给明文）。用 v2rayN 的 UA
# 拿到的就是**标准 base64 列表**——这正是解析器认的形态，别换成浏览器 UA。
SUB_USER_AGENT = 'v2rayN/7.4'

# 信息行关键词：备注或整行命中就丢掉。订阅和 v2rayN 库两边都用它。
INFO_WORDS = ('剩余流量', '到期', '重置', '套餐', '官网', '订阅')

# v2rayN 的 `ProfileItem.ConfigType` → 协议名。
#
# 这张表**不是照抄 v2rayN 的枚举顺序猜的**，是用本机那份库反证出来的：
# 同一个 v2rayN 目录下 `binConfigs/configTest*.json`（它自己生成的 xray 配置）
# 里，`ConfigType=5` 的行对应 `"protocol": "vless"`（ws+tls 与 tcp+reality+
# `flow: xtls-rprx-vision` 两种形态），`ConfigType=7` 的行对应
# `"protocol": "hysteria"` + `"version": 2`（`pinnedPeerCertSha256` 对应
# `ProfileItem.CertSha`、`udphop.ports` 对应 `ProfileItem.Ports`）。
# 于是 VLESS 及之后的类型号比常见资料里的枚举整体大 1，按此推：6 = trojan、8 = tuic。
# 表里没有的类型号一律按「未知」处理（usable=False），不硬猜一个协议名——
# 猜错的结果是拿错的密码去握手，报错还会指向别的原因。
CONFIG_TYPES = {
    1: 'vmess',
    2: 'ss',
    3: 'socks',
    5: 'vless',
    6: 'trojan',
    7: 'hysteria2',
    8: 'tuic',
}

# 4.1 的字段集：对外（`load_nodes` 返回值）只留这些，别的键一律滤掉。
NODE_FIELDS = ('id', 'source', 'source_name', 'remark', 'region', 'protocol',
               'server', 'port', 'tls', 'reality', 'transport', 'usable',
               'reason', 'outbound')

# v2rayN 的实测位置（文档第 2 节）与 sub2api 里的那份 shim。
# 都只是**候选**：先看设置里的 `db_path`，推不出目录才退到这里。
V2RAYN_DEFAULT_ROOTS = (
    Path(r'D:\Users\Administrator\Documents\WXWork\1688857072317589\Cache\File'
         r'\2026-04\v2rayN-windows-64\v2rayN-windows-64'),
    Path(r'E:\codex_pro\sub2api\runtime\tools\v2rayn-shim'),
)

# 内存里那份缓存（同一进程内不必每次读盘）。落盘的副本在
# `config.NODESCAN_DIR / 'nodes-cache.json'`，两者都带 CACHE_TTL。
_MEM_CACHE: dict | None = None


# ── 小工具 ───────────────────────────────────────────────
def _to_int(value: object, default: int = 0) -> int:
    """宽松取整（链接里端口是字符串、db 里是 INTEGER，两种都得吃）。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _truthy(value: object) -> bool:
    """`1/true/yes/on` 判真（链接里的 `insecure=1`、db 里的 `AllowInsecure='true'`）。"""
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _clamp_int(value: object, low: int, high: int, default: int) -> int:
    try:
        number = int(value)          # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _usable_path(value: object) -> Path | None:
    """把配置里的路径规整成 Path；没配返回 None。

    注意 `Path('')` 是 `.`（当前目录）——它存在，但显然不是用户要的路径。
    不把 `.` 也当空处理的话，「没配」会被误判成「配了当前目录」，于是
    `find_v2rayn_db` 会一本正经地返回仓库根目录。
    """
    text = str(value or '').strip()
    if not text or text == '.':
        return None
    return Path(text)


def _query(text: str) -> dict[str, str]:
    """查询串 → 小写键的 dict。

    链接里的键大小写不统一（`serviceName` / `pinSHA256` / `allowInsecure`），
    统一按小写取，省掉每个键两三种写法各写一遍。
    """
    out: dict[str, str] = {}
    for key, value in parse_qsl(text or '', keep_blank_values=True):
        out[key.strip().lower()] = value
    return out


def _split_fragment(text: str) -> tuple[str, str]:
    """拆出 (主体, 备注)。备注是 URL 编码的国旗 + 中文名，必须 unquote。"""
    body, _, fragment = text.partition('#')
    return body, unquote(fragment)


def _hostport(text: str) -> tuple[str, int]:
    """`host:port` → (host, port)；也认 IPv6 的 `[::1]:443` 与缺失端口的形态。"""
    value = str(text or '').strip().strip('/')
    if value.startswith('['):
        host, _, rest = value.partition(']')
        return host.lstrip('['), _to_int(rest.lstrip(':'), 0)
    host, _, port = value.rpartition(':')
    if not host:
        return value, 0
    return host, _to_int(port, 0)


def _split_body(body: str) -> tuple[str, str, int, str]:
    """把 `userinfo@host:port?query` 拆成 (userinfo, host, port, query)。"""
    head, _, query = body.partition('?')
    userinfo, _, hostport = head.rpartition('@')
    host, port = _hostport(hostport)
    return userinfo, host, port, query


def _b64decode(text: str) -> str:
    """宽松 base64 解码：urlsafe / 标准、缺 padding、夹换行都能吃；失败返回 ''。

    订阅内容是外部输入，长得像 base64 不等于就是 base64（明文列表也常见），
    所以这里绝不抛异常，交给调用方按「有没有解出链接」判断走哪条路。
    """
    compact = ''.join(str(text or '').split())
    if not compact:
        return ''
    padded = compact + '=' * (-len(compact) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            return decoder(padded.encode('ascii')).decode('utf-8', 'replace')
        except (binascii.Error, ValueError, UnicodeEncodeError):
            continue
    return ''


def _is_info_line(text: str) -> bool:
    """这行/这条备注是不是「剩余流量 / 套餐到期」这类信息行。"""
    return any(word in str(text or '') for word in INFO_WORDS)


def _identity(outbound: dict) -> tuple[str, str]:
    """去重用的 (凭据, 路径)。

    同一个 `server:port` 上不同 uuid（或不同 ws path）是**不同节点**，只按
    `server:port` 去重会把一整批节点压成一条。
    """
    secret = str(outbound.get('uuid') or outbound.get('password') or '')
    transport = outbound.get('transport') or {}
    path = str(transport.get('path') or transport.get('service_name') or '')
    return secret, path


def _node_id(source: str, source_name: str, server: str, port: int,
             secret: str, path: str) -> str:
    """稳定 id：`source:source_name:sha1(server|port|uuid|path)[:8]`。

    必须稳定 —— 界面勾选、探测结果、apply 的「按 id 复用已有线路名」都靠它。
    所以算 sha1 的输入里**不能有备注**（机场改备注是常事）。
    """
    raw = f'{server}|{port}|{secret}|{path}'
    digest = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]
    return f'{source}:{source_name}:{digest}'


# ── 设置（面板设置 key = node_scan）────────────────────────
def _defaults() -> dict:
    """默认设置。每次都新建一份：`subs` 是列表，共享同一份会被就地改掉。"""
    return {
        'subs': [dict(sub) for sub in DEFAULT_SUBS],
        'db_path': '',
        'db_enabled': False,
        'regions': list(REGION_ORDER),
        'front_port': int(config.NODESCAN_FRONT_PORT),
        'singbox_exe': '',
        'concurrency': 1,
        'timeout': 8,
        # 源名 → 上次拉取时间 / 上次失败原因。放在设置里（而不是另开文件）：
        # 面板的源卡片和「订阅地址」是同一张卡片的两个字段，分开存早晚会不一致。
        # **必须列在这里**：`settings()` 只认 `_defaults()` 里有的键，漏了就会被过滤掉，
        # 界面上的「上次拉取」永远是「从未拉取」。
        'fetched_at': {},
        'errors': {},
        # 源名 → 上次拉到的条数。落库（而不是从节点缓存里数）是因为缓存可能压根
        # 没写：有源失败时我们故意不写缓存，卡片上的条数不能因此变成 0。
        'counts': {},
    }


def _stored() -> dict:
    """库里存的那份设置；读不到就当没存过（首启动 / 库还没建）。"""
    try:
        from .. import db
        value = db.get_setting(SETTINGS_KEY, {}) or {}
    except Exception:            # noqa: BLE001 —— 设置读不到不该让整个模块不可用
        return {}
    return value if isinstance(value, dict) else {}


def _clean_subs(value: object) -> list[dict] | None:
    """规整订阅列表；传入的不是列表时返回 None（= 这一项本次不改）。"""
    if not isinstance(value, list):
        return None
    out: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        url = str(item.get('url') or '').strip()
        if not name and not url:
            continue
        out.append({'name': name or '订阅', 'url': url,
                    'enabled': item.get('enabled', True) is not False})
    return out


def _clean_regions(value: object) -> list[str]:
    """区域只认 REGION_ORDER 里的三个，顺序也按它排。

    全不选时回落到「全选」：区域是「测哪些」的默认值，空集等于什么都测不了，
    与其让按钮点了没反应，不如把三区都放回来（界面上看得出来）。
    """
    if not isinstance(value, list):
        return list(REGION_ORDER)
    picked = {str(item).strip().upper() for item in value}
    ordered = [region for region in REGION_ORDER if region in picked]
    return ordered or list(REGION_ORDER)


def settings() -> dict:
    """当前节点探测设置：库里存的 + 默认值回填 + 类型钳制。

    **钳制写在这里而不是保存时**：库里的值可能是旧版本写进去的（或手改坏的），
    每次读都过一遍才能保证调用方拿到的永远是可用的形状（并发 1~4、超时 1~60）。
    """
    out = _defaults()
    stored = _stored()
    for key in out:
        if key not in stored:
            continue
        value = stored[key]
        if key == 'subs':
            subs = _clean_subs(value)
            if subs is not None:
                out['subs'] = subs
            continue
        out[key] = value
    out['db_path'] = str(out.get('db_path') or '').strip()
    out['db_enabled'] = bool(out.get('db_enabled'))
    out['singbox_exe'] = str(out.get('singbox_exe') or '').strip()
    out['regions'] = _clean_regions(out.get('regions'))
    out['front_port'] = _clamp_int(out.get('front_port'), 1, 65535,
                                   int(config.NODESCAN_FRONT_PORT))
    # 并发上限 4：所有节点共用同一个 front（socks 10808），并发高了会把本来
    # 可用的节点挤成超时（`/api/proxy-routes/probe-all` 的注释里踩过这个坑）。
    out['concurrency'] = _clamp_int(out.get('concurrency'), 1, 4, 1)
    out['timeout'] = _clamp_int(out.get('timeout'), 1, 60, 8)
    # 源名 → 上次拉取时间 / 失败原因：手改坏的形状（列表、字符串）一律当空表，
    # 界面按「从未拉取」显示，比抛 500 好。
    out['fetched_at'] = _clean_int_map(out.get('fetched_at'))
    out['errors'] = _clean_str_map(out.get('errors'))
    out['counts'] = _clean_int_map(out.get('counts'))
    return out


def _clean_int_map(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, int] = {}
    for key, item in value.items():
        try:
            out[str(key)] = int(item or 0)
        except (TypeError, ValueError):
            continue
    return out


def _clean_str_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item)[:300] for key, item in value.items() if item is not None}


def _deep_merge(base: dict, patch: dict) -> dict:
    """深合并：dict 递归合并，其它类型（含列表）整体替换。

    列表不合并是刻意的：`subs` 的合并没有意义（删掉一条订阅、调一次顺序都得
    生效），合并只会让「删不掉」变成 bug。
    """
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _mask_path(path: str) -> str:
    """路径末段若是凭据形状（`/api/v1/pq/<32 位 hex>`）就换成 `***`。

    只动**最后一段**：主机名与 `/api/v1/pq` 这类中间段要留着，界面上才能看出
    「这是哪个面板的哪个接口」——用户排查时正是靠这个。
    已经是 `***` 的不会被再处理（`*` 不在字符集里），所以反复脱敏是幂等的。
    """
    segments = str(path or '').split('/')
    if len(segments) < 2:                 # 只有 '' 或单段（`/api`）时不动
        return path
    if CREDENTIAL_SEGMENT_RE.fullmatch(segments[-1]):
        segments[-1] = MASK
    return '/'.join(segments)


def _restore_path_secret(old_path: str, new_path: str) -> tuple[str, bool]:
    """`new` 的路径末段是 `***` 时，用 `old` 的末段填回。

    返回 `(路径, 是否没填回来)`：填不回来时这一段先删掉，由 `keep_secret` 决定
    要不要整条放弃（见那里的说明）。
    """
    segments = str(new_path or '').split('/')
    if not segments or segments[-1] != MASK:
        return new_path, False
    old_segments = str(old_path or '').split('/')
    old_last = old_segments[-1] if old_segments else ''
    if old_last and old_last != MASK and CREDENTIAL_SEGMENT_RE.fullmatch(old_last):
        segments[-1] = old_last
        return '/'.join(segments), False
    segments.pop()
    return '/'.join(segments), True


def mask_url(url: str) -> str:
    """脱敏：查询参数的**值**与凭据形状的**路径末段**换成 `***`。

    订阅凭据有两种放法，两种都要挡：
      · 查询参数（良心云 `?OwO=…`）→ `https://liangxin.xyz/api/v1/liangxin?OwO=***`
      · 路径末段（亏钱这种 xboard 面板 `/api/v1/pq/<token>`）
        → `https://dash.xn--cp3a08l.com/api/v1/pq/***`
    键名、主机名、中间路径一律保留 —— 界面上要能看出「这是哪个机场的哪个接口」。
    """
    value = str(url or '').strip()
    if not value:
        return ''
    try:
        parts = urlsplit(value)
    except ValueError:
        return MASK
    path = _mask_path(parts.path)
    if not parts.query:
        return urlunsplit((parts.scheme, parts.netloc, path, '', parts.fragment))
    pairs = [(key, MASK if item else '')
             for key, item in parse_qsl(parts.query, keep_blank_values=True)]
    # safe='*' 是必须的：`quote` 默认会把 `*` 转成 `%2A`，于是脱敏串变成
    # `OwO=%2A%2A%2A`——界面上认不出这是占位符，`keep_secret` 也就填不回来。
    query = urlencode(pairs, safe='*')
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def keep_secret(old: str, new: str) -> str:
    """把 `new` 里被脱敏成 `***` 的查询参数值 / 路径末段，用 `old` 里对应的值填回。

    为什么按「参数值 / 末段」而不是整串替换：用户改的通常只是域名或路径，凭据不该
    因此被迫重新粘贴一遍（同 `proxyroutes.keep_secret` 的取向）。

    **填不回来时整条退回 `old`，绝不把残缺的订阅地址落库。**
    这条是救回来的：早先的写法是「填不回来就把那段删掉」，于是只要有一轮 `old`
    已经是脱敏后的值（比如把界面上的 `…?OwO=***` 原样提交回来），存下来的就变成
    `https://liangxin.xyz/api/v1/liangxin`（查询串丢了）、`…/api/v1/pq`（token
    丢了）。从此这个源一条节点也拉不到，而界面上看不出任何异常 —— 凭据一旦没了，
    再保存多少次都填不回来。宁可这一轮不改，也不能把能用的地址换成不能用的。
    """
    text = str(new or '').strip()
    if not text:
        # 交上来一个空地址：多半是界面状态没同步（拿空 state 覆盖了真值）。
        # 旧值有内容就守住它 —— 订阅地址是**唯一**能换回节点的凭据，
        # 被一次空提交抹掉之后，界面上再也填不回来。
        return str(old or '').strip()
    if MASK not in text:
        return text
    try:
        parts = urlsplit(text)
        old_parts = urlsplit(str(old or ''))
        known = dict(parse_qsl(old_parts.query, keep_blank_values=True))
    except ValueError:
        return text
    pairs: list[tuple[str, str]] = []
    unresolved = False
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if value != MASK:
            pairs.append((key, value))
        elif known.get(key):
            pairs.append((key, known[key]))
        else:
            unresolved = True
    query = urlencode(pairs, safe='*') if pairs else ''
    path, path_unresolved = _restore_path_secret(old_parts.path, parts.path)
    if unresolved or path_unresolved:
        # 旧值本身就是空的（第一次填 URL）时没什么可保，按删除处理；
        # 旧值有内容就原样保住它。
        if str(old or '').strip():
            return str(old).strip()
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def save_settings(patch: dict) -> dict:
    """深合并后落库，返回**最新的** settings()（调用方直接用返回值回显）。

    `subs` 整体替换（列表合并没意义），其中 `url` 带 `***` 的用旧值填回凭据。
    """
    if not isinstance(patch, dict):
        raise ValueError('设置必须是对象')
    current = settings()
    merged = _deep_merge(current, patch)
    if 'subs' in patch:
        merged['subs'] = _merge_sub_secrets(current['subs'], patch['subs'])
    from .. import db
    db.set_setting(SETTINGS_KEY, merged)
    return settings()


def _merge_sub_secrets(old_subs: list[dict], new_subs: object) -> list[dict]:
    """新提交的订阅列表：按名字（认不出再按脱敏串）找回旧 URL 的凭据。"""
    cleaned = _clean_subs(new_subs)
    if cleaned is None:
        return [dict(sub) for sub in old_subs]
    out: list[dict] = []
    for sub in cleaned:
        old_url = ''
        for old in old_subs:
            if old.get('name') == sub['name']:
                old_url = str(old.get('url') or '')
                break
        if not old_url:
            # 名字被改过：脱敏后一模一样说明是同一条订阅（主机 + 路径 + 参数名都相同）。
            masked = mask_url(sub['url'])
            for old in old_subs:
                if mask_url(str(old.get('url') or '')) == masked:
                    old_url = str(old.get('url') or '')
                    break
        out.append({**sub, 'url': keep_secret(old_url, sub['url'])})
    return out


# ── 区域判定 ─────────────────────────────────────────────
# 国旗 → 区域。emoji 是「区域指示符」两个码位拼出来的，直接按字面量匹配最稳。
FLAG_REGIONS = {'🇯🇵': 'JP', '🇸🇬': 'SG', '🇭🇰': 'HK'}

# 关键词 → 区域（先中文再缩写，大小写不敏感；`jp` 这类两字母缩写容易误伤，
# 所以只在「备注里没有任何国旗」时才用，且只在备注/域名里找）。
KEYWORD_REGIONS = (
    ('JP', ('日本', '东京', '大阪', 'japan', 'tokyo', 'osaka', 'jp')),
    ('SG', ('新加坡', '狮城', 'singapore', 'sg')),
    ('HK', ('香港', '港', 'hongkong', 'hong kong', 'hk')),
)


def region_of(remark: str, server: str = '') -> str:
    """备注 → 'JP' | 'SG' | 'HK' | ''（识别不出）。

    顺序：先看国旗（最准，机场几乎都会加），再看备注里的关键词，最后才看
    服务器域名（`jp1-lx.…` 这类命名很常见）。识别不出一律返回 `''`——
    归到「其它」比猜一个区域再拿它去分配线路安全（线路名是按区域取的）。
    """
    text = str(remark or '')
    for flag, region in FLAG_REGIONS.items():
        if flag in text:
            return region
    lowered = text.lower()
    for region, words in KEYWORD_REGIONS:
        if any(word in lowered for word in words):
            return region
    host = str(server or '').lower()
    for region, words in KEYWORD_REGIONS:
        if any(word in host for word in words):
            return region
    return ''


# ── 分享链接 → outbound ──────────────────────────────────
def _transport(network: str, *, path: str = '', host: str = '') -> dict:
    """查询串/库列 → sing-box `transport`。空 dict = 不加（走默认 tcp）。

    只覆盖实测出现的形态：ws 是绝对主力（`tls + ws` 那 36 条），grpc/http 顺手
    带上，其它网络类型按原样透传（sing-box 认不认是它的事，至少不会悄悄变成 tcp）。
    """
    net = str(network or '').strip().lower()
    if net in ('', 'tcp', 'raw'):
        return {}
    if net == 'ws':
        transport = {'type': 'ws', 'path': path or '/'}
        if host:
            # Host 头与 path 一起决定机场那边认哪个入口，缺一个就是 404/403。
            transport['headers'] = {'Host': host}
        return transport
    if net == 'grpc':
        return {'type': 'grpc', 'service_name': path or ''}
    if net in ('http', 'h2'):
        return {'type': 'http', 'path': path or '/', 'host': [host] if host else []}
    return {'type': net}


def _build_outbound(protocol: str, server: str, port: int, *, secret: str = '',
                    network: str = 'tcp', tls_on: bool = False, reality: bool = False,
                    sni: str = '', fingerprint: str = 'chrome', path: str = '',
                    host: str = '', flow: str = '', public_key: str = '',
                    short_id: str = '', insecure: bool = False,
                    method: str = '') -> tuple[dict | None, str]:
    """按协议拼 sing-box outbound，返回 (outbound, 缺失说明)。

    分享链接与 v2rayN 库走的是**同一个**函数：两边字段名不同但语义一样
    （`Id` = uuid/密码、`StreamSecurity` = security、`CertSha` = 证书钉扎），
    各写一份迟早会漂移——比如只给链接补了 `flow`，库里的 reality 节点就废了。

    缺关键字段时返回 `(None, '缺少 xxx')`，由调用方写进 `usable=False` 的 reason。
    """
    missing: list[str] = []
    if not server:
        missing.append('服务器地址')
    if not port:
        missing.append('端口')
    if protocol in ('vless', 'vmess') and not secret:
        missing.append('uuid')
    if protocol in ('trojan', 'hysteria2') and not secret:
        missing.append('password')
    if protocol == 'ss' and not method:
        missing.append('加密方式(method)')
    # hysteria2 没有 sni 就没法握手（服务端要求 SNI 且证书要能验），这是硬缺字段；
    # vless/vmess 缺 sni 还能退回用主机名，不算缺。
    if protocol == 'hysteria2' and not sni:
        missing.append('sni')
    if reality and not public_key:
        missing.append('public_key(pbk)')
    if missing:
        return None, '缺少 ' + '、'.join(missing)

    outbound: dict = {
        'type': 'shadowsocks' if protocol == 'ss' else protocol,
        'server': server,
        'server_port': int(port),
    }
    if protocol in ('vless', 'vmess'):
        outbound['uuid'] = secret
    elif protocol in ('trojan', 'hysteria2'):
        outbound['password'] = secret
    elif protocol == 'ss':
        outbound['method'] = method
        outbound['password'] = secret

    if protocol == 'vmess':
        # vmess 的加密协商方式：实测这批订阅/库里都是 `auto`，写死比漏写安全
        # （sing-box 的 vmess outbound 要求 security 字段，缺了启动就报错）。
        outbound['security'] = 'auto'
        outbound['alter_id'] = 0
    if protocol == 'vless' and flow:
        # `flow: xtls-rprx-vision` 是 reality+tcp 形态的必需项（少了服务端直接断流）。
        outbound['flow'] = flow

    if tls_on or protocol == 'hysteria2':
        tls: dict = {'enabled': True, 'server_name': sni or server}
        if protocol != 'hysteria2':
            # uTLS 指纹：机场按 `fp` 分客户端，缺了会被当成「不认识的客户端」。
            # 默认 chrome（实测里 chrome/ios/safari 三种都有，chrome 最常见）。
            tls['utls'] = {'enabled': True, 'fingerprint': fingerprint or 'chrome'}
        if insecure:
            tls['insecure'] = True
        if reality:
            tls['reality'] = {'enabled': True, 'public_key': public_key,
                              'short_id': short_id or ''}
        outbound['tls'] = tls

    transport = _transport(network, path=path, host=host)
    if transport:
        outbound['transport'] = transport
    return outbound, ''


def _node(*, protocol: str, remark: str, server: str, port: int, tls: bool,
          reality: bool, transport: str, outbound: dict | None = None,
          reason: str = '') -> dict:
    """组装 4.1 节点 dict（`id` / `source` / `source_name` 由调用方补）。

    `usable` 只看「有没有 outbound」：有了就能起临时实例去测，没有就只能如实
    报原因。这样探测侧不必再判断一遍协议支持性。
    """
    return {
        'remark': str(remark or '').strip(),
        'region': region_of(remark, server),
        'protocol': protocol,
        'server': server,
        'port': int(port or 0),
        'tls': bool(tls),
        'reality': bool(reality),
        'transport': transport,
        'usable': outbound is not None,
        'reason': '' if outbound is not None else (reason or '无法转换'),
        'outbound': outbound or {},
    }


def _parse_vless(link: str) -> dict:
    """`vless://uuid@host:port?security=tls|reality&type=ws|tcp&…#备注`"""
    body, remark = _split_fragment(link[len('vless://'):])
    uuid, host, port, query = _split_body(body)
    q = _query(query)
    security = (q.get('security') or '').lower()
    reality = security == 'reality'
    tls_on = security in ('tls', 'reality')
    network = (q.get('type') or 'tcp').lower()
    host_header = q.get('host') or ''
    outbound, reason = _build_outbound(
        'vless', host, port,
        secret=unquote(uuid),
        network=network,
        tls_on=tls_on,
        reality=reality,
        # ws 形态下 sni 与 Host 常常分开写；tcp 形态下只有 sni（reality 靠它伪装）。
        sni=q.get('sni') or q.get('peer') or (host_header if network == 'ws' else ''),
        fingerprint=q.get('fp') or 'chrome',
        path=q.get('path') or '',
        host=host_header,
        flow=q.get('flow') or '',
        public_key=q.get('pbk') or '',
        short_id=q.get('sid') or '',
        insecure=_truthy(q.get('allowinsecure')) or _truthy(q.get('insecure')),
    )
    return _node(protocol='vless', remark=remark, server=host, port=port, tls=tls_on,
                 reality=reality, transport=network, outbound=outbound, reason=reason)


def _parse_vmess(link: str) -> dict | None:
    """`vmess://base64(JSON)`（备注在 JSON 的 `ps` 里，偶尔也在 `#` 后面）。"""
    body, remark = _split_fragment(link[len('vmess://'):])
    raw = _b64decode(body) or body
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    remark = remark or str(data.get('ps') or '')
    host = str(data.get('add') or '').strip()
    port = _to_int(data.get('port'), 0)
    network = str(data.get('net') or 'tcp').lower()
    tls_on = str(data.get('tls') or '').lower() in ('tls', 'reality')
    host_header = str(data.get('host') or '')
    outbound, reason = _build_outbound(
        'vmess', host, port,
        secret=str(data.get('id') or '').strip(),
        network=network,
        tls_on=tls_on,
        sni=str(data.get('sni') or host_header or ''),
        fingerprint=str(data.get('fp') or 'chrome'),
        path=str(data.get('path') or ''),
        host=host_header,
    )
    return _node(protocol='vmess', remark=remark, server=host, port=port, tls=tls_on,
                 reality=False, transport=network, outbound=outbound, reason=reason)


def _parse_trojan(link: str) -> dict:
    """`trojan://password@host:port?sni=…&type=ws&path=…#备注`（默认就是 tls）。"""
    body, remark = _split_fragment(link[len('trojan://'):])
    password, host, port, query = _split_body(body)
    q = _query(query)
    security = (q.get('security') or 'tls').lower()
    reality = security == 'reality'
    tls_on = security in ('tls', 'reality')
    network = (q.get('type') or 'tcp').lower()
    host_header = q.get('host') or ''
    outbound, reason = _build_outbound(
        'trojan', host, port,
        secret=unquote(password),
        network=network,
        tls_on=tls_on,
        reality=reality,
        sni=q.get('sni') or q.get('peer') or (host_header if network == 'ws' else ''),
        fingerprint=q.get('fp') or 'chrome',
        path=q.get('path') or '',
        host=host_header,
        public_key=q.get('pbk') or '',
        short_id=q.get('sid') or '',
        insecure=_truthy(q.get('allowinsecure')) or _truthy(q.get('insecure')),
    )
    return _node(protocol='trojan', remark=remark, server=host, port=port, tls=tls_on,
                 reality=reality, transport=network, outbound=outbound, reason=reason)


def _parse_ss(link: str) -> dict:
    """shadowsocks 的两种写法：

      · SIP002：`ss://base64url(method:password)@host:port#备注`
      · 老写法：`ss://base64(method:password@host:port)#备注`
    也有机场直接给明文 `method:password`，同样认（base64 里不可能出现 `:`，
    所以「userinfo 里有冒号」就是明文，不用猜）。
    """
    body, remark = _split_fragment(link[len('ss://'):])
    head, _, query = body.partition('?')
    q = _query(query)
    method = password = ''
    if '@' in head:
        userinfo, _, hostport = head.rpartition('@')
        if ':' in userinfo:
            method, _, password = userinfo.partition(':')
            method, password = unquote(method), unquote(password)
        else:
            decoded = _b64decode(userinfo)
            method, _, password = decoded.partition(':')
        host, port = _hostport(hostport)
    else:
        decoded = _b64decode(head)
        userinfo, _, hostport = decoded.rpartition('@')
        method, _, password = userinfo.partition(':')
        host, port = _hostport(hostport)
    outbound, reason = _build_outbound(
        'ss', host, port, secret=password, method=method.strip(),
        network='tcp', tls_on=False,
        insecure=_truthy(q.get('allowinsecure')),
    )
    return _node(protocol='ss', remark=remark, server=host, port=port, tls=False,
                 reality=False, transport='tcp', outbound=outbound, reason=reason)


def _parse_hysteria2(link: str) -> dict:
    """`hysteria2://auth@host:port?sni=…&insecure=1&pinSHA256=…#备注`

    注意 `pinSHA256`（证书钉扎）**不进 outbound**：sing-box 的 outbound TLS 只有
    `certificate_public_key_sha256`（钉公钥），没有钉整张证书的字段；把证书
    sha256 塞进去只会让握手必然失败。这里如实记在注释里，探测失败时按协议
    归因（实测经前置 socks 也基本全失败）。
    """
    body, remark = _split_fragment(link[len('hysteria2://'):])
    auth, host, port, query = _split_body(body)
    q = _query(query)
    outbound, reason = _build_outbound(
        'hysteria2', host, port,
        secret=unquote(auth),
        network='tcp',
        tls_on=True,
        sni=q.get('sni') or q.get('peer') or '',
        insecure=_truthy(q.get('insecure')),
    )
    return _node(protocol='hysteria2', remark=remark, server=host, port=port, tls=True,
                 reality=False, transport='tcp', outbound=outbound, reason=reason)


def _parse_other(scheme: str, link: str) -> dict:
    """认得出是分享链接、但协议不在覆盖范围内（tuic / ssr / socks / http…）。

    照样出一条 `usable=False` 的记录：机场换协议是常事，界面要能说出「这几条
    是 tuic，暂不支持」，而不是让它们凭空消失。
    """
    body, remark = _split_fragment(link.split('://', 1)[1])
    _userinfo, host, port, _query_text = _split_body(body)
    return _node(protocol=scheme, remark=remark, server=host, port=port, tls=False,
                 reality=False, transport='', outbound=None, reason='协议暂不支持')


# 协议 → 解析器。键是链接 scheme（`hy2` 是 hysteria2 的常见别名）。
PARSERS = {
    'vless': _parse_vless,
    'vmess': _parse_vmess,
    'trojan': _parse_trojan,
    'ss': _parse_ss,
    'hysteria2': _parse_hysteria2,
    'hy2': _parse_hysteria2,
}


def parse_share_link(link: str) -> dict | None:
    """单条分享链接 → 4.1 节点 dict（不含 `id` / `source` / `source_name`）。

    返回 `None` 有两种情况，都是「这条不该进节点表」：
      1. 这行根本不是分享链接（说明文字、空行、纯公告）；
      2. **链接是真的、备注却是公告**——实测两个机场都把公告写在第一条 vless
         链接的 `#` 片段里（`剩余流量：63.05 GB`），而链接指向的是 `jp1` 那台
         真节点（host/path 与真正的 `🇯🇵日本高速01` 一字不差）。这类条目如果
         留下来，apply 时会与真节点撞 host/path、按不同 id 生成两条重复线路，
         其中一条名字还叫「剩余流量：63.05 GB」。
    是分享链接但转不了 outbound 的，返回 `usable=False` 的节点 —— 两种「不认识」
    必须区分开，否则订阅里那两行「剩余流量」会被当成解析失败报给用户。
    """
    text = str(link or '').strip()
    if '://' not in text:
        return None
    scheme = text.split('://', 1)[0].strip().lower()
    handler = PARSERS.get(scheme)
    try:
        if handler is None:
            return _parse_other(scheme, text)
        node = handler(text)
    except (ValueError, IndexError, AttributeError):
        # 分享链接是外部输入：解析失败按「这一行认不出」处理，绝不把异常抛给
        # 调用方——一条坏链接不该让整份订阅拉不下来。
        return None
    # 公告型信息行：与 `load_sub` 里丢整行信息用的是**同一个**关键词集合。
    # 放在这里而不是 `load_sub`，是因为这是节点入库的唯一漏斗（db 侧另有
    # `_node_from_profile` 的同款过滤），两处都做反而容易只改一处。
    if _is_info_line(node.get('remark')):
        return None
    return node


# ── 订阅 ─────────────────────────────────────────────────
def _decode_text(raw: bytes | str) -> str:
    """订阅响应 → 「每行一条分享链接」的明文。

    两种形态都要认（实测两条订阅都是 base64，但自建面板常给明文）：
    先看有没有 `://`（有就说明本来就是明文）；否则尝试 base64，解出来还是没有
    `://` 就把原文当明文交给后面的逐行解析——宁可让它逐行丢掉，也不要在这里
    编一个「格式不对」的错误。
    """
    text = raw.decode('utf-8', 'replace') if isinstance(raw, (bytes, bytearray)) \
        else str(raw)
    text = text.strip()
    if '://' in text:
        return text
    decoded = _b64decode(text)
    if decoded and '://' in decoded:
        return decoded
    return text


def _fetch(url: str, timeout: float) -> tuple[bytes, str]:
    """拉订阅正文。返回 (内容, 错误)；错误非空时内容为空。"""
    if not url:
        return b'', '订阅地址为空'
    request = urllib.request.Request(url, headers={'User-Agent': SUB_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.read(), ''
    except Exception as exc:     # noqa: BLE001 —— 拉取失败的成因太多，原样报给界面
        return b'', f'订阅拉取失败：{type(exc).__name__}: {exc}'


def _summarize(nodes: list[dict]) -> str:
    """把「转不成 outbound」的节点汇总成一句人话（按 协议+原因 归并计数）。

    逐条报会刷屏（hysteria2 缺 sni 能一次几十条），归并后界面上一行就能说明
    「哪类、几条、缺什么」。
    """
    groups: dict[tuple[str, str], int] = {}
    for node in nodes:
        if node.get('usable'):
            continue
        key = (str(node.get('protocol') or '未知协议'), str(node.get('reason') or ''))
        groups[key] = groups.get(key, 0) + 1
    return '；'.join(f'{protocol} {count} 条无法转换（{reason}）'
                    for (protocol, reason), count in sorted(groups.items()))


def load_sub(name: str, url: str, timeout: float = 15.0) -> tuple[list[dict], str]:
    """拉一条订阅 → (节点列表, 错误/汇总)。错误串**不带源名前缀**，由调用方加。"""
    raw, error = _fetch(str(url or '').strip(), timeout)
    if error:
        return [], error
    text = _decode_text(raw)
    if not text.strip():
        return [], '订阅内容为空'
    nodes: list[dict] = []
    for line in text.splitlines():
        link = line.strip()
        if not link or link.startswith('#'):
            continue
        if _is_info_line(link):
            # 「剩余流量 / 套餐到期」这几行不是节点，进表就会被当成真节点去探测。
            continue
        node = parse_share_link(link)
        if node is None:
            continue
        secret, path = _identity(node['outbound'])
        node['source'] = 'sub'
        node['source_name'] = name
        node['id'] = _node_id('sub', name, node['server'], node['port'], secret, path)
        nodes.append(node)
    if not nodes:
        return [], '没有可识别的节点（订阅格式不是 base64/明文的分享链接列表？）'
    return nodes, _summarize(nodes)


# ── v2rayN 节点库 ────────────────────────────────────────
def _node_from_profile(row: sqlite3.Row) -> dict | None:
    """一行 `ProfileItem` → 节点 dict；信息行返回 None。

    列名是**按真实库探出来的**（`PRAGMA table_info(ProfileItem)`），不是照文档
    猜的：`Remarks` / `Address` / `Port` / `Id`（uuid 或密码）/ `Network` /
    `StreamSecurity` / `Path` / `RequestHost` / `Sni` / `Flow` / `PublicKey` /
    `ShortId` / `Fingerprint` / `AllowInsecure` / `CertSha` / `Ports` / `ConfigType`。
    有了这些就能拼出完整 outbound（和分享链接里的信息量相同），所以这里
    **不写 usable=False**；只有缺字段（如 reality 没有 PublicKey）才会不可用。
    """
    remark = str(row['Remarks'] or '').strip()
    if _is_info_line(remark):
        return None
    config_type = _to_int(row['ConfigType'], 0)
    protocol = CONFIG_TYPES.get(config_type, '')
    server = str(row['Address'] or '').strip()
    port = _to_int(row['Port'], 0)
    network = str(row['Network'] or '').strip().lower() or 'tcp'
    security = str(row['StreamSecurity'] or '').strip().lower()
    reality = security == 'reality'
    tls_on = security in ('tls', 'reality')
    if not protocol:
        # 未知类型号：不猜协议名（猜错就是拿错的密码去握手），如实标出来。
        return _node(protocol='', remark=remark, server=server, port=port, tls=tls_on,
                     reality=reality, transport=network, outbound=None,
                     reason=f'未知的 configType={config_type}')
    if protocol in ('socks', 'tuic'):
        return _node(protocol=protocol, remark=remark, server=server, port=port,
                     tls=tls_on, reality=reality, transport=network, outbound=None,
                     reason='协议暂不支持')
    outbound, reason = _build_outbound(
        protocol, server, port,
        # `Id` 一列身兼三职：vless/vmess 是 uuid、trojan/hysteria2 是密码。
        secret=str(row['Id'] or '').strip(),
        network=network,
        tls_on=tls_on,
        reality=reality,
        sni=str(row['Sni'] or '').strip(),
        fingerprint=str(row['Fingerprint'] or '').strip() or 'chrome',
        path=str(row['Path'] or '').strip(),
        host=str(row['RequestHost'] or '').strip(),
        flow=str(row['Flow'] or '').strip(),
        public_key=str(row['PublicKey'] or '').strip(),
        short_id=str(row['ShortId'] or '').strip(),
        insecure=_truthy(row['AllowInsecure']),
    )
    return _node(protocol=protocol, remark=remark, server=server, port=port, tls=tls_on,
                 reality=reality, transport=network, outbound=outbound, reason=reason)


def load_db(path: Path) -> tuple[list[dict], str]:
    """读 v2rayN 的节点库（只读）→ (节点列表, 错误/汇总)。错误串不带源名前缀。

    只读打开的原因：v2rayN 可能正在跑并占着这个库；`mode=ro` 既不会拿写锁，也
    不会在库旁边留下 `-wal`/`-shm`（留了反而可能被 v2rayN 当成自己的日志重放）。
    """
    target = _usable_path(path)
    if target is None:
        return [], '节点库路径为空'
    if not target.is_file():
        return [], f'节点库不存在：{target}'
    # Windows 路径要转成 URI 形式（正斜杠），否则 `file:` 前缀会被盘符骗到。
    uri = 'file:' + quote(target.as_posix(), safe='/:') + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return [], f'节点库打不开：{exc}'
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute('SELECT * FROM ProfileItem').fetchall()
    except sqlite3.Error as exc:
        return [], f'节点库读取失败（表 ProfileItem）：{exc}'
    finally:
        conn.close()
    nodes: list[dict] = []
    for row in rows:
        node = _node_from_profile(row)
        if node is None:
            continue
        secret, node_path = _identity(node['outbound'])
        node['source'] = 'db'
        node['source_name'] = 'v2rayN'
        node['id'] = _node_id('db', 'v2rayN', node['server'], node['port'],
                              secret, node_path)
        nodes.append(node)
    if not nodes:
        return [], '节点库里没有可用节点'
    return nodes, _summarize(nodes)


# ── 合并 + 缓存 ──────────────────────────────────────────
def _cache_path() -> Path:
    return Path(config.NODESCAN_DIR) / 'nodes-cache.json'


def _read_cache() -> dict | None:
    """读缓存（内存优先，其次磁盘），过期返回 None。"""
    global _MEM_CACHE
    now = time.time()
    if _MEM_CACHE and now - float(_MEM_CACHE.get('at') or 0) < CACHE_TTL:
        return _MEM_CACHE.get('payload')
    try:
        data = json.loads(_cache_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    at = float(data.get('at') or 0)
    payload = data.get('payload')
    if now - at >= CACHE_TTL:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get('nodes'), list):
        return None
    _MEM_CACHE = {'at': at, 'payload': payload}
    return payload


def _read_cache_stale() -> dict | None:
    """读缓存但**不看 TTL**：只用来在刷新失败时把上一次的节点补齐。"""
    try:
        data = json.loads(_cache_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    payload = data.get('payload') if isinstance(data, dict) else None
    if isinstance(payload, dict) and isinstance(payload.get('nodes'), list):
        return payload
    return None


def _write_cache(payload: dict) -> None:
    """落盘一份缓存。写不进去只是「下次还得重拉」，不影响本次结果。"""
    global _MEM_CACHE
    at = time.time()
    _MEM_CACHE = {'at': at, 'payload': payload}
    try:
        target = _cache_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(target, {'at': at, 'payload': payload})
    except OSError:
        pass


def _public(node: dict) -> dict:
    """只留 4.1 的字段。

    对外结构是跨模块的契约（探测 / 落地 / 前端都按它读），多带的键迟早被当成
    正式字段用上；uuid 只允许待在 `outbound` 里（列表接口不传 outbound 即可）。
    """
    return {field: node.get(field) for field in NODE_FIELDS}


def _filter_enabled(payload: dict) -> dict:
    """按当前「启用」开关把缓存里的节点筛一遍。

    缓存里放着所有源上次拉到的节点，但开关是**随时**可以拨的：关掉一个源之后
    如果还照原样回缓存，用户会看到「开关关着、列表里它那些节点还在」，最长要等
    5 分钟 TTL 到点才消失。这里在出口按 `source_name` 过滤，拨开关立刻生效，
    也不用为此重新拉一遍订阅（一次两条外网请求）。
    """
    current = settings()
    subs = [sub for sub in (current.get('subs') or []) if isinstance(sub, dict)]
    # 只按「明确关掉的源」筛：设置里根本没有的源（订阅被删了）先留着，
    # 等缓存 TTL 到点自然消失 —— 否则一份手工构造/迁移中的缓存会被整份清空。
    disabled = {str(sub.get('name') or '') for sub in subs if not sub.get('enabled')}
    if not current.get('db_enabled'):
        disabled.add('v2rayN')
    if not disabled:
        return payload
    nodes = list(payload.get('nodes') or [])
    kept = [node for node in nodes if str(node.get('source_name') or '') not in disabled]
    # 问题清单同样按源过滤：源都关掉了，它上次的报错还挂在界面上是噪音。
    problems = [str(item) for item in (payload.get('problems') or [])
                if str(item).split('：', 1)[0] not in disabled]
    if len(kept) == len(nodes) and len(problems) == len(payload.get('problems') or []):
        return payload
    return {**payload, 'nodes': kept, 'counts': _counts(kept), 'problems': problems}


# ── 缓存 ───────────────────────────────────────────────────
def _counts(nodes: list[dict]) -> dict:
    """`{total, JP, SG, HK, other}` —— 顺序固定，前端直接按键取。"""
    counts = {'total': len(nodes)}
    for region in REGION_ORDER:
        counts[region] = 0
    other = 0
    for node in nodes:
        region = str(node.get('region') or '')
        if region in REGION_ORDER:
            counts[region] += 1
        else:
            other += 1
    counts['other'] = other
    return counts


def load_nodes(refresh: bool = False) -> dict:
    """合并启用的订阅 + 启用的 db → `{'nodes', 'counts', 'problems'}`。

    `refresh=False` 走缓存（内存 → 磁盘，TTL 5 分钟）：面板打开、切换区域勾选
    都会调它，每次都重拉两条订阅（126 条）会明显拖慢界面。`refresh=True` 强制重拉。

    去重按 `id`：同一条节点既在订阅里、又在 v2rayN 库里是常态（库本来就是订阅
    的缓存），不去重会在探测列表里出现两份一样的备注。
    """
    if not refresh:
        cached = _read_cache()
        if cached is not None:
            return _filter_enabled(cached)

    current = settings()
    nodes: list[dict] = []
    problems: list[str] = []
    failed_sources: set[str] = set()
    # 源名 → 本次拉取时间 / 失败原因：面板源卡片上的「上次拉取」「错误」就是这两张表
    fetched: dict[str, int] = {}
    errors: dict[str, str] = {}

    for sub in current['subs']:
        if not sub.get('enabled'):
            continue
        # 上一次刚失败过就先别再打：机场给我们的是 Cloudflare 1015（Retry-After: 5），
        # 连着点「刷新列表」只会把限流窗口越拖越长，源上一条都拿不到。
        last_at = int(_clean_int_map(current.get('fetched_at')).get(sub['name']) or 0)
        last_err = str(_clean_str_map(current.get('errors')).get(sub['name']) or '')
        left = int(RETRY_COOLDOWN - (time.time() - last_at)) if last_at else 0
        if last_err and 0 < left:
            errors[sub['name']] = last_err
            problems.append(f'{sub["name"]}：{last_err}（{left} 秒内不重试）')
            failed_sources.add(sub['name'])
            continue
        items, error = load_sub(sub['name'], sub['url'])
        fetched[sub['name']] = int(time.time())
        errors[sub['name']] = error or ''
        nodes.extend(items)
        if error:
            problems.append(f'{sub["name"]}：{error}')
            failed_sources.add(sub['name'])

    if current['db_enabled']:
        target = _usable_path(current['db_path']) or find_v2rayn_db()
        fetched['v2rayN'] = int(time.time())
        if target is None:
            errors['v2rayN'] = '没有找到节点库（guiNDB.db）'
            problems.append('v2rayN：没有找到节点库（guiNDB.db），请在设置里指定路径')
            failed_sources.add('v2rayN')
        else:
            items, error = load_db(target)
            errors['v2rayN'] = error or ''
            nodes.extend(items)
            if error:
                problems.append(f'v2rayN：{error}')
                failed_sources.add('v2rayN')
    _record_fetch(fetched, errors)

    unique: dict[str, dict] = {}
    for node in nodes:
        unique.setdefault(str(node.get('id') or ''), node)
    merged = [_public(node) for node in unique.values()]

    # 刷新时某个源失败（典型是机场对连续拉取返回 429）不该把它的节点从列表里
    # 抹掉：用上一次缓存的同源节点补回来 —— 节点没变，只是这次没拉到。problem
    # 照旧挂着，并注明这些是缓存，避免把旧列表当成刚拉到的。
    if failed_sources:
        stale = _read_cache_stale() or {}
        seen = {str(node.get('id') or '') for node in merged}
        backfilled: dict[str, int] = {}
        for node in stale.get('nodes') or []:
            name = str(node.get('source_name') or '')
            if name not in failed_sources:
                continue
            node_id = str(node.get('id') or '')
            if not node_id or node_id in seen:
                continue
            merged.append(node)
            seen.add(node_id)
            backfilled[name] = backfilled.get(name, 0) + 1
        if backfilled:
            problems = [
                f'{item}（已用上次缓存的 {backfilled[item.split("：")[0]]} 条）'
                if item.split('：')[0] in backfilled else item
                for item in problems
            ]

    payload = {'nodes': merged, 'counts': _counts(merged), 'problems': problems}
    # 每个源这次到底拿到几条：卡片上的「N 条」用它，而不是去数节点缓存
    # （缓存可能根本没写：有源失败时我们故意不写，见下）。
    per_source: dict[str, int] = {}
    for node in merged:
        name = str(node.get('source_name') or '')
        per_source[name] = per_source.get(name, 0) + 1
    _record_fetch(fetched, errors, per_source)
    # 有源失败时**不写缓存**，理由有两层：
    # ① 一条都没拿到（429/断网）时若写进去，面板会在接下来 5 分钟里显示「0 个节点」，
    #    而 `problems` 里明明写着原因，用户点刷新也没用（命中缓存）；
    # ② 部分源失败时写进去的是「半份」清单：失败的那家用 stale 缓存补齐，但补齐的
    #    只是当时缓存里有的源 —— 一旦 db 源也开着，写进去的就可能只剩 db 的 107 条
    #    过时 trojan，而订阅那两家的条数在卡片上变成 0，看着像「节点全没了」。
    if not failed_sources:
        _write_cache(payload)
    else:
        # 有源失败时也有条件写：只要失败的那家在 merged 里仍有货（fresh 或补回的
        # 缓存都算），这份清单就是完整的，可以落盘。真正要防的是两种坏缓存：
        # ① 一条都没有（全是 429 / 全被关掉）—— 写进去会让面板在 5 分钟里持续
        #    显示「共 0 条」，而 problems 里明明写着原因；
        # ② 失败的那家在 merged 里彻底缺席 —— 写进去就等于把它的节点永久删掉。
        present = {str(node.get('source_name') or '') for node in merged}
        if merged and not (failed_sources - present):
            _write_cache(payload)
    return payload


def _record_fetch(fetched: dict[str, int], errors: dict[str, str],
                  counts: dict[str, int] | None = None) -> None:
    """把「上次拉取时间 / 上次失败原因 / 上次条数」写回设置（别的一律不碰）。

    旁路信息：写不进去不影响拉节点本身，所以吞掉异常 —— 但**必须**在成功路径上
    真的写一次，否则界面那行「上次拉取」永远是「从未拉取」。
    """
    if not fetched and not errors and not counts:
        return
    try:
        from .. import db
        stored = _stored()
        table_at = _clean_int_map(stored.get('fetched_at'))
        table_err = _clean_str_map(stored.get('errors'))
        table_cnt = _clean_int_map(stored.get('counts'))
        table_at.update({str(k): int(v) for k, v in fetched.items()})
        table_err.update({str(k): str(v) for k, v in errors.items()})
        table_cnt.update({str(k): int(v) for k, v in (counts or {}).items()})
        stored['fetched_at'] = table_at
        stored['errors'] = table_err
        stored['counts'] = table_cnt
        db.set_setting(SETTINGS_KEY, stored)
    except Exception:            # noqa: BLE001 —— 旁路信息，写不进去不影响拉节点
        pass


# ── 可执行文件 / 节点库探测 ──────────────────────────────
def _v2rayn_roots() -> list[Path]:
    """可能装 v2rayN 的目录（去重、按可信度排序）。

    `guiNDB.db` 固定在 `<v2rayN>/guiConfigs/` 下，所以从配置的库路径往上退两级
    就是 v2rayN 目录；推不出（没配 / 路径形状不对）再退到文档里记的实测位置。
    """
    roots: list[Path] = []
    for candidate in (settings().get('db_path'), config.V2RAYN_DB):
        path = _usable_path(candidate)
        if path is not None and path.parent.name.lower() == 'guiconfigs':
            roots.append(path.parent.parent)
    roots.extend(V2RAYN_DEFAULT_ROOTS)
    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(root)
    return out


def find_v2rayn_db() -> Path | None:
    """节点库位置：设置里的 → 环境变量指定的 → 实测位置。

    设置里的路径**不校验形状**（用户可能把它放在任何地方），只要文件在就用；
    自动探测才按 `<v2rayN>/guiConfigs/guiNDB.db` 的约定去找。
    """
    for candidate in (settings().get('db_path'), config.V2RAYN_DB):
        path = _usable_path(candidate)
        if path is not None and path.is_file():
            return path
    for root in _v2rayn_roots():
        path = root / 'guiConfigs' / 'guiNDB.db'
        if path.is_file():
            return path
    return None


def find_singbox() -> Path | None:
    """sing-box 可执行文件：设置里的 → v2rayN 目录下的 → PATH 里的。

    顺序不能反：v2rayN 目录里那份是**实测可用**的 1.12.19，而 PATH 里可能是
    另一个版本（配置语法在 1.11 前后有破坏性变更，拿错版本会报一堆认不出的字段）。
    """
    candidates: list[Path] = []
    for value in (settings().get('singbox_exe'), config.SINGBOX_EXE):
        path = _usable_path(value)
        if path is not None:
            candidates.append(path)
    for root in _v2rayn_roots():
        candidates.append(root / 'bin' / 'sing_box' / 'sing-box.exe')
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which('sing-box')
    return Path(found) if found else None


def singbox_version(exe: Path) -> str:
    """取 `sing-box version` 的**首行**（如 `sing-box version 1.12.19`）；失败返回 ''。

    返回空串而不是抛异常：界面上「版本未知」是可以接受的降级，而它不该让
    整个 `/api/nodes/sources` 500 —— 探测功能自己会在启动实例时报真错。
    """
    path = _usable_path(exe)
    if path is None or not path.is_file():
        return ''
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        done = subprocess.run(          # noqa: S603 —— 路径来自设置/探测，非用户输入的 shell 串
            [str(path), 'version'], capture_output=True, timeout=8,
            creationflags=flags, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    text = (done.stdout or b'').decode('utf-8', 'replace')
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ''
