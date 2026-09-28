'use client';

/**
 * 顶栏上的版本徽章：一眼看出「装的是哪一版、要不要更新」。
 *
 * 为什么要有它（用户反馈）：版本号原先只藏在「头像 → 关于」弹窗里，平时看不见，
 * 也就无从知道 GitHub 上有没有新版本。现在放在每页都可见的位置，并且用颜色区分
 * 状态 —— 绿=已是最新，橙=有更新，灰=还没查出来/查询失败。
 *
 * 数据来自后端已有的接口（`/api/system/versions` + `/api/system/check-update`）：
 * 后者在服务端缓存 6 小时，所以这里放心在每次进页面时调一次，不会把 GitHub 的
 * 未认证额度打满（额度只有 60 次/小时/IP，撞上去就是 403，见 updater._gh_token）。
 *
 * 两个维度都算：**管理端**（本仓库的 Release）与**上游**（workbuddy2api 的默认
 * 分支提交）。任一有更新就变橙 —— 用户要回答的问题只有一个：「有没有东西该更新了」。
 */
import Link from 'next/link';
import {useEffect, useState} from 'react';

import {systemApi} from '@/lib/api';
import {fmtDateTime} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {UpdateCheck} from '@/lib/types';

export function VersionBadge() {
  const t = useT();
  const [version, setVersion] = useState<string | null>(null);
  /** null = 尚未拿到结果（含查询失败），决定颜色与提示文案 */
  const [check, setCheck] = useState<UpdateCheck | null>(null);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const v = await systemApi.versions();
        if (alive && v?.manager) setVersion(v.manager);
      } catch {
        /* 未登录/网络异常：版本号留空，颜色按「未知」处理 */
      }
      try {
        const c = await systemApi.checkUpdate();
        if (alive) setCheck(c);
      } catch {
        /* 检测失败：保持 null（灰色），不假装「已是最新」 */
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const hasUpdate = check?.has_any === true;
  // 有一侧**查不动**（网络不通 / GitHub 限流）时不能报绿：绿的意思是「查过了，是最新」，
  // 而查不动只能说明不知道 —— 这个区别很重要，否则用户会以为永远不需要更新。
  // 判据是 `unverifiable` 而非「有没有 error」：仓库名配错（404）也是 error，但那是
  // **确定的**结论，等多久都不会变，算成「无法确认」会让徽章因配置问题永远灰着。
  const unchecked = !!check && (check.manager.unverifiable || check.upstream.unverifiable);
  // 颜色即结论：橙=有更新，绿=查过了且是最新，灰=还没查出结果（未检测/查询失败）
  const tone = hasUpdate
    ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
    : check && !unchecked
      ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
      : 'bg-muted text-muted-foreground';

  // 两侧分开说，且**每侧自己带失败原因** —— 查不动就直说查不动，不能说成「已是最新」
  // （403 限流、网络不通与「真的没更新」是三件事，混起来等于误导）。
  const lines: string[] = [];
  if (check) {
    const m = check.manager;
    lines.push(
      m.has_update
        ? t('version.managerUpdate', {cur: m.current, latest: m.latest})
        : m.latest
          ? t('version.managerLatest', {cur: m.current})
          : t(m.unverifiable ? 'version.managerUnknown' : 'version.managerMissing', {
              cur: m.current,
              msg: m.error || t('version.unknown'),
            }),
    );
    // 有数据、但这次没查成：先把已知的版本号给出来，再补一句这是**上一次**的结果 ——
    // 否则「已是最新」会被当成刚刚确认过的结论（额度 60 次/小时时这是常态）。
    if (m.error && m.latest) lines.push(t('version.refreshFailed', {msg: m.error}));

    const up = check.upstream;
    if (up.current || up.latest) {
      lines.push(
        up.has_update
          ? t('version.upstreamUpdate', {
              cur: up.current || t('version.unknown'),
              latest: up.latest || t('version.unknown'),
              n: up.ahead ?? 0,
            })
          : t('version.upstreamLatest', {cur: up.current || t('version.unknown')}),
      );
      if (up.error) lines.push(t('version.refreshFailed', {msg: up.error}));
    } else {
      // 查不动说「无法确认」；「仓库不存在」是**确定**的结论，直接说这件事（该去改配置）
      lines.push(
        up.unverifiable
          ? t('version.upstreamUnknown', {cur: up.current || t('version.unknown'), msg: up.error})
          : t('version.upstreamMissing', {msg: up.error}),
      );
    }
    if (check.checked_at) lines.push(t('version.checkedAt', {when: fmtDateTime(check.checked_at)}));
  } else {
    lines.push(t('version.checking'));
  }
  lines.push(t('version.openSettings'));

  return (
    <Link
      href="/settings"
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium tabular-nums transition-colors ${tone}`}
      title={lines.join(String.fromCharCode(10))}
    >
      <span className="size-1.5 rounded-full bg-current" aria-hidden />
      {version ? version : t('version.unknown')}
      {hasUpdate && <span>{t('version.badgeUpdate')}</span>}
    </Link>
  );
}
