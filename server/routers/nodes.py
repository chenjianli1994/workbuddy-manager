"""节点探测与一键转线路的接口（设置 → 代理 → 节点探测）。

三段式，与文档第 6 节的契约一一对应：

  · **节点源**：`GET/PUT /api/nodes/sources`（订阅 URL 一律脱敏回显）、
    `POST /api/nodes/list`（列表 / 刷新）；
  · **临时探测**：`POST /api/nodes/scan` 起后台任务、`GET /api/nodes/scan` 轮询、
    `POST /api/nodes/scan/cancel` 协作式取消；
  · **落地**：`POST /api/nodes/apply`（写常驻配置 → 重启 → 等 listen → 写上游
    proxies → 可选分配账号）、`POST /api/nodes/tunnel/restart`。

为什么要后台任务而不是同步跑完：JP+SG+HK 约 72 条，串行 6~10 分钟，浏览器等不了；
而且这条链路**不能占用** `/api/proxy-routes/probe-all`（那边是常驻线路的自检）。
"""
from __future__ import annotations

import asyncio
import socket
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import security
from ..iputil import client_ip
from ..services import nodescan, proxyroutes, routetunnel

try:                    # 节点源与本文并行开发：缺它时不该让整个 app 起不来
    from ..services import nodesource
except ImportError:     # pragma: no cover —— 只在对方文件尚未落地时走到
    nodesource = None   # type: ignore[assignment]

router = APIRouter(prefix='/api/nodes', tags=['nodes'])


def _src():
    """节点源模块（`server/services/nodesource.py`）。

    延迟到调用时再取：那个文件由并行开发的另一位负责，接口层不该因为它的
    加载时序问题整体起不来；测试也只需把它替换成桩。
    """
    if nodesource is None:
        raise HTTPException(status_code=503, detail='节点源模块不可用（server/services/nodesource.py 未就绪）')
    return nodesource


def _port_alive(port: int) -> bool:
    try:
        with socket.create_connection(('127.0.0.1', int(port)), 0.3):
            return True
    except OSError:
        return False


# ── 请求体 ───────────────────────────────────────────────────
class SubIn(BaseModel):
    name: str = ''
    url: str = ''
    enabled: bool = True


class SourcesIn(BaseModel):
    """全部字段可选：只改传了的（未传 = 不动，而不是清空）。"""
    subs: list[SubIn] | None = None
    db_path: str | None = None
    db_enabled: bool | None = None
    regions: list[str] | None = None
    front_port: int | None = None
    singbox_exe: str | None = None
    concurrency: int | None = None
    timeout: float | None = None


class ListIn(BaseModel):
    refresh: bool = False


class ScanIn(BaseModel):
    regions: list[str] = Field(default_factory=list)
    ids: list[str] = Field(default_factory=list)
    concurrency: int = 1
    timeout: float = 8


class AssignIn(BaseModel):
    count: int = 0
    include_bound: bool = False


class ApplyIn(BaseModel):
    ids: list[str] = Field(default_factory=list)
    assign: AssignIn = Field(default_factory=AssignIn)
    verify: bool = True


# ── 节点源 ───────────────────────────────────────────────────
def _sources_payload() -> dict:
    """`GET/PUT /api/nodes/sources` 的响应（订阅凭据脱敏）。"""
    src = _src()
    settings = src.settings() or {}
    try:
        data = src.load_nodes(refresh=False) or {}
    except Exception as exc:  # noqa: BLE001 —— 读缓存失败不该让设置页整块打不开
        data = {'nodes': [], 'problems': [f'读取节点缓存失败：{exc}']}
    nodes = [n for n in (data.get('nodes') or []) if isinstance(n, dict)]
    per_source = Counter(str(n.get('source_name') or '') for n in nodes)
    fetched = settings.get('fetched_at') if isinstance(settings.get('fetched_at'), dict) else {}
    errors = settings.get('errors') if isinstance(settings.get('errors'), dict) else {}

    sources: list[dict] = []
    for sub in (settings.get('subs') or src.DEFAULT_SUBS):
        name = str(sub.get('name') or '')
        sources.append({
            'kind': 'sub',
            'name': name,
            'url': src.mask_url(str(sub.get('url') or '')),
            'enabled': sub.get('enabled', True) is not False,
            'count': per_source.get(name, 0),
            'fetched_at': int(fetched.get(name) or 0),
            'error': str(errors.get(name) or ''),
        })
    db_path = str(settings.get('db_path') or '') or str(src.find_v2rayn_db() or '')
    sources.append({
        'kind': 'db',
        'name': 'v2rayN',
        'path': db_path,
        'enabled': settings.get('db_enabled') is True,
        'count': per_source.get('v2rayN', 0),
        'fetched_at': int(fetched.get('v2rayN') or 0),
        'error': str(errors.get('v2rayN') or ''),
    })

    exe = src.find_singbox()
    front_port = int(settings.get('front_port') or nodescan.front_port())
    return {
        'sources': sources,
        'settings': {
            'regions': list(settings.get('regions') or src.REGION_ORDER),
            'front_port': front_port,
            'concurrency': int(settings.get('concurrency') or 1),
            'timeout': float(settings.get('timeout') or 8),
            'db_path': db_path,
            'db_enabled': settings.get('db_enabled') is True,
            'singbox_exe': str(settings.get('singbox_exe') or ''),
        },
        'singbox': {
            'exe': str(exe or ''),
            'exists': bool(exe) and Path(str(exe)).exists(),
            'version': (src.singbox_version(exe) if exe else '') or '',
        },
        'front': {'port': front_port, 'alive': _port_alive(front_port)},
        # 失败不静默：订阅拉取失败、db 不存在这些都要摆到界面上（文档第 7 节）
        'problems': list(data.get('problems') or []),
    }


@router.get('/sources')
def get_node_sources(user: dict = Depends(security.require_session_admin)) -> dict:
    """节点源与探测参数（订阅 URL 只回脱敏串）。"""
    return _sources_payload()


@router.put('/sources')
def save_node_sources(request: Request, body: SourcesIn,
                      user: dict = Depends(security.require_session_admin)) -> dict:
    """保存节点源与探测参数。URL 里带 `***` 时沿用已存的那份凭据。"""
    src = _src()
    current = src.settings() or {}
    patch: dict = {}
    if body.subs is not None:
        stored = {str(sub.get('name') or ''): str(sub.get('url') or '')
                  for sub in (current.get('subs') or []) if isinstance(sub, dict)}
        subs: list[dict] = []
        for sub in body.subs:
            name = str(sub.name or '').strip()
            subs.append({'name': name,
                         # keep_secret(old, new)：old 是已存的那份，new 是本次提交的
                         'url': src.keep_secret(stored.get(name, ''), str(sub.url or '')),
                         'enabled': bool(sub.enabled)})
        patch['subs'] = subs
    if body.regions is not None:
        valid = {str(region).upper() for region in (src.REGION_ORDER or ())}
        picked = [str(region).upper() for region in body.regions
                  if str(region).upper() in valid]
        patch['regions'] = picked or list(src.REGION_ORDER)
    for field in ('db_path', 'db_enabled', 'front_port', 'singbox_exe',
                  'concurrency', 'timeout'):
        value = getattr(body, field)
        if value is not None:
            patch[field] = value
    if patch:
        src.save_settings(patch)
    security.audit(user, 'update_node_sources', '',
                   f"改动字段：{'、'.join(sorted(patch)) or '无'}；来源 {client_ip(request)}")
    return _sources_payload()


@router.post('/list')
def list_nodes(request: Request, body: ListIn,
               user: dict = Depends(security.require_session_admin)) -> dict:
    """节点列表。`refresh=true` 重新拉订阅，false 用缓存（默认 false）。"""
    src = _src()
    data = src.load_nodes(refresh=bool(body.refresh)) or {}
    total = len(data.get('nodes') or [])
    security.audit(user, 'list_nodes', '',
                   f"刷新={bool(body.refresh)}；共 {total} 条；来源 {client_ip(request)}")
    return data


# ── 临时探测 ─────────────────────────────────────────────────
@router.post('/scan')
def start_node_scan(request: Request, body: ScanIn,
                    user: dict = Depends(security.require_session_admin)) -> dict:
    """起一轮临时隧道探测（后台线程，界面轮询 `GET /api/nodes/scan`）。"""
    src = _src()
    state = nodescan.status()
    if state.get('running'):
        remaining = max(0, int(state.get('total') or 0) - int(state.get('done') or 0))
        raise HTTPException(status_code=409, detail=f'已有扫描在进行（还剩 {remaining} 条）')

    data = src.load_nodes(refresh=False) or {}
    nodes = [n for n in (data.get('nodes') or []) if isinstance(n, dict)]
    regions = [str(region).upper() for region in
               (body.regions or (src.settings() or {}).get('regions') or src.REGION_ORDER)]
    wanted_ids = {str(node_id) for node_id in body.ids}
    picked = [n for n in nodes
              if (not wanted_ids or str(n.get('id')) in wanted_ids)
              and str(n.get('region') or '').upper() in regions
              # usable=False 的节点连 sing-box 出站都拼不出来，测它只是浪费一轮时间
              and n.get('usable', True) is not False
              and isinstance(n.get('outbound'), dict)]
    if not picked:
        raise HTTPException(status_code=400,
                            detail='没有可探测的节点（检查区域勾选、以及节点能否转成 sing-box 出站）')

    job = nodescan.start_scan(picked, regions=regions,
                              concurrency=body.concurrency, timeout=body.timeout)
    security.audit(user, 'scan_nodes', '',
                   f"探测 {len(picked)} 条；区域 {'/'.join(regions)}；"
                   f"并发 {body.concurrency}；来源 {client_ip(request)}")
    return {'job': job}


@router.get('/scan')
def get_node_scan(user: dict = Depends(security.require_session_admin)) -> dict:
    """扫描进度与逐条结果（进程重启后 `running` 会被纠正为 false）。"""
    return nodescan.status()


@router.post('/scan/cancel')
def cancel_node_scan(request: Request,
                     user: dict = Depends(security.require_session_admin)) -> dict:
    """取消扫描：协作式，当前这一条测完后退出。"""
    result = nodescan.cancel()
    security.audit(user, 'cancel_node_scan', '', f'来源 {client_ip(request)}')
    return result


# ── 一键转线路 ───────────────────────────────────────────────
@router.post('/apply')
def apply_node_routes(request: Request, body: ApplyIn,
                      user: dict = Depends(security.require_session_admin)) -> dict:
    """把测通的节点落地成常驻线路（顺序见文档第 6 节，不能反）。

    同步路由：这一串里既有子进程（重启常驻实例）、也有最多 10s 的等 listen，
    放进事件循环会把整个面板卡住；同步路由由 FastAPI 放到线程池里跑。
    """
    src = _src()
    state = nodescan.status()
    ok_results = [r for r in (state.get('results') or [])
                  if isinstance(r, dict) and r.get('ok')]
    wanted_ids = {str(node_id) for node_id in body.ids}
    picked = [r for r in ok_results
              if not wanted_ids or str(r.get('id')) in wanted_ids]
    if not picked:
        raise HTTPException(status_code=400,
                            detail='没有测通的节点可落地（先跑一次探测，或勾选成功的条目）')

    data = src.load_nodes(refresh=False) or {}
    by_id = {str(n.get('id')): n for n in (data.get('nodes') or []) if isinstance(n, dict)}
    items: list[dict] = []
    skipped: list[str] = []
    for result in picked:
        node = by_id.get(str(result.get('id')))
        label = str(result.get('remark') or result.get('id') or '')
        if node is None:
            skipped.append(f'{label}：节点已不在当前列表里（重新刷新后再试）')
            continue
        region = str(result.get('region') or node.get('region') or '').upper()
        if region not in routetunnel.PORT_RANGES:
            skipped.append(f'{label}：区域 {region or "未知"} 没有端口段')
            continue
        if not isinstance(node.get('outbound'), dict):
            skipped.append(f'{label}：转不成 sing-box 出站')
            continue
        items.append({'id': str(node.get('id')), 'region': region,
                      'outbound': node['outbound'], 'remark': label})
    if not items:
        raise HTTPException(status_code=400, detail='；'.join(skipped) or '没有可落地的节点')

    # ① 分配名字 / 端口并写常驻配置
    try:
        routes = routetunnel.upsert_routes(items)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not routes:
        raise HTTPException(status_code=409, detail='没有写进任何线路（端口段或名字已用尽）')
    for route, item in zip(routes, items):
        route['remark'] = item['remark']

    # ② 重启常驻实例 ③ 等端口 listen
    exe = src.find_singbox()
    started = routetunnel.restart_tunnel(exe) if exe else {
        'restarted': False, 'pid': 0, 'error': '未找到 sing-box 可执行文件'}
    wait = routetunnel.wait_listen([route['port'] for route in routes], timeout=10.0)
    tunnel = {'restarted': bool(started.get('restarted')),
              'pid': int(started.get('pid') or 0),
              'error': str(started.get('error') or ''),
              'listening': wait['listening'],
              'missing': wait['missing']}

    # ④ 可选：经每条新线路各探一次出口 IP（契约要求在第 4 步之后做）
    if body.verify:
        routes = asyncio.run(routetunnel.verify_routes(routes, timeout=8.0))
    else:
        for route in routes:
            route.setdefault('exit_ip', '')

    # ⑤ 登记进上游 config.json 的 proxies 段（其它键原样保留）
    config_path = routetunnel.write_upstream_proxies(routes)

    # ⑥ 可选：给每条新线路自动分配账号
    assigned = 0
    if body.assign and int(body.assign.count or 0) > 0:
        for route in routes:
            try:
                result = proxyroutes.auto_assign(
                    route['name'], int(body.assign.count),
                    include_bound=bool(body.assign.include_bound))
                assigned += int(result.get('updated') or 0)
            except proxyroutes.RouteError as exc:
                skipped.append(f'{route["name"]}：分配账号失败 {exc}')

    security.audit(user, 'apply_node_routes', '',
                   f"落地 {len(routes)} 条（{'、'.join(r['name'] for r in routes)}）；"
                   f"重启={'成功' if tunnel['restarted'] else '失败'}；"
                   f"监听 {len(tunnel['listening'])}/{len(routes)}；"
                   f"分配账号 {assigned}；来源 {client_ip(request)}")
    return {'routes': routes, 'written': len(routes), 'config_path': config_path,
            'tunnel': tunnel, 'assigned': assigned, 'skipped': skipped}


@router.post('/tunnel/restart')
def restart_node_tunnel(request: Request,
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """只重启常驻实例（配置没改、进程死了时用），并回报哪些端口没起来。"""
    src = _src()
    exe = src.find_singbox()
    started = routetunnel.restart_tunnel(exe) if exe else {
        'restarted': False, 'pid': 0, 'error': '未找到 sing-box 可执行文件'}
    ports = routetunnel.tunnel_ports()
    wait = routetunnel.wait_listen(ports, timeout=10.0)
    security.audit(user, 'restart_node_tunnel', '',
                   f"重启={'成功' if started.get('restarted') else '失败'}；"
                   f"监听 {len(wait['listening'])}/{len(ports)}；来源 {client_ip(request)}")
    return {'restarted': bool(started.get('restarted')),
            'pid': int(started.get('pid') or 0),
            'error': str(started.get('error') or ''),
            'listening': wait['listening'],
            'missing': wait['missing']}
