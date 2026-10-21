"""临时隧道探测：一个节点起一个**临时** sing-box 实例，测出口 IP，测完立即销毁。

为什么不能复用常驻实例：常驻的 `singbox-routes.json` 里每条线路是固定名字 + 固定
端口，而这里要试的是「订阅里那几十条候选节点」，试完不留痕迹才谈得上「挑几条落地」。

链路与常驻实例同构（文档 5.1）：

    socks(in:2106x) → outbound node（detour: front） → outbound front（socks 10808）

`front` 是 v2rayN 自己的 xray socks 端口（默认 10808）：订阅节点大多只能在它后面
才连得上。所以 v2rayN 没开时**全部节点都会失败**，失败原因如实进结果，不静默跳过。

三条硬约束（都是踩过坑的）：

1. **端口只从 21060~21199 里挑**：21001~21059 是常驻线路段，占了它就把正在用的
   线路顶掉（表现为「设置 → 代理」里几条线路突然全红）。
2. **进程只按自己的 Popen 对象杀**（terminate → kill），绝不按进程名批量杀：
   v2rayN 自己还挂着两个 sing-box 实例，误杀就是断网。
3. **默认并发 1**：所有节点共用同一个 front，并发高了会把本来可用的挤成超时
   （`routers/proxies.py` 的 `probe-all` 注释里记过这条教训）。
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

from .. import config
from .tencent import _atomic_write_json

# 探测专用端口段：常驻线路用 21001~21059，这里从 21060 起，两者绝不重叠。
PORT_START = 21060
PORT_END = 21199
# 单节点里 sing-box 的启动等待上限（含每次 100ms 重试）
LISTEN_TIMEOUT = 3.0
LISTEN_STEP = 0.1
# 并发上限：见模块头注释第 3 条
MAX_CONCURRENCY = 4
# reality / hysteria2 经 socks 前置时几乎必失败（实测记录见文档第 2 节）：
# 结果里要写明原因，界面据此解释，而不是让人以为节点本身坏了。
NOTE_TUNNEL = '该协议经前置隧道不可用'
# 探测站限流时退回到「出口可达但拿不到 IP」，结果里要说明，否则会被误读成节点坏了。
NOTE_RATE_LIMIT = '出口可达，探测站限流'

# 探测站按出口 IP 限流：同一条出口 IP 连续打十来次就 429（实测 ifconfig.co 与
# ipinfo.io 都是，而订阅里几十条节点常常共用同一个出入口）。所以按序回退。
# 顺序有讲究：ifconfig.co 的 JSON 字段最全，ip.sb 用来兜字段，cloudflare trace
# 是纯文本但最抗限流（CDN 边缘节点，不会针对单个 IP 掐）。
PROBE_URLS = (
    'https://ifconfig.co/json',
    'https://api.ip.sb/geoip',
    'https://www.cloudflare.com/cdn-cgi/trace',
)

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# 模块级单例：同一时刻只允许一个扫描任务（`routers/nodes.py` 靠它判 409）。
_job: dict = {}
_lock = threading.Lock()
_cancel = threading.Event()
_thread: threading.Thread | None = None


# ── 路径与端口 ────────────────────────────────────────────────
def root_dir() -> Path:
    """`data/nodescan`（`config.NODESCAN_DIR`，可用 WB_NODESCAN_DIR 覆盖）。"""
    return Path(config.NODESCAN_DIR)


def tmp_dir() -> Path:
    path = root_dir() / 'tmp'
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_dir() -> Path:
    path = root_dir() / 'logs'
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_path() -> Path:
    return root_dir() / 'scan-state.json'


def front_port() -> int:
    """前置 socks 端口（v2rayN 的 xray，`config.NODESCAN_FRONT_PORT`，默认 10808）。"""
    return int(config.NODESCAN_FRONT_PORT)


def safe_id(node_id: object) -> str:
    """节点 id → 文件名安全片段（id 里有 `:` 与中文，直接当文件名会出错）。"""
    text = re.sub(r'[^A-Za-z0-9._-]', '_', str(node_id or ''))
    return (text or 'node')[:80]


def _port_free(port: int) -> bool:
    """这个端口现在能不能 bind（能 = 空闲）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(('127.0.0.1', int(port)))
        except OSError:
            return False
    return True


def free_port(start: int = PORT_START, end: int = PORT_END) -> int:
    """挑第一个空闲的探测端口（**不碰** 21001~21059 的常驻段）。"""
    for port in range(int(start), int(end) + 1):
        if _port_free(port):
            return port
    raise RuntimeError(f'{start}~{end} 没有空闲端口（探测段已占满，先确认没有残留的 sing-box）')


# ── 配置生成 ──────────────────────────────────────────────────
def build_config(node: dict, listen_port: int, front_port: int) -> dict:
    """生成一次性的 sing-box 配置（形状见文档 5.1）。

    `node['outbound']` 是 `nodesource` 转好的 sing-box 出站（不含 tag / detour），
    这里只补 `tag=node` 与 `detour=front`，别的一律不改 —— 出站的字段名就是
    sing-box 的字段名，中间多一层映射只会多一处漂移。
    """
    outbound = dict(node.get('outbound') or {})
    outbound['tag'] = 'node'
    outbound['detour'] = 'front'
    return {
        'log': {'level': 'error'},
        'inbounds': [{
            'type': 'socks',
            'tag': 'in',
            'listen': '127.0.0.1',
            'listen_port': int(listen_port),
        }],
        'outbounds': [
            outbound,
            {'type': 'socks', 'tag': 'front', 'server': '127.0.0.1',
             'server_port': int(front_port)},
        ],
        # 只给探测 inbound 配规则，其它一律走 front：临时实例不承担分流职责。
        'route': {'rules': [{'inbound': ['in'], 'outbound': 'node'}], 'final': 'front'},
    }


# ── 单节点探测 ────────────────────────────────────────────────
def _wait_listen(port: int, timeout: float = LISTEN_TIMEOUT) -> bool:
    """等临时实例把 socks 端口听上（每 100ms 重试，最多 3s）。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            with socket.create_connection(('127.0.0.1', int(port)), 0.3):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LISTEN_STEP)


def _exit_fields(data: object) -> tuple[str, str]:
    """从探测 URL 的 JSON 里取出口 IP 与归属地（容错多种形状）。

    主流探测站字段并不统一：ifconfig.co 用 `ip/country/city`，ipinfo.io 用
    `ip/country/city/org`，ip-api 用 `query/country/city/isp`。这里按「先常见、
    后兼容」的顺序取，取不到就留空 —— 出口 IP 拿不到时归属地也没有意义，但
    探测本身成功与否不该被解析细节决定。
    """
    if not isinstance(data, dict):
        return '', ''
    ip = str(data.get('ip') or data.get('query') or data.get('origin') or '')
    parts = [data.get('country'), data.get('city'), data.get('org')]
    if not any(parts):
        parts = [data.get('country_name'), data.get('region'), data.get('isp')]
    info = ' · '.join(str(x) for x in parts if x)
    return ip, info


def _parse_trace(text: str) -> tuple[str, str]:
    """解析 cloudflare `cdn-cgi/trace` 那种 `key=value` 纯文本。

    它是探测链里最抗限流的一环，但返回的是文本不是 JSON：
    `ip=203.10.99.34` / `loc=JP`。拿不到 ip 时返回空，交给回退循环处理。
    """
    fields: dict[str, str] = {}
    for line in str(text or '').splitlines():
        key, sep, value = line.partition('=')
        if sep:
            fields[key.strip()] = value.strip()
    info = ' · '.join(x for x in (fields.get('loc'),) if x)
    return fields.get('ip', ''), info


def _probe_urls() -> list[str]:
    """探测 URL 顺序：`WB_PROXY_PROBE_URL` 优先，其后是内置回退，去重保序。"""
    urls = [str(config.PROXY_PROBE_URL or '').strip()]
    urls.extend(PROBE_URLS)
    ordered: list[str] = []
    for url in urls:
        if url and url not in ordered:
            ordered.append(url)
    return ordered


def _probe_exit(port: int, timeout: float) -> tuple[bool, str, str, str, str]:
    """经临时 socks 端口拿出口信息，返回 (是否可用, IP, 归属地, 错误, 备注)。

    两条判定，分得很清楚：

    - **拿到 HTTP 响应就算隧道通**：请求被节点送到公网并带回响应，说明「本机 →
      临时实例 → 节点 → front」这条链是好的；4xx/429 是探测站对出口 IP 的限流，
      与被测节点无关。把它记成失败会让一批可用节点在限流窗口里集体变红。
    - **传输层报错就直接失败，不换 URL**：socks 连不上/超时说明链路本身断了，
      换一个探测站问同样的问题也问不出来 —— 只会让每个坏节点多耗两倍时间
      （实测 hysteria2 经前置全失败，逐个换 URL 时单节点从 4s 涨到 22s）。
      限流才换下一条，因为不同的探测站限流窗口并不一致。
    """
    import httpx

    proxy = f'socks5://127.0.0.1:{int(port)}'
    seen_http = ''
    for url in _probe_urls():
        try:
            with httpx.Client(proxy=proxy, timeout=timeout, trust_env=False) as client:
                resp = client.get(url)
        except Exception as exc:  # noqa: BLE001 —— 链路断了，换 URL 无意义
            return False, '', '', f'{type(exc).__name__}: {exc}', ''
        seen_http = f'HTTP {resp.status_code}'
        if resp.status_code != 200:
            continue
        ip, info = '', ''
        try:
            ip, info = _exit_fields(resp.json())
        except ValueError:
            ip, info = _parse_trace(getattr(resp, 'text', ''))
        if ip:
            return True, ip, info, '', ''
    if seen_http:
        return True, '', '', '', f'{NOTE_RATE_LIMIT}（{seen_http}）'
    return False, '', '', '探测失败', ''


def _kill(proc) -> None:  # noqa: ANN001 —— subprocess.Popen
    """按 PID 收掉自己起的那个进程（terminate → kill），不碰别人的 sing-box。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:  # noqa: BLE001 —— 清理路径上的失败不该再抛
        pass


def probe_node(node: dict, *, front_port: int, timeout: float, exe) -> dict:
    """测一个节点：起临时实例 → 等端口 → 请求出口 IP → 无论成败都收进程删文件。

    返回文档 4.2 的结果 dict。**任何异常都转成 `ok=False` + `error`**：批处理里
    一条节点的意外不能把整批带停（用户要的是「哪几条能用」，不是第一个错误）。
    """
    node_id = str(node.get('id') or '')
    result = {
        'id': node_id,
        'remark': str(node.get('remark') or ''),
        'region': str(node.get('region') or ''),
        'protocol': str(node.get('protocol') or ''),
        'ok': False,
        'ms': 0,
        'exit_ip': '',
        'exit_info': '',
        'error': '',
        'note': '',
        'scanned_at': 0,
    }
    started = time.monotonic()
    cfg_path: Path | None = None
    log_path: Path | None = None
    proc = None
    try:
        port = free_port()
        cfg_path = tmp_dir() / f'{safe_id(node_id)}.json'
        _atomic_write_json(cfg_path, build_config(node, port, front_port))
        log_path = log_dir() / f'{safe_id(node_id)}.log'
        # 日志直接由子进程写文件（不经过管道）：管道没人读会被写满，进程随即卡住。
        with open(log_path, 'wb') as handle:
            proc = subprocess.Popen(
                [str(exe), 'run', '-c', str(cfg_path)],
                stdout=handle, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
        if not _wait_listen(port):
            raise RuntimeError(f'sing-box 未在 {LISTEN_TIMEOUT:.0f}s 内监听 127.0.0.1:{port}')
        request_at = time.monotonic()
        ok, ip, info, error, note = _probe_exit(port, timeout)
        result['ms'] = int((time.monotonic() - request_at) * 1000)
        result.update(ok=ok, exit_ip=ip, exit_info=info, error=error, note=note)
    except Exception as exc:  # noqa: BLE001 —— 一律转成失败结果
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        _kill(proc)
        # 不留垃圾：临时配置与临时日志都删掉（失败原因已经进结果，不必靠日志回溯）
        for path in (cfg_path, log_path):
            try:
                if path is not None:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        if not result['ms']:
            result['ms'] = int((time.monotonic() - started) * 1000)
        result['scanned_at'] = int(time.time())
        if not result['ok'] and (node.get('reality') or node.get('protocol') == 'hysteria2'):
            result['note'] = NOTE_TUNNEL
    return result


# ── 批处理任务 ────────────────────────────────────────────────
def _empty_state() -> dict:
    return {'running': False, 'started_at': 0, 'finished_at': 0, 'total': 0,
            'done': 0, 'ok': 0, 'fail': 0, 'current': '', 'regions': [],
            'results': [], 'error': ''}


def _snapshot() -> dict:
    state = {k: v for k, v in _job.items()}
    state['results'] = list(_job.get('results') or [])
    return state


def _write_state(state: dict) -> None:
    try:
        state_path().parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(state_path(), state)
    except OSError:
        # 落盘失败只影响「重启后还能看到上次结果」，不该打断正在跑的扫描
        pass


def _read_state() -> dict | None:
    try:
        raw = json.loads(state_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    state = _empty_state()
    state.update({k: raw[k] for k in state if k in raw})
    if not isinstance(state.get('results'), list):
        state['results'] = []
    return state


def _find_exe():
    """找 sing-box（交给 nodesource 决定：设置 → v2rayN 目录 → PATH）。"""
    from . import nodesource

    return nodesource.find_singbox()


def _one(node: dict, exe, timeout: float) -> None:
    """跑完一条并立刻落盘（每完成一条写一次，界面轮询才不会看到旧进度）。"""
    with _lock:
        _job['current'] = str(node.get('remark') or node.get('id') or '')
    result = probe_node(node, front_port=front_port(), timeout=timeout, exe=exe)
    with _lock:
        _job['results'].append(result)
        _job['done'] = int(_job.get('done') or 0) + 1
        if result.get('ok'):
            _job['ok'] = int(_job.get('ok') or 0) + 1
        else:
            _job['fail'] = int(_job.get('fail') or 0) + 1
        _job['current'] = ''
        _write_state(_job)


def _finish(cancelled: bool) -> None:
    with _lock:
        _job['running'] = False
        _job['finished_at'] = int(time.time())
        _job['current'] = ''
        if cancelled:
            _job['error'] = '已取消'
        _write_state(_job)


def _run(nodes: list[dict], workers: int, timeout: float) -> None:
    """后台线程主体：串行（默认）或小并发跑完整批。"""
    try:
        exe = _find_exe()
    except Exception as exc:  # noqa: BLE001
        exe = None
        with _lock:
            _job['error'] = f'查找 sing-box 失败：{exc}'
    if not exe or not Path(str(exe)).exists():
        with _lock:
            _job['error'] = _job.get('error') or f'未找到 sing-box 可执行文件（{exe or "空"}）'
        _finish(False)
        return

    try:
        if workers <= 1:
            for node in nodes:
                if _cancel.is_set():
                    break
                _one(node, exe, timeout)
        else:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = []
                for node in nodes:
                    if _cancel.is_set():
                        break
                    futures.append(pool.submit(_one, node, exe, timeout))
                for future in futures:
                    future.result()
    except Exception as exc:  # noqa: BLE001 —— 线程里的意外要落进状态，不能只在控制台
        with _lock:
            _job['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        _finish(_cancel.is_set())


def start_scan(nodes: list[dict], *, regions: list[str] | None = None,
               concurrency: int = 1, timeout: float = 8.0) -> dict:
    """起一个后台扫描任务，立刻返回初始状态（界面据此开始轮询）。"""
    global _thread

    picked = [n for n in (nodes or []) if isinstance(n, dict) and n.get('id')]
    try:
        workers = max(1, min(MAX_CONCURRENCY, int(concurrency or 1)))
    except (TypeError, ValueError):
        workers = 1
    try:
        seconds = max(1.0, float(timeout or 8))
    except (TypeError, ValueError):
        seconds = 8.0
    wanted_regions = [str(r) for r in (regions or [])]

    with _lock:
        _cancel.clear()
        _job.clear()
        _job.update({
            'running': True, 'started_at': int(time.time()), 'finished_at': 0,
            'total': len(picked), 'done': 0, 'ok': 0, 'fail': 0, 'current': '',
            'regions': wanted_regions, 'results': [], 'error': '',
        })
        _write_state(_job)
        _thread = threading.Thread(target=_run, args=(picked, workers, seconds),
                                   name='nodescan', daemon=True)
        _thread.start()
        return _snapshot()


def status() -> dict:
    """当前（或上次）扫描状态。进程重启后盘上残留的 `running=True` 会被纠正。"""
    with _lock:
        if _job:
            return _snapshot()
    stored = _read_state()
    if stored is None:
        return _empty_state()
    if stored.get('running'):
        # 本进程没有活动 job：盘上这份是上次进程被杀时留下的。保留 results，
        # 只把 running 改成 false（否则界面会一直转圈、且再也发不起新扫描）。
        stored['running'] = False
        if not stored.get('finished_at'):
            stored['finished_at'] = int(time.time())
        with _lock:
            if not _job:
                _job.update(stored)
        _write_state(stored)
    return stored


def running() -> bool:
    with _lock:
        return bool(_job.get('running'))


def cancel() -> dict:
    """协作式取消：置标志位，当前这一条测完后退出。

    返回的 `running=False` 是「不会再继续下一批」的语义；正在测的那一条要等它
    自己收尾（进程与临时文件都得清干净），真实进度以 `status()` 为准。
    """
    _cancel.set()
    with _lock:
        if _job.get('running'):
            _job['error'] = '已请求取消（当前这条测完后退出）'
            _write_state(_job)
    return {'ok': True, 'running': False}
