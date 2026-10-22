r"""常驻线路落地：把探测通过的节点写成固定 socks 端口的常驻线路。

落地 = 三处同时对齐，缺一处就表现为「面板上有线路、但连不上」：

  1. `data/proxy-routes/singbox-routes.json`：多 socks inbound（`in-<name>`）+ 多
     outbound（`tag=<name>`，`detour: front`）+ `route.rules` 逐条 inbound→outbound；
  2. 常驻 sing-box 进程：改完配置必须重启才生效（`restart_tunnel`）；
  3. 上游 `config.json` 的 `proxies` 段：`"jp1": "socks5://127.0.0.1:21001"`，
     面板与上游都从这里取线路（`write_upstream_proxies`）。

**路径以实际部署为准**：常驻实例的命令行是
`…\workbuddy-manager\data\proxy-routes\singbox-routes.json`，也就是仓库根下的
`data/proxy-routes/`，**不是** `UPSTREAM_DIR` 下（`UPSTREAM_DIR` 指向 workbuddy2api）。

两条铁律：

  · **只动涉及条目**：写这份文件时不许碰别的线路、`front` 出站与 `final`；
  · **进程只按 PID 杀**：命令行含 `singbox-routes.json` 的那个才是常驻实例，
    v2rayN 自己还有两个 sing-box，按进程名批量杀就是断网。
"""
from __future__ import annotations

import json
import socket
import subprocess
import time
from pathlib import Path

from .. import config
from . import proxyroutes
from .tencent import _atomic_write_json

# 常驻线路实例的真实位置（与既有实例的命令行一致，见模块头注释）
ROUTES_DIR = config.ROOT / 'data' / 'proxy-routes'
ROUTES_CONFIG = ROUTES_DIR / 'singbox-routes.json'
# 节点 id → 线路名 的映射：幂等靠它（重复 apply 同一批节点不产生新条目）
NODE_ROUTES = ROUTES_DIR / 'node-routes.json'
# 线路名 → {port, remark, ip}：落地时的长期证据（节点 id 会随订阅刷新而变，备注与出口 IP 不会）
VERIFY = ROUTES_DIR / 'verify.json'
TUNNEL_LOG = ROUTES_DIR / 'tunnel.log'

# 区域 → 端口段（21001~21059，探测段从 21060 起，两者不重叠）
PORT_RANGES = {'JP': (21001, 21019), 'SG': (21021, 21039), 'HK': (21041, 21059)}
NAME_PREFIX = {'JP': 'jp', 'SG': 'sg', 'HK': 'hk'}
FRONT_TAG = 'front'
DIRECT_TAG = 'direct'

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


# ── 配置读写 ──────────────────────────────────────────────────
def _skeleton() -> dict:
    """文件还不存在时的空骨架（front 出站与 final 必须齐，否则 sing-box 起不来）。"""
    return {
        'log': {'level': 'warn'},
        'inbounds': [],
        'outbounds': [
            {'type': 'socks', 'tag': FRONT_TAG, 'server': '127.0.0.1',
             'server_port': _front_port()},
            {'type': 'direct', 'tag': DIRECT_TAG},
        ],
        'route': {'rules': [], 'final': FRONT_TAG},
    }


def _front_port() -> int:
    return int(config.NODESCAN_FRONT_PORT)


def load_config() -> dict:
    """读常驻线路配置（文件缺失时给空骨架，让首次落地能写出一份合法的）。"""
    try:
        raw = json.loads(ROUTES_CONFIG.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _skeleton()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'常驻线路配置无法读取：{exc}') from exc
    if not isinstance(raw, dict):
        raise RuntimeError('常驻线路配置格式异常（顶层不是对象）')
    if not isinstance(raw.get('inbounds'), list):
        raw['inbounds'] = []
    if not isinstance(raw.get('outbounds'), list):
        raw['outbounds'] = []
    route = raw.get('route')
    if not isinstance(route, dict):
        route = raw['route'] = {}
    if not isinstance(route.get('rules'), list):
        route['rules'] = []
    route.setdefault('final', FRONT_TAG)
    return raw


def save_config(cfg: dict) -> None:
    ROUTES_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(ROUTES_CONFIG, cfg)


def load_node_routes() -> dict[str, str]:
    """节点 id → 线路名（幂等映射）。"""
    try:
        raw = json.loads(NODE_ROUTES.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k) and str(v)}


def save_node_routes(mapping: dict[str, str]) -> None:
    NODE_ROUTES.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(NODE_ROUTES, mapping)


def tunnel_ports() -> list[int]:
    """常驻实例当前应该监听的端口（重启后按这份清单等 listen）。"""
    cfg = load_config()
    ports: list[int] = []
    for item in cfg.get('inbounds') or []:
        try:
            ports.append(int(item.get('listen_port')))
        except (TypeError, ValueError):
            continue
    return ports


# ── 名字与端口分配 ────────────────────────────────────────────
def _taken_names(cfg: dict) -> set[str]:
    """已被占用的线路名：inbound 的 `in-<name>` 与 outbound 的 tag 都算。"""
    used: set[str] = set()
    for item in cfg.get('inbounds') or []:
        tag = str(item.get('tag') or '')
        if tag.startswith('in-'):
            used.add(tag[3:])
        elif tag:
            used.add(tag)
    for item in cfg.get('outbounds') or []:
        tag = str(item.get('tag') or '')
        if tag:
            used.add(tag)
    return used


def _taken_ports(cfg: dict) -> set[int]:
    used: set[int] = set()
    for item in cfg.get('inbounds') or []:
        try:
            used.add(int(item.get('listen_port')))
        except (TypeError, ValueError):
            continue
    return used


def _route_port(cfg: dict, name: str) -> int | None:
    """这个线路名当前占的端口（不存在返回 None）。"""
    if not name:
        return None
    for item in cfg.get('inbounds') or []:
        if str(item.get('tag') or '') == f'in-{name}':
            try:
                return int(item.get('listen_port'))
            except (TypeError, ValueError):
                return None
    return None


def pick_name(region: str, cfg: dict, taken: set[str]) -> str:
    """`jp1`…`jp19` 里第一个未占用的（配置里已有的、以及本批已分配的都算占用）。"""
    prefix = NAME_PREFIX.get(str(region or '').upper())
    if not prefix:
        raise ValueError(f'未知区域 {region!r}（只支持 JP / SG / HK）')
    used = _taken_names(cfg) | {str(name) for name in (taken or ())}
    for index in range(1, 20):
        name = f'{prefix}{index}'
        if name not in used:
            return name
    raise RuntimeError(f'{region} 线路名已用完（{prefix}1~{prefix}19 全部被占用）')


def pick_port(region: str, cfg: dict, taken: set[int]) -> int:
    """该区域端口段里第一个未被任何 inbound 占用的端口。"""
    key = str(region or '').upper()
    if key not in PORT_RANGES:
        raise ValueError(f'未知区域 {region!r}（只支持 JP / SG / HK）')
    start, end = PORT_RANGES[key]
    used = _taken_ports(cfg) | {int(port) for port in (taken or ())}
    for port in range(start, end + 1):
        if port not in used:
            return port
    raise RuntimeError(f'{region} 端口段 {start}~{end} 已全部占用')


# ── 合并写入 ──────────────────────────────────────────────────
def _drop_route(cfg: dict, name: str) -> None:
    """摘掉这个名字对应的三条记录（幂等重写的前提：先摘干净再按当前节点写回）。"""
    in_tag = f'in-{name}'
    cfg['inbounds'] = [item for item in cfg.get('inbounds') or []
                       if str(item.get('tag') or '') != in_tag]
    cfg['outbounds'] = [item for item in cfg.get('outbounds') or []
                        if str(item.get('tag') or '') != name]
    rules = cfg.get('route', {}).get('rules')
    if isinstance(rules, list):
        cfg['route']['rules'] = [
            rule for rule in rules
            if not (str(rule.get('outbound') or '') == name
                    and in_tag in [str(x) for x in (rule.get('inbound') or [])])
        ]


def _add_route(cfg: dict, name: str, port: int, outbound: dict) -> None:
    cfg.setdefault('inbounds', []).append({
        'type': 'socks', 'tag': f'in-{name}', 'listen': '127.0.0.1',
        'listen_port': int(port),
    })
    node = {k: v for k, v in outbound.items() if k not in ('tag', 'detour')}
    node['tag'] = name
    node['detour'] = FRONT_TAG
    outbounds = cfg.setdefault('outbounds', [])
    # 插在 front / direct 之前：与既有文件的排布一致（front 与 direct 永远在最后），
    # 也让「谁在前面谁先被匹配」这类疑虑无从产生。
    index = next((i for i, item in enumerate(outbounds)
                  if str(item.get('tag') or '') in (FRONT_TAG, DIRECT_TAG)), len(outbounds))
    outbounds.insert(index, node)
    cfg.setdefault('route', {}).setdefault('rules', []).append(
        {'inbound': [f'in-{name}'], 'outbound': name})


def upsert_routes(items: list[dict]) -> list[dict]:
    """把一批节点合并进常驻配置，返回 `[{id, name, port}]`。

    items 每条是 `{id, region, outbound, remark}`，另可带 `name` 指定**落进哪条线路**
    （「绑定已有线路」走这条：名字与端口沿用槽位现有的，账号绑定关系不受影响）。

    **幂等**：同 id 再来一次复用已有的名字与端口（映射存在 `node-routes.json`），
    条目数不变。只动涉及条目，其它线路、`front` 出站与 `final` 原样保留。
    """
    cfg = load_config()
    mapping = load_node_routes()
    taken_names: set[str] = set()
    taken_ports: set[int] = set()
    result: list[dict] = []

    for item in items or []:
        node_id = str(item.get('id') or '')
        region = str(item.get('region') or '').upper()
        outbound = item.get('outbound')
        if not node_id or not isinstance(outbound, dict) or region not in PORT_RANGES:
            # 认不出的条目直接跳过：没有端口段就不猜，宁可不落地也不写半条线路
            continue
        forced = str(item.get('name') or '')
        if forced and not proxyroutes.NAME_RE.match(forced):
            raise ValueError(f'线路名不合法：{forced}')
        if forced and forced in taken_names:
            continue                 # 同一批里把两个节点绑到同一条线路：只认第一个
        if forced:
            # 绑定模式：名字照抄槽位，端口沿用它的；槽位不在配置里就按区域补一个
            name = forced
            port = _route_port(cfg, name)
            if port is None:
                port = pick_port(region, cfg, taken_ports)
        else:
            name = mapping.get(node_id) or ''
            port = _route_port(cfg, name) if name else None
            if not name or port is None or name in taken_names:
                # 新节点（或映射里的名字已经不在配置里）：按区域重新分配
                name = pick_name(region, cfg, taken_names)
                port = pick_port(region, cfg, taken_ports)
        _drop_route(cfg, name)
        _add_route(cfg, name, port, outbound)
        taken_names.add(name)
        taken_ports.add(port)
        mapping[node_id] = name
        if forced:
            # 这条槽位换了节点：把旧节点留下的映射清掉，否则对账表里会同时指向两条
            for old_id in [k for k, v in mapping.items() if v == name and k != node_id]:
                mapping.pop(old_id, None)
        result.append({'id': node_id, 'name': name, 'port': int(port)})

    if result:
        save_config(cfg)
        save_node_routes(mapping)
    return result


# ── 常驻进程 ──────────────────────────────────────────────────
def _tunnel_pids() -> list[int]:
    """命令行含 `singbox-routes.json` 的 sing-box 进程 PID。

    优先 psutil；没装时退回 PowerShell 的 `Get-CimInstance Win32_Process` ——
    原生 Windows 部署上没有 psutil 也能工作，这是本机唯一不引新依赖的取命令行手段
    （`tasklist` 不给命令行，`wmic` 在新版 Windows 上已移除）。
    """
    try:
        import psutil
    except ImportError:
        psutil = None  # type: ignore[assignment]

    pids: list[int] = []
    if psutil is not None:
        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                info = proc.info or {}
                cmdline = ' '.join(info.get('cmdline') or [])
                name = str(info.get('name') or '')
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if 'singbox-routes.json' in cmdline and 'sing-box' in name.lower():
                pids.append(int(info.get('pid') or 0))
        return [pid for pid in pids if pid]

    script = ("Get-CimInstance Win32_Process -Filter \"Name='sing-box.exe'\" | "
              "Where-Object { $_.CommandLine -like '*singbox-routes.json*' } | "
              "ForEach-Object { $_.ProcessId }")
    try:
        done = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    for token in (done.stdout or '').split():
        if token.strip().isdigit():
            pids.append(int(token))
    return pids


def _kill_pid(pid: int) -> bool:
    """按 PID 终止（先 terminate，1s 不退再 kill）。"""
    try:
        import psutil
    except ImportError:
        psutil = None  # type: ignore[assignment]
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except psutil.TimeoutExpired:
                proc.kill()
            return True
        except Exception:  # noqa: BLE001 —— 进程已退出 / 无权限都算「不在跑了」
            return False
    try:
        subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'],
                       capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def restart_tunnel(exe) -> dict:  # noqa: ANN001 —— Path | str | None
    """重启常驻实例：**只杀命令行含 `singbox-routes.json` 的那个**，再起一个。

    返回 `{restarted, pid, error}`。进程起来后 0.6s 仍存活才算成功 —— sing-box
    配置写坏时是「启动即退出」，只看 Popen 成功会误报。
    """
    result = {'restarted': False, 'pid': 0, 'error': ''}
    exe_path = Path(str(exe)) if str(exe or '').strip() else None
    if exe_path is None or not exe_path.exists():
        result['error'] = f'找不到 sing-box 可执行文件：{exe_path or "(未配置)"}'
        return result

    killed = [pid for pid in _tunnel_pids() if _kill_pid(pid)]
    if killed:
        # 端口释放要一点时间：立刻启动会 bind 失败（报 address in use）
        time.sleep(0.5)

    try:
        TUNNEL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(TUNNEL_LOG, 'ab') as handle:
            proc = subprocess.Popen(
                [str(exe_path), 'run', '-c', str(ROUTES_CONFIG)],
                stdout=handle, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
    except OSError as exc:
        result['error'] = f'启动常驻实例失败：{exc}'
        return result

    time.sleep(0.6)
    code = proc.poll()
    result['pid'] = int(proc.pid or 0)
    if code is not None:
        result['error'] = f'常驻实例启动后立即退出（退出码 {code}），详见 {TUNNEL_LOG}'
        return result
    result['restarted'] = True
    return result


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(('127.0.0.1', int(port)), 0.3):
            return True
    except OSError:
        return False


def wait_listen(ports: list[int], timeout: float = 10.0) -> dict:
    """等这批端口 listen（最多 timeout 秒），返回 `{listening, missing}`。"""
    wanted = [int(port) for port in (ports or [])]
    missing = list(wanted)
    listening: list[int] = []
    deadline = time.monotonic() + max(0.0, float(timeout or 0))
    while True:
        for port in list(missing):
            if _port_open(port):
                missing.remove(port)
                listening.append(port)
        if not missing or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    return {'listening': listening, 'missing': missing}


# ── 上游 config.json ─────────────────────────────────────────
def write_upstream_proxies(routes: list[dict]) -> str:
    """把新线路登记进上游 `config.json` 的 `proxies` 段，返回配置路径。

    **只动 `proxies` 段**：`api_key` / `schedule` / 账号相关等键一个都不能碰
    （复用 `proxyroutes._load/_save` 就是复用那条铁律的同一份实现与原子落盘）。
    """
    table = {str(route.get('name')): f'socks5://127.0.0.1:{int(route.get("port") or 0)}'
             for route in (routes or []) if route.get('name') and route.get('port')}
    if not table:
        return str(config.UPSTREAM_CONFIG)
    cfg = proxyroutes._load()        # noqa: SLF001 —— 同仓库复用，别造第二份读改写
    proxies = cfg.get('proxies')
    if not isinstance(proxies, dict):
        proxies = {}
    proxies.update(table)
    cfg['proxies'] = proxies
    proxyroutes._save(cfg)           # noqa: SLF001
    return str(config.UPSTREAM_CONFIG)


async def verify_routes(routes: list[dict], timeout: float = 8.0) -> list[dict]:
    """经每条新线路各探一次出口 IP（复用 `proxyroutes.probe_url`）。

    落地之后最该确认的是「这条线路的出口到底落在哪」——名字对了但出口没通，
    面板上看着是好的，实际每个请求都在失败。
    """
    out: list[dict] = []
    for route in routes or []:
        item = dict(route)
        proxy = f'socks5://127.0.0.1:{int(route.get("port") or 0)}'
        probe = await proxyroutes.probe_url(proxy, timeout=timeout)
        item['ok'] = bool(probe.get('ok'))
        item['exit_ip'] = str(probe.get('exit_ip') or '')
        item['exit_info'] = str(probe.get('exit_info') or '')
        item['error'] = str(probe.get('error') or '')
        item['ms'] = int(probe.get('ms') or 0)
        out.append(item)
    return out


def record_verify(routes: list[dict]) -> None:
    """把落地结果记进 `verify.json`：线路名 → 端口 / 节点备注 / 出口 IP。

    这份文件是「这条线路当初是按哪个节点建的」的长期证据 —— 节点源下次刷新后 id 会变
    （备注或 path 改了就算新节点），但备注和出口 IP 还在，面板据此仍能把线路和节点对上。
    只覆盖传进来的这几条，其它线路原样保留。
    """
    verify: dict = {}
    try:
        raw = json.loads(VERIFY.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            verify = raw
    except (OSError, ValueError):       # 首次落地或手改坏了：从空表开始，别把整批卡住
        verify = {}
    now = int(time.time())
    for route in routes or []:
        name = str(route.get('name') or '')
        if not name:
            continue
        verify[name] = {
            'port': int(route.get('port') or 0),
            'remark': str(route.get('remark') or ''),
            'ip': str(route.get('exit_ip') or ''),
            'ok': bool(route.get('ok')),
            'ms': int(route.get('ms') or 0),
            'at': now,
        }
    VERIFY.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(VERIFY, verify)
