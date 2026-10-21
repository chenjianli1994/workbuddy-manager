'use client';

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {
  ChevronDown,
  CircleAlert,
  ListChecks,
  Loader2,
  Play,
  RefreshCw,
  Route,
  Square,
} from 'lucide-react';
import {errText, nodeApi, proxyApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {fmtDateTime} from '@/lib/format';
import {RichText} from '@/lib/i18n/rich-text';
import {useI18n} from '@/lib/i18n/provider';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {notify} from '@/lib/toast';
import type {
  NodeItem,
  NodeScanJob,
  NodeScanResult,
  NodeSource,
  NodeSourceList,
} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

/** 只测这三个区域（与后端 nodesource.REGION_ORDER 一致） */
const REGION_ORDER = ['JP', 'SG', 'HK'] as const;
type Region = (typeof REGION_ORDER)[number];

/**
 * 区域 → 线路名前缀与端口段（后端 §5.2：JP 21001~21019 / SG 21021~21039 /
 * HK 21041~21059，每段 19 个）。
 *
 * 这里只用于「确认框里的线路名与端口预览」，真正的分配在服务端 —— 前端算不出的
 * 有两件事：同一批节点重复 apply 时的「id → 已有线路名」幂等映射，以及某条已有
 * 线路到底指向哪个节点。所以预览按「所有已存在的线路名都算占用」保守推算。
 */
const REGION_SLOTS: Record<Region, {prefix: string; base: number; count: number}> = {
  JP: {prefix: 'jp', base: 21001, count: 19},
  SG: {prefix: 'sg', base: 21021, count: 19},
  HK: {prefix: 'hk', base: 21041, count: 19},
};

const regionRank = (region: string): number => {
  const i = (REGION_ORDER as readonly string[]).indexOf(region);
  return i < 0 ? REGION_ORDER.length : i;
};

/**
 * 按区域顺序给一批节点推算线路名与端口（预览用）。
 *
 * `used` 是已有线路名集合：已存在且指向别的节点的名字同样算占用，因此这里
 * 一律当占用处理（前端不知道已有线路绑的是哪个节点）。
 */
function planRoutes(
  nodes: NodeItem[],
  used: Set<string>,
): {name: string; port: number; remark: string}[] {
  const taken = new Set(used);
  const out: {name: string; port: number; remark: string}[] = [];
  for (const region of REGION_ORDER) {
    const slot = REGION_SLOTS[region];
    for (const node of nodes.filter((n) => n.region === region)) {
      let picked = 0;
      for (let i = 1; i <= slot.count; i += 1) {
        if (!taken.has(`${slot.prefix}${i}`)) {
          picked = i;
          break;
        }
      }
      if (!picked) continue; // 该区域端口段用尽：预览里直接不列，交给后端报 skipped
      const name = `${slot.prefix}${picked}`;
      taken.add(name);
      out.push({name, port: slot.base + picked - 1, remark: node.remark});
    }
  }
  return out;
}

/**
 * 「设置 → 代理」顶部的**节点探测面板**。
 *
 * 三段一条链（见 docs/节点探测与线路生成.md）：
 *   1. 节点源：两条订阅 + v2rayN 的 guiNDB.db，各自条数 / 上次拉取 / 错误；
 *   2. 探测：勾区域 → 起后台任务 → 每 2s 轮询进度（**不走 useTaskRun**，那是
 *      账号任务的状态机；这里是一次性后台任务，只读状态）；
 *   3. 一键转线路：把测通的节点写成常驻线路，再提示去「账号分配」绑号。
 *
 * 表格里的行来自「节点列表」（/api/nodes/list）与「探测结果」（/api/nodes/scan）
 * 的**按 id 合并**：只列结果的话，没测过的节点就整片消失，用户无从知道该测什么。
 */
export function NodeScanPanel() {
  const {t} = useI18n();
  const {isAdmin} = useAuth();

  const [open, setOpen] = useState(true);
  const [src, setSrc] = useState<NodeSourceList | null>(null);
  const [subs, setSubs] = useState<{name: string; url: string; enabled: boolean}[]>([]);
  const [dbEnabled, setDbEnabled] = useState(false);
  const [dbPath, setDbPath] = useState('');
  const [regions, setRegions] = useState<Region[]>([...REGION_ORDER]);
  const [nodes, setNodes] = useState<NodeItem[]>([]);
  const [counts, setCounts] = useState<Record<string, number> | null>(null);
  const [problems, setProblems] = useState<string[]>([]);
  const [job, setJob] = useState<NodeScanJob | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [regionFilter, setRegionFilter] = useState('scan');
  const [busy, setBusy] = useState<string | null>(null);
  const [previewNames, setPreviewNames] = useState<string[] | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);

  const jobRef = useRef<NodeScanJob | null>(null);
  const pollBusy = useRef(false);
  const wasRunning = useRef(false);
  const alive = useRef(true);

  const applyJob = useCallback((next: NodeScanJob) => {
    jobRef.current = next;
    setJob(next);
  }, []);

  const applySources = useCallback((data: NodeSourceList) => {
    setSrc(data);
    setSubs((data.settings.subs || []).map((s) => ({...s})));
    setDbEnabled(Boolean(data.settings.db_enabled));
    setDbPath(data.settings.db_path || '');
    // 后端存的是 string[]，这里只认三个合法区域，其余丢掉（脏数据不该让勾选框消失）
    const saved = (data.settings.regions || [])
      .filter((r): r is Region => (REGION_ORDER as readonly string[]).includes(r));
    setRegions(saved.length ? saved : [...REGION_ORDER]);
  }, []);

  const loadSources = useCallback(async () => {
    try {
      applySources(await nodeApi.sources());
    } catch (e) {
      notify.err(errText(e));
    }
  }, [applySources]);

  const loadNodes = useCallback(async (refresh: boolean) => {
    setBusy('list');
    try {
      const data = await nodeApi.list(refresh);
      setNodes(data.nodes || []);
      setCounts(data.counts || null);
      setProblems(data.problems || []);
      if (refresh) {
        notify.ok(t('nodes.refreshed'),
                  t('nodes.count', {count: String(data.counts?.total ?? 0)}));
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }, [t]);

  useEffect(() => {
    // 非管理员不拉数据：这些接口都是 require_session_admin，拉了只会吃 403
    // 并弹一条没有可行动信息的报错（与 ProxyPanel / 其它设置面板一致）。
    if (!isAdmin) return;
    void loadSources();
    void loadNodes(false);
  }, [isAdmin, loadSources, loadNodes]);

  /**
   * 进度轮询：**只在这一份组件里**管生命周期。
   *
   * · 挂载先 tick 一次 —— 页面刷新/切走再回来时能接上已经在跑的扫描；
   * · 之后交给 `useHeartbeat`：它按间隔重拉，**标签页不可见时跳过**，切回来
   *   立刻补一次。不用裸 `setInterval` 是因为浏览器会把后台标签页的定时器节流
   *   到约 1 次/分钟 —— 用户切回来时界面会「卡在 40%」很久（issue #34 的现场）；
   * · `pollBusy` 防重入：一次请求超过一个间隔时不会把请求堆起来；
   * · `alive` 在 cleanup 里置 false，卸载后回来的响应不会再 setState；
   * · 「没在跑」时直接返回，不发请求（任务只在 running 期间推进，跑完的结果
   *   已经在 state 里，继续拉纯属浪费）。
   */
  const poll = useCallback(async () => {
    if (!isAdmin) return;
    if (pollBusy.current) return;
    if (jobRef.current && !jobRef.current.running) return;
    pollBusy.current = true;
    try {
      const next = await nodeApi.scanStatus();
      if (!alive.current) return;
      applyJob(next);
      if (wasRunning.current && !next.running) {
        notify.ok(t('nodes.scanDone', {ok: String(next.ok), fail: String(next.fail)}));
      }
      wasRunning.current = next.running;
    } catch {
      // 轮询失败不打扰用户：后端重启、页面切后台都会这样，下一拍再试。
    } finally {
      pollBusy.current = false;
    }
  }, [isAdmin, applyJob, t]);

  useHeartbeat(() => void poll(), 2000);

  useEffect(() => {
    if (!isAdmin) return;
    void poll();
  }, [isAdmin, poll]);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  async function saveSources() {
    setBusy('sources');
    try {
      applySources(await nodeApi.saveSources({
        subs, db_path: dbPath, db_enabled: dbEnabled, regions,
      }));
      notify.ok(t('nodes.saved'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  async function startScan() {
    setBusy('scan');
    try {
      const {job: started} = await nodeApi.scan({regions, ids: []});
      applyJob(started);
      notify.ok(t('nodes.scanStarted'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  async function cancelScan() {
    setBusy('cancel');
    try {
      await nodeApi.cancel();
      notify.ok(t('nodes.cancelDone'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  /** 确认框打开时才去读已有线路名：平时不该为了一句预览多打一次接口。 */
  async function loadPreview() {
    setPreviewLoading(true);
    try {
      const list = await proxyApi.routes();
      setPreviewNames(list.routes.map((r) => r.name));
    } catch {
      // 读不到已有线路只影响预览准确度（会显示成「没被占用」），不阻断操作
      setPreviewNames([]);
    } finally {
      setPreviewLoading(false);
    }
  }

  async function doApply() {
    const result = await nodeApi.apply({
      ids: selectedOk,
      assign: {count: 0, include_bound: false},
      verify: true,
    });
    const names = (result.routes || []).map((r) => `${r.name} · ${r.port}`).join('、');
    notify.ok(t('nodes.applyDone', {count: String(result.written)}), names);
    if ((result.tunnel?.missing || []).length) {
      notify.warn(t('nodes.applyMissing', {list: result.tunnel.missing.join(', ')}));
    }
    if ((result.skipped || []).length) {
      notify.warn(t('nodes.applySkipped', {list: result.skipped.join('、')}));
    }
    notify.info(t('nodes.assignHint'));
    setSelected([]);
    await loadNodes(false);
  }

  // 结果按 id 索引：扫描结果是追加顺序，界面自己排（这里按区域 + 备注排）
  const resultById = useMemo(() => {
    const map = new Map<string, NodeScanResult>();
    (job?.results || []).forEach((r) => map.set(r.id, r));
    return map;
  }, [job]);

  const rows = useMemo(() => {
    const merged = (nodes || []).map((node) => ({node, result: resultById.get(node.id) || null}));
    const filtered = merged.filter(({node}) => {
      if (regionFilter === 'all') return true;
      if (regionFilter === 'scan') return (regions as string[]).includes(node.region);
      return node.region === regionFilter;
    });
    return filtered.sort((a, b) => regionRank(a.node.region) - regionRank(b.node.region)
      || a.node.remark.localeCompare(b.node.remark));
  }, [nodes, resultById, regionFilter, regions]);

  const okIds = useMemo(
    () => new Set((job?.results || []).filter((r) => r.ok).map((r) => r.id)),
    [job]);
  // 只认「当前仍然测通」的勾选：重扫后失败的那些不该还留在待转列表里
  const selectedOk = useMemo(
    () => selected.filter((id) => okIds.has(id)), [selected, okIds]);
  const okRows = useMemo(
    () => rows.filter(({result}) => result?.ok).map(({node}) => node.id), [rows]);
  const allOkSelected = okRows.length > 0 && okRows.every((id) => selected.includes(id));

  // 预览与提交都用「按区域排好序的选中节点」：不受当前区域筛选影响
  const selectedNodes = useMemo(() => {
    const byId = new Map((nodes || []).map((n) => [n.id, n]));
    return selectedOk
      .map((id) => byId.get(id))
      .filter((n): n is NodeItem => Boolean(n))
      .sort((a, b) => regionRank(a.region) - regionRank(b.region));
  }, [selectedOk, nodes]);

  const previewPlan = useMemo(
    () => (previewNames === null ? [] : planRoutes(selectedNodes, new Set(previewNames))),
    [previewNames, selectedNodes]);

  const toggleRegion = (region: Region) => {
    setRegions(regions.includes(region)
      ? regions.filter((r) => r !== region)
      : [...regions, region].sort((a, b) => regionRank(a) - regionRank(b)));
  };

  const toggleRow = (id: string) => {
    setSelected(selected.includes(id) ? selected.filter((x) => x !== id) : [...selected, id]);
  };

  const toggleAllOk = () => {
    if (allOkSelected) {
      setSelected(selected.filter((id) => !okRows.includes(id)));
    } else {
      setSelected([...new Set([...selected, ...okRows])]);
    }
  };

  if (!isAdmin) {
    return (
      <div className="rounded-[20px] bg-muted p-8 text-center text-sm">
        <div className="font-medium">{t('nodes.adminRequired')}</div>
        <div className="mx-auto mt-2 max-w-[38rem] text-xs text-muted-foreground">
          {t('nodes.adminRequiredDesc')}
        </div>
      </div>
    );
  }

  const percent = job && job.total > 0
    ? Math.min(100, Math.round((job.done / job.total) * 100)) : 0;

  const renderSourceCard = (source: NodeSource) => {
    const isSub = source.kind === 'sub';
    // 按名字对齐可编辑副本，而不是按下标：/sources 的 sources 数组与 settings.subs
    // 是两份数据，顺序没有任何保证，按下标改会把 A 的 URL 写进 B。
    const index = isSub ? subs.findIndex((s) => s.name === source.name) : -1;
    const current = index >= 0 ? subs[index] : undefined;
    return (
      <div key={`${source.kind}-${source.name}`} className="rounded-2xl bg-background/60 px-3 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium">{source.name}</span>
          <Badge variant="secondary" className="rounded-full px-2 py-0 text-[10px] font-normal">
            {isSub ? t('nodes.sourceSub') : t('nodes.sourceDb')}
          </Badge>
          <Badge variant="outline" className="rounded-full px-2 py-0 text-[10px] font-normal">
            {t('nodes.count', {count: String(source.count)})}
          </Badge>
          <span className="text-[11px] text-muted-foreground">
            {t('nodes.fetchedAt', {
              time: source.fetched_at ? fmtDateTime(source.fetched_at) : t('nodes.neverFetched'),
            })}
          </span>
          <span className="ml-auto flex items-center gap-2">
            <span className="text-[11px] text-muted-foreground">{t('nodes.enabled')}</span>
            <Switch
              checked={isSub ? Boolean(current?.enabled) : dbEnabled}
              aria-label={t('nodes.enabled') + ' · ' + source.name}
              onCheckedChange={(v) => {
                if (isSub) {
                  setSubs(subs.map((s, i) => (i === index ? {...s, enabled: v} : s)));
                } else {
                  setDbEnabled(v);
                }
              }} />
          </span>
        </div>
        {isSub ? (
          <>
            <Input className="mt-2 h-8 bg-background font-mono text-[11px]"
                   value={current?.url ?? ''}
                   placeholder={t('nodes.url')}
                   aria-label={t('nodes.url')}
                   onChange={(e) => setSubs(subs.map((s, i) => (
                     i === index ? {...s, url: e.target.value} : s)))} />
            <p className="mt-1 text-[11px] leading-4 text-muted-foreground">
              {t('nodes.urlHint')}
            </p>
          </>
        ) : (
          <p className="mt-2 truncate font-mono text-[11px] text-muted-foreground"
             title={dbPath || source.path || ''}>
            {t('nodes.dbPath')}: {dbPath || source.path || '—'}
          </p>
        )}
        {source.error ? (
          <p className="mt-1 flex items-start gap-1 text-[11px] leading-4 text-red-600 dark:text-red-400">
            <CircleAlert className="mt-0.5 h-3 w-3 shrink-0" />
            {t('nodes.error', {msg: source.error})}
          </p>
        ) : null}
      </div>
    );
  };

  const subSources = (src?.sources || []).filter((s) => s.kind === 'sub');
  const dbSource = (src?.sources || []).find((s) => s.kind === 'db');

  return (
    <div className="rounded-[20px] bg-muted p-4">
      {/* ── 标题 / 折叠 ── */}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
                className="flex items-center gap-1.5">
          <ChevronDown className={'h-4 w-4 text-muted-foreground transition-transform '
            + (open ? '' : '-rotate-90')} />
          <span className="text-sm font-medium">{t('nodes.title')}</span>
        </button>
        {src && (
          <span className="flex flex-wrap items-center gap-2">
            <Badge variant="outline"
                   className={'rounded-full px-2 py-0 text-[10px] font-normal '
                     + (src.singbox.exists ? '' : 'border-destructive/40 text-destructive')}
                   title={src.singbox.exe || ''}>
              {t('nodes.singbox')} {src.singbox.exists
                ? (src.singbox.version || 'OK') : t('nodes.missing')}
            </Badge>
            <Badge variant="outline"
                   className={'rounded-full px-2 py-0 text-[10px] font-normal '
                     + (src.front.alive ? '' : 'border-destructive/40 text-destructive')}
                   title={t('nodes.front')}>
              {t('nodes.front')} socks {src.front.port}
              {src.front.alive ? '' : ' · ' + t('nodes.unreachable')}
            </Badge>
          </span>
        )}
        {counts && (
          <span className="ml-auto text-[11px] text-muted-foreground">
            {t('nodes.counts', {
              total: String(counts.total ?? 0),
              jp: String(counts.JP ?? 0),
              sg: String(counts.SG ?? 0),
              hk: String(counts.HK ?? 0),
              other: String(counts.other ?? 0),
            })}
          </span>
        )}
      </div>

      {open && (
        <div className="mt-3 space-y-3">
          <div className="text-[11px] leading-4 text-muted-foreground">
            <RichText text={t('nodes.desc')} />
          </div>

          {/* 环境问题：sing-box 找不到 / 前置隧道不通时先说清，否则下面全是失败 */}
          {src && !src.singbox.exists && (
            <div className="rounded-2xl bg-background/60 px-3 py-2 text-[11px] leading-4 text-red-600 dark:text-red-400">
              {t('nodes.singboxMissing')}
            </div>
          )}
          {src && !src.front.alive && (
            <div className="rounded-2xl bg-background/60 px-3 py-2 text-[11px] leading-4 text-red-600 dark:text-red-400">
              {t('nodes.frontDead')}
            </div>
          )}
          {problems.length > 0 && (
            <div className="rounded-2xl bg-background/60 px-3 py-2 text-[11px] leading-4 text-amber-700 dark:text-amber-300">
              {t('nodes.problems', {list: problems.join('；')})}
            </div>
          )}

          {/* ── 节点源 ── */}
          <div className="rounded-2xl bg-muted/40 p-3">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium">{t('nodes.sourcesTitle')}</span>
              <Button variant="outline" size="sm" className="ml-auto h-7 rounded-full text-[11px]"
                      disabled={busy === 'sources'} onClick={() => void saveSources()}>
                {busy === 'sources'
                  ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  : null}
                {t('nodes.save')}
              </Button>
            </div>
            <div className="space-y-2">
              {subSources.map((source) => renderSourceCard(source))}
              {dbSource && renderSourceCard(dbSource)}
              {!src && (
                <div className="flex items-center gap-2 py-4 text-[11px] text-muted-foreground">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  {t('nodes.loadingSources')}
                </div>
              )}
            </div>
          </div>

          {/* ── 区域 / 操作 ── */}
          <div className="flex flex-wrap items-center gap-2 rounded-2xl bg-background/60 px-3 py-2">
            <span className="text-xs font-medium">{t('nodes.regions')}</span>
            {REGION_ORDER.map((region) => (
              <label key={region}
                     className="flex cursor-pointer items-center gap-1.5 rounded-full bg-muted px-2.5 py-1 text-[11px]">
                <input type="checkbox" className="h-3.5 w-3.5 accent-foreground"
                       checked={regions.includes(region)}
                       disabled={Boolean(job?.running)}
                       onChange={() => toggleRegion(region)} />
                {region}
              </label>
            ))}
            <div className="ml-auto flex flex-wrap items-center gap-2">
              <Button variant="outline" size="sm" className="h-8 rounded-full"
                      disabled={busy === 'list'} onClick={() => void loadNodes(true)}>
                {busy === 'list'
                  ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  : <RefreshCw className="mr-1.5 h-3.5 w-3.5" />}
                {busy === 'list' ? t('nodes.refreshing') : t('nodes.refresh')}
              </Button>
              <Button size="sm" className="h-8 rounded-full"
                      disabled={Boolean(job?.running) || regions.length === 0 || busy === 'scan'}
                      onClick={() => void startScan()}>
                {busy === 'scan'
                  ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  : <Play className="mr-1.5 h-3.5 w-3.5" />}
                {busy === 'scan' ? t('nodes.starting') : t('nodes.startScan')}
              </Button>
              <Button variant="outline" size="sm" className="h-8 rounded-full"
                      disabled={!job?.running || busy === 'cancel'}
                      onClick={() => void cancelScan()}>
                <Square className="mr-1.5 h-3 w-3" />
                {busy === 'cancel' ? t('nodes.cancelling') : t('nodes.cancel')}
              </Button>
            </div>
          </div>

          {/* ── 进度 ── */}
          {job && (job.running || job.total > 0) && (
            <div className="rounded-2xl bg-background/60 px-3 py-2">
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                <div className="h-full rounded-full bg-primary transition-all"
                     style={{width: `${Math.max(job.running ? 2 : 0, percent)}%`}} />
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
                <span className="tabular-nums">
                  {t('nodes.progress', {done: String(job.done), total: String(job.total)})}
                  {' · '}{percent}%
                </span>
                {job.running && job.current ? (
                  <span className="truncate">{t('nodes.current', {name: job.current})}</span>
                ) : null}
                <span className="text-emerald-600 dark:text-emerald-400">
                  {t('nodes.ok')} {job.ok}
                </span>
                <span className="text-red-600 dark:text-red-400">
                  {t('nodes.fail')} {job.fail}
                </span>
                {job.error ? (
                  <span className="text-red-600 dark:text-red-400">{job.error}</span>
                ) : null}
              </div>
            </div>
          )}

          {/* ── 结果表 ── */}
          <div className="rounded-2xl bg-muted/40 p-3">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium">{t('nodes.resultsTitle')}</span>
              {selectedOk.length > 0 && (
                <Badge variant="secondary" className="rounded-full px-2 py-0 text-[10px] font-normal">
                  {t('nodes.selectedCount', {count: String(selectedOk.length)})}
                </Badge>
              )}
              <span className="ml-auto flex flex-wrap items-center gap-2">
                <Button variant="ghost" size="sm" className="h-7 rounded-full text-[11px]"
                        disabled={okRows.length === 0} onClick={toggleAllOk}>
                  <ListChecks className="mr-1.5 h-3.5 w-3.5" />
                  {t('nodes.selectOk')}
                </Button>
                <Select value={regionFilter} onValueChange={setRegionFilter}>
                  <SelectTrigger className="h-7 w-32 rounded-full bg-background text-[11px]"
                                 aria-label={t('nodes.filterRegion')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="scan">{t('nodes.filterScan')}</SelectItem>
                    <SelectItem value="all">{t('nodes.filterAll')}</SelectItem>
                    {REGION_ORDER.map((region) => (
                      <SelectItem key={region} value={region}>{region}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </span>
            </div>

            {nodes.length === 0 ? (
              <EmptyState icon={Route} title={t('nodes.noNodes')}
                          description={t('nodes.noNodesHint')}>
                <Button variant="outline" size="sm" className="rounded-full"
                        disabled={busy === 'list'} onClick={() => void loadNodes(true)}>
                  <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                  {t('nodes.refresh')}
                </Button>
              </EmptyState>
            ) : rows.length === 0 ? (
              <EmptyState icon={Route} title={t('nodes.filterEmpty')}
                          description={t('nodes.filterEmptyDesc')} />
            ) : (
              <div className="overflow-hidden rounded-2xl bg-background/60">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead className="w-8 text-xs">
                        <input type="checkbox" className="h-3.5 w-3.5 cursor-pointer accent-foreground"
                               aria-label={t('nodes.selectOk')}
                               checked={allOkSelected}
                               disabled={okRows.length === 0}
                               onChange={toggleAllOk} />
                      </TableHead>
                      <TableHead className="text-xs">{t('nodes.colRemark')}</TableHead>
                      <TableHead className="w-14 text-xs">{t('nodes.colRegion')}</TableHead>
                      <TableHead className="w-20 text-xs">{t('nodes.colProtocol')}</TableHead>
                      <TableHead className="w-16 text-right text-xs">{t('nodes.colMs')}</TableHead>
                      <TableHead className="w-32 text-xs">{t('nodes.colExitIp')}</TableHead>
                      <TableHead className="w-40 text-xs">{t('nodes.colLocation')}</TableHead>
                      <TableHead className="text-xs">{t('nodes.colStatus')}</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {rows.map(({node, result}) => (
                      <TableRow key={node.id}>
                        <TableCell>
                          <input type="checkbox" className="h-3.5 w-3.5 accent-foreground"
                                 aria-label={t('nodes.selectRow', {name: node.remark})}
                                 checked={selected.includes(node.id)}
                                 disabled={!result?.ok}
                                 onChange={() => toggleRow(node.id)} />
                        </TableCell>
                        <TableCell className="max-w-[22rem]">
                          <span className="block truncate text-xs" title={node.remark}>
                            {node.remark}
                          </span>
                          <span className="block truncate text-[10px] text-muted-foreground"
                                title={node.server}>
                            {node.source_name} · {node.server}:{node.port}
                          </span>
                        </TableCell>
                        <TableCell className="text-[11px]">
                          {node.region || t('nodes.regionOther')}
                        </TableCell>
                        <TableCell className="text-[11px] text-muted-foreground">
                          {node.protocol}
                          {node.reality ? ' · reality' : ''}
                          {node.transport && node.transport !== 'tcp'
                            ? ` · ${node.transport}` : ''}
                        </TableCell>
                        <TableCell className="text-right text-[11px] tabular-nums text-muted-foreground">
                          {result?.ok ? result.ms : '—'}
                        </TableCell>
                        <TableCell className="font-mono text-[11px] text-muted-foreground">
                          {result?.ok ? (result.exit_ip || '—') : '—'}
                        </TableCell>
                        <TableCell className="max-w-[12rem] truncate text-[11px] text-muted-foreground"
                                   title={result?.exit_info || ''}>
                          {result?.ok ? (result.exit_info || '—') : '—'}
                        </TableCell>
                        <TableCell className="text-[11px]">
                          {result ? (
                            result.ok ? (
                              <span className="flex items-center gap-1.5 text-emerald-600 dark:text-emerald-400">
                                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                                {t('nodes.statusOk')}
                              </span>
                            ) : (
                              <span className="flex flex-col gap-0.5 text-red-600 dark:text-red-400"
                                    title={result.error || result.note || ''}>
                                <span className="flex items-center gap-1.5">
                                  <span className="h-1.5 w-1.5 rounded-full bg-red-500" />
                                  {t('nodes.statusFail')}
                                </span>
                                <span className="pl-3 leading-tight">
                                  {result.error || result.note}
                                </span>
                              </span>
                            )
                          ) : node.usable ? (
                            <span className="flex items-center gap-1.5 text-muted-foreground">
                              <span className="h-1.5 w-1.5 rounded-full bg-muted-foreground/40" />
                              {t('nodes.statusIdle')}
                            </span>
                          ) : (
                            <span className="flex flex-col gap-0.5 text-red-600 dark:text-red-400">
                              <span className="flex items-center gap-1.5">
                                <span className="h-1.5 w-1.5 rounded-full bg-red-500" />
                                {t('nodes.statusFail')}
                              </span>
                              <span className="pl-3 leading-tight">
                                {node.reason || t('nodes.unusable')}
                              </span>
                            </span>
                          )}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
            <p className="mt-2 text-[11px] leading-4 text-muted-foreground">
              <RichText text={t('nodes.resultsHint')} />
            </p>
          </div>

          {/* ── 一键转线路 ── */}
          <div className="flex flex-wrap items-center gap-2 rounded-2xl bg-background/60 px-3 py-2">
            <span className="flex min-w-0 flex-1 items-center gap-1.5 text-[11px] leading-4 text-muted-foreground">
              <Route className="h-3.5 w-3.5 shrink-0" />
              <RichText text={t('nodes.applyNote')} />
            </span>
            <span className="flex items-center gap-2">
              <Button variant="ghost" size="sm" className="h-8 rounded-full"
                      disabled={selected.length === 0}
                      onClick={() => setSelected([])}>
                {t('nodes.clearSelect')}
              </Button>
              <ConfirmDialog
                title={t('nodes.applyTitle')}
                description={t('nodes.applyDesc')}
                confirmText={t('nodes.applyRun')}
                confirmDisabled={selectedOk.length === 0}
                onOpenChange={(next) => {
                  if (next) void loadPreview();
                }}
                onConfirm={doApply}
                content={
                  <div className="rounded-2xl bg-muted/40 px-3 py-2 text-xs">
                    {previewLoading || previewNames === null ? (
                      <span className="flex items-center gap-2 text-muted-foreground">
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        {t('nodes.applyPreviewLoading')}
                      </span>
                    ) : previewPlan.length === 0 ? (
                      <span className="text-muted-foreground">{t('nodes.applyPreviewEmpty')}</span>
                    ) : (
                      <>
                        <div className="mb-1.5 text-[11px] text-muted-foreground">
                          {t('nodes.applyPreview')}
                        </div>
                        <div className="flex flex-wrap gap-1.5">
                          {previewPlan.map((plan) => (
                            <Badge key={plan.name} variant="secondary"
                                   className="font-mono text-[10px] font-normal"
                                   title={plan.remark}>
                              {t('nodes.applyPort', {name: plan.name, port: String(plan.port)})}
                            </Badge>
                          ))}
                        </div>
                      </>
                    )}
                  </div>
                }
                trigger={
                  <Button className="h-8 rounded-full"
                          disabled={selectedOk.length === 0}>
                    <Route className="mr-1.5 h-3.5 w-3.5" />
                    {t('nodes.apply')}
                  </Button>
                } />
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
