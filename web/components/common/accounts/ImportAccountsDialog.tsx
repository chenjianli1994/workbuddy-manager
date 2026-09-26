'use client';

import {useEffect, useRef, useState} from 'react';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {accountApi, errText} from '@/lib/api';
import type {AccountImportResult} from '@/lib/types';
import {realmLabel} from '@/lib/realm-context';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {AlertTriangle, CheckCircle2, FileJson, Loader2, Upload} from 'lucide-react';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

/**
 * 文件大小的**本地**预检（与 `server/services/acctimport.MAX_FILE_BYTES` 同一数值）。
 *
 * 这不是「规则的第二份实现」，而是一道省事故的闸：浏览器会把整个文件读成字符串
 * 再上传，误选一个几百 MB 的文件时，先卡在本地比传完再被服务端拒绝好。文件个数、
 * 账号条数、字段完整性这些判据**只在服务端**有（多了会明确报错，不静默截断）。
 */
const MAX_FILE_BYTES = 1024 * 1024;

/**
 * 导入账号（JSON 文件）。
 *
 * 为什么要这个入口：面板原来只能扫码加号。手里已经有一批凭证时（`auto_take`
 * 这类工具导出的 JSON），用户唯一的办法是逐个重新扫码 —— 而凭证本来就在。
 *
 * 弹窗**不关闭直到用户自己关**：导入是批处理，一个文件里的坏条目不该盖住其它
 * 文件的结果。成功的账号当场刷新列表，失败的原因逐条留在弹窗里。
 */
export function ImportAccountsDialog({
  open,
  onOpenChange,
  onSuccess,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 有账号写进去之后调用（刷新账号列表） */
  onSuccess: () => void;
}) {
  const t = useT();
  const inputRef = useRef<HTMLInputElement>(null);
  const [picked, setPicked] = useState<File[]>([]);
  const [oversized, setOversized] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<AccountImportResult | null>(null);

  // 每次打开都从干净状态开始：否则上一次的结果会混进这一批，用户分不清
  // 「这是我刚导入的」还是「上次留下的」。
  useEffect(() => {
    if (open) {
      setPicked([]);
      setOversized([]);
      setBusy(false);
      setError('');
      setResult(null);
    }
  }, [open]);

  function pick(list: FileList | null) {
    const files = Array.from(list ?? []);
    if (inputRef.current) inputRef.current.value = '';
    if (!files.length) return;
    const tooBig = files.filter((f) => f.size > MAX_FILE_BYTES);
    setOversized(tooBig.map((f) => f.name));
    setPicked(files.filter((f) => f.size <= MAX_FILE_BYTES));
    setResult(null);
    setError('');
  }

  async function run() {
    if (!picked.length || busy) return;
    setBusy(true);
    setError('');
    try {
      const files = await Promise.all(
        picked.map(async (f) => ({name: f.name, content: await f.text()})),
      );
      const r = await accountApi.importFiles(files);
      setResult(r);
      if (r.added + r.updated > 0) {
        notify.ok(
          t('accounts.importDone'),
          t('accounts.importSummary', {added: r.added, updated: r.updated, failed: r.failed}),
        );
        onSuccess();
      }
      // 一个都没进去：不弹成功样式的提示，原因就在弹窗里，别让用户以为成了
      if (r.added + r.updated === 0 && r.failed > 0) {
        notify.err(t('accounts.importNothing'), t('accounts.importNothingDesc'));
      }
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[520px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>{t('accounts.importTitle')}</DialogTitle>
          <DialogDescription>{t('accounts.importDesc')}</DialogDescription>
        </DialogHeader>

        <DialogBody className="max-h-[min(60vh,460px)]">
          <div className="space-y-3">
            <label className="flex cursor-pointer flex-col items-center gap-1.5 rounded-2xl border border-dashed border-border/70 bg-muted/40 px-4 py-5 text-center transition-colors hover:bg-muted/70">
              <Upload className="h-4 w-4 text-muted-foreground" />
              <span className="text-xs font-medium">{t('accounts.importPick')}</span>
              <span className="text-[11px] text-muted-foreground">{t('accounts.importPickHint')}</span>
              <input
                ref={inputRef}
                type="file"
                accept=".json,application/json"
                multiple
                disabled={busy}
                className="hidden"
                onChange={(e) => pick(e.target.files)}
              />
            </label>

            {oversized.length > 0 && (
              <div className="flex items-start gap-2 rounded-xl bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-400">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{t('accounts.importTooBig', {names: oversized.join('、')})}</span>
              </div>
            )}

            {picked.length > 0 && (
              <div className="space-y-1">
                {picked.map((f) => (
                  <div
                    key={f.name}
                    className="flex items-center gap-2 rounded-xl bg-muted/60 px-3 py-1.5 text-xs"
                  >
                    <FileJson className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                    <span className="min-w-0 flex-1 truncate">{f.name}</span>
                    <span className="shrink-0 tabular-nums text-[10px] text-muted-foreground">
                      {Math.max(1, Math.round(f.size / 1024))} KB
                    </span>
                  </div>
                ))}
              </div>
            )}

            {error && (
              <div className="rounded-xl bg-destructive/10 px-3 py-2 text-[11px] text-destructive">
                {error}
              </div>
            )}

            {result && (
              <div className="space-y-2">
                <div className="text-[11px] font-medium text-muted-foreground">
                  {t('accounts.importSummary', {
                    added: result.added,
                    updated: result.updated,
                    failed: result.failed,
                  })}
                </div>
                {result.files.map((f) => (
                  <div key={f.name} className="space-y-1 rounded-xl bg-muted/60 px-3 py-2">
                    <div className="flex items-center gap-2">
                      <Badge
                        variant="secondary"
                        className={
                          'shrink-0 rounded-md px-1.5 py-0 text-[10px] ' +
                          (f.ok
                            ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400'
                            : 'bg-amber-500/10 text-amber-700 dark:text-amber-400')
                        }
                      >
                        {f.ok ? t('accounts.importFileOk') : t('accounts.importFilePartial')}
                      </Badge>
                      <span className="min-w-0 flex-1 truncate text-xs font-medium">{f.name}</span>
                      <span className="shrink-0 text-[10px] tabular-nums text-muted-foreground">
                        {t('accounts.importCounts', {added: f.added, updated: f.updated})}
                      </span>
                    </div>
                    {f.accounts.map((a) => (
                      <div key={a.uid} className="pl-1 text-[11px] text-muted-foreground">
                        <CheckCircle2 className="mr-1 inline h-3 w-3 align-[-2px] text-emerald-600 dark:text-emerald-400" />
                        <span className="font-medium text-foreground">
                          {a.nickname || a.uid}
                        </span>
                        <span className="ml-1 font-mono text-[10px]">{a.uid}</span>
                        <span className="ml-1">
                          · {realmLabel(a.realm)} ·{' '}
                          {a.status === 'added'
                            ? t('accounts.importStatusAdded')
                            : t('accounts.importStatusUpdated')}
                        </span>
                        {a.warning ? (
                          <span className="ml-1 text-amber-700 dark:text-amber-400">
                            · {a.warning}
                          </span>
                        ) : null}
                      </div>
                    ))}
                    {f.error && (
                      <div className="pl-1 text-[11px] text-destructive">{f.error}</div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </DialogBody>

        <div className="flex items-center justify-end gap-2 pt-3">
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {result ? t('common.close') : t('common.cancel')}
          </Button>
          <Button className="rounded-full" onClick={run} disabled={busy || !picked.length}>
            {busy ? <Loader2 className="animate-spin" /> : <Upload />}
            {busy ? t('accounts.importRunning') : t('accounts.importRun')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
