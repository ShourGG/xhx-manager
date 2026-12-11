'use client';

import {useCallback, useEffect, useState} from 'react';
import Link from 'next/link';
import {ArrowUpRight, CheckCircle2, GitBranch, RefreshCw, Sparkles} from 'lucide-react';

import {systemApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import type {VersionCheckInfo} from '@/lib/types';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {cn} from '@/lib/utils';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {CopyButton} from '@/components/ui/copy-button';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';

const CHECK_INTERVAL_MS = 15 * 60 * 1000;
const UPGRADE_CMD = 'git pull && docker compose up -d --build';

function useVersionStatus() {
  const [info, setInfo] = useState<VersionCheckInfo | null>(null);
  const [checking, setChecking] = useState(false);

  const load = useCallback(async (force = false) => {
    if (force) setChecking(true);
    try {
      const data = await systemApi.versionCheck(force);
      setInfo(data);
    } catch {
      /* 网络或未登录时不打扰主界面 */
    } finally {
      if (force) setChecking(false);
    }
  }, []);

  useEffect(() => {
    load(false);
  }, [load]);

  useHeartbeat(() => {
    load(false);
  }, CHECK_INTERVAL_MS);

  return {info, checking, refresh: () => load(true)};
}

/**
 * 页面右上角全局版本胶囊：
 *  · 无更新时保持静默中性态，仅显示当前版本号（如 v1.2.11）；
 *  · GitHub 有新版本标签或 main 分支有新合并提交时，高亮提示并可点开查看详情与升级命令。
 */
export function VersionBadge({className}: {className?: string}) {
  const t = useT();
  const {info, checking, refresh} = useVersionStatus();

  const curVer = info?.current_version ? `v${info.current_version.replace(/^v/i, '')}` : 'v1.2.11';
  const hasUpdate = Boolean(info?.has_update);
  const isVersionBump = info?.update_kind === 'version';
  const targetVer = info?.latest_version ? `v${info.latest_version.replace(/^v/i, '')}` : '';

  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-slot="version-badge"
          aria-label={hasUpdate ? t('updatePanel.newVersionAvailable') : `${t('updatePanel.currentVersion')} ${curVer}`}
          className={cn(
            'inline-flex h-6 items-center gap-1.5 rounded-full border px-2.5 text-[11px] font-medium tabular-nums transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring/40',
            hasUpdate
              ? 'border-amber-500/40 bg-amber-500/10 text-amber-700 hover:bg-amber-500/15 dark:border-amber-400/35 dark:bg-amber-400/10 dark:text-amber-300 dark:hover:bg-amber-400/15'
              : 'border-border/60 bg-muted/60 text-muted-foreground hover:bg-muted hover:text-foreground',
            className,
          )}
        >
          {hasUpdate ? (
            <>
              <span className="size-1.5 shrink-0 rounded-full bg-amber-500 dark:bg-amber-400" />
              <span>
                {isVersionBump && targetVer && targetVer !== curVer
                  ? `${curVer} → ${targetVer}`
                  : `${curVer} · ${t('xhx.newCommitBadge')}`}
              </span>
            </>
          ) : (
            <>
              <GitBranch className="h-3 w-3 shrink-0 opacity-70" />
              <span>{curVer}</span>
            </>
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" sideOffset={8} className="w-80 rounded-2xl border-border/70 p-3.5 shadow-lg">
        <VersionDetailsContent info={info} checking={checking} onRefresh={refresh} />
      </PopoverContent>
    </Popover>
  );
}

/**
 * 「设置 → 关于」页内的版本与 GitHub 同步状态卡片。
 */
export function VersionStatusCard() {
  const {info, checking, refresh} = useVersionStatus();
  return (
    <div className="rounded-[20px] bg-muted p-5">
      <VersionDetailsContent info={info} checking={checking} onRefresh={refresh} expanded />
    </div>
  );
}

function VersionDetailsContent({
  info,
  checking,
  onRefresh,
  expanded = false,
}: {
  info: VersionCheckInfo | null;
  checking: boolean;
  onRefresh: () => void;
  expanded?: boolean;
}) {
  const t = useT();
  const curVer = info?.current_version ? `v${info.current_version.replace(/^v/i, '')}` : 'v1.2.11';
  const latestVer = info?.latest_version ? `v${info.latest_version.replace(/^v/i, '')}` : curVer;
  const hasUpdate = Boolean(info?.has_update);
  const repoUrl = info?.repo_url || 'https://github.com/ShourGG/xhx-manager';
  const targetUrl = (hasUpdate ? info?.release_url : repoUrl) || repoUrl;

  return (
    <div className="space-y-3 text-xs">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-medium text-foreground">
          {hasUpdate ? (
            <Sparkles className="h-3.5 w-3.5 text-amber-500" />
          ) : (
            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
          )}
          <span className={expanded ? 'text-sm' : 'text-xs'}>
            {hasUpdate ? t('updatePanel.newVersionAvailable') : t('updatePanel.upToDate')}
          </span>
        </div>
        <Badge
          variant="secondary"
          className={cn(
            'h-5 rounded-full px-2 text-[10px] tabular-nums',
            hasUpdate && 'bg-amber-500/15 text-amber-700 dark:text-amber-300',
          )}
        >
          {info?.update_kind === 'commit' ? t('xhx.newCommitBadge') : latestVer}
        </Badge>
      </div>

      <div className="grid grid-cols-2 gap-2 rounded-xl bg-background/70 p-2.5">
        <div className="min-w-0 space-y-0.5">
          <div className="text-[10px] text-muted-foreground">{t('updatePanel.currentVersion')}</div>
          <div className="truncate font-mono text-xs font-semibold text-foreground">
            {curVer}
            {info?.current_commit ? (
              <span className="ml-1 font-normal text-muted-foreground">({info.current_commit})</span>
            ) : null}
          </div>
        </div>
        <div className="min-w-0 space-y-0.5">
          <div className="text-[10px] text-muted-foreground">{t('xhx.githubLatest')}</div>
          <div className="truncate font-mono text-xs font-semibold text-foreground">
            {info?.checked ? (
              <>
                {latestVer}
                {info.latest_commit ? (
                  <span className="ml-1 font-normal text-muted-foreground">({info.latest_commit})</span>
                ) : null}
              </>
            ) : (
              '—'
            )}
          </div>
        </div>
      </div>

      {info?.commit_message ? (
        <div className="truncate text-[11px] text-muted-foreground" title={info.commit_message}>
          {t('updatePanel.latestCommit', {subject: info.commit_message})}
        </div>
      ) : null}

      {info && !info.checked && info.error ? (
        <div className="text-[11px] text-muted-foreground">{t('updatePanel.checkFailed')}</div>
      ) : null}

      {(hasUpdate || expanded) && (
        <div className="space-y-1">
          <div className="text-[10px] text-muted-foreground">{t('xhx.upgradeCmdHint')}</div>
          <div className="flex items-center justify-between gap-1.5 rounded-xl bg-background/70 px-2.5 py-1.5">
            <code className="min-w-0 truncate font-mono text-[11px] text-foreground">{UPGRADE_CMD}</code>
            <CopyButton value={UPGRADE_CMD} className="h-6 w-6" />
          </div>
        </div>
      )}

      <div className="flex items-center justify-between gap-2 pt-0.5">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={checking}
          onClick={onRefresh}
          className="h-7 rounded-full px-2.5 text-[11px]"
        >
          <RefreshCw className={cn('h-3 w-3', checking && 'animate-spin')} />
          {t('updatePanel.checkUpdate')}
        </Button>
        <Button asChild variant="ghost" size="sm" className="h-7 rounded-full px-2.5 text-[11px]">
          <Link href={targetUrl} target="_blank" rel="noopener noreferrer">
            {t('xhx.viewOnGithub')}
            <ArrowUpRight className="h-3 w-3" />
          </Link>
        </Button>
      </div>
    </div>
  );
}
