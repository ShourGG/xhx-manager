'use client';

/**
 * 任务记录（「账号」节的第二页）：每日签到 / 首登奖励的执行记录 + 定时巡检状态。
 *
 * 定时任务的开关在「设置 → 小浣熊」，这里只展示结果并提供「立即巡检」。
 */

import {useState} from 'react';
import Link from 'next/link';
import {CalendarCheck, Eraser, Loader2, Play, ScrollText, Settings2} from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {accountApi, errText} from '@/lib/api';
import type {CheckinLogPage} from '@/lib/types';
import {fmtAgo, fmtDateTimeMarked} from '@/lib/format';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '@/components/ui/table';

const PAGE_SIZE = 50;

export default function TasksPage() {
  const t = useT();
  const {isAdmin} = useAuth();
  const [offset, setOffset] = useState(0);
  const [running, setRunning] = useState(false);

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    logs: () => accountApi.checkinLogs(PAGE_SIZE, offset),
    settings: () => accountApi.settings(),
    accounts: () => accountApi.list(),
  }, [offset]);
  useHeartbeat(reload, 30000);

  const page: CheckinLogPage | undefined = values.logs;
  /** 记录没取到（其余两份取到了）：不能把它说成「暂无记录」，也不显示「共 0 条」 */
  const logsFailed = 'logs' in errors && !page;
  const settings = values.settings;
  const lastRun = values.accounts?.last_run;

  async function runNow() {
    setRunning(true);
    try {
      const r = await accountApi.runTasks();
      notify.ok(t('xhx.runDone', {checkin: r.checkin, refreshed: r.refreshed}));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRunning(false);
    }
  }

  const header = (
    <>
      <PageHeader
        title={t('xhx.tasksPageTitle')}
        description={t('xhx.tasksPageDesc')}
        actions={isAdmin ? (
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" className="rounded-full" disabled={running} onClick={runNow}>
              {running ? <Loader2 className="animate-spin" /> : <Play />}
              {t('xhx.runTasks')}
            </Button>
            <ConfirmDialog
              title={t('xhx.clearLogsTitle')}
              description={t('xhx.clearLogsDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                try {
                  await accountApi.clearCheckinLogs();
                  notify.ok(t('xhx.msgSaved'));
                  setOffset(0);
                  await reload();
                } catch (e) {
                  notify.err(errText(e));
                }
              }}
              trigger={
                <Button variant="ghost" className="rounded-full">
                  <Eraser />
                  {t('common.clear')}
                </Button>
              }
            />
          </div>
        ) : null}
      />
      <PageSectionTabs />
    </>
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : (
          <SkeletonBar className="h-64 w-full rounded-[20px]" />
        )}
      </div>
    );
  }

  const switches = settings ? [
    {on: settings.auto_checkin, label: t('xhx.autoCheckin')},
    {on: settings.auto_refresh, label: t('xhx.autoRefresh')},
    {on: settings.auto_renew, label: t('xhx.autoRenew')},
  ] : [];

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      <section className="rounded-[20px] bg-muted p-4">
        <div className="mb-2 flex flex-wrap items-center gap-2 text-sm font-medium">
          <CalendarCheck className="h-4 w-4" />
          {t('xhx.tasksTitle')}
          <Button asChild variant="ghost" size="sm" className="ml-auto h-7 rounded-full text-xs">
            <Link href="/settings/upstream">
              <Settings2 />
              {t('nav.settings')}
            </Link>
          </Button>
        </div>
        <div className="flex flex-wrap gap-2">
          {switches.map((s) => (
            <span key={s.label}
              className={cn('rounded-full px-2.5 py-1 text-[11px]',
                s.on ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400' : 'bg-background/60 text-muted-foreground')}>
              {s.label}：{s.on ? t('xhx.on') : t('xhx.off')}
            </span>
          ))}
        </div>
        <p className="mt-2 text-[11px] text-muted-foreground">
          {lastRun?.at
            ? t('xhx.lastRunDetail', {
                time: fmtAgo(lastRun.at),
                checkin: lastRun.result?.checkin ?? 0,
                refreshed: lastRun.result?.refreshed ?? 0,
              })
            : t('xhx.lastRunNever')}
        </p>
      </section>

      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex items-center gap-2 px-4 pt-4 text-sm font-medium">
          <ScrollText className="h-4 w-4" />
          {t('xhx.checkinLogs')}
          {!logsFailed && (
            <span className="ml-auto text-[11px] font-normal text-muted-foreground">
              {t('xhx.totalRows', {n: page?.total ?? 0})}
            </span>
          )}
        </div>
        {logsFailed ? (
          <div className="p-4"><LoadError onRetry={reload} /></div>
        ) : !page?.items.length ? (
          <EmptyState
            icon={ScrollText}
            title={t('xhx.checkinLogsEmpty')}
            className="flex flex-col items-center justify-center py-12 text-center"
          />
        ) : (
          <div className="mt-2 overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-4 text-[11px]">{t('xhx.logTime')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colAccount')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.logKind')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.logSource')}</TableHead>
                  <TableHead className="pr-4 text-[11px]">{t('xhx.logResult')}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {page.items.map((r) => (
                  <TableRow key={r.id} className="border-b border-border/40">
                    <TableCell className="pl-4 text-xs tabular-nums">{fmtDateTimeMarked(r.ts)}</TableCell>
                    <TableCell className="text-xs">{r.nickname || r.uid}</TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {r.kind === 'grant' ? t('xhx.logKindGrant') : t('xhx.logKindCheckin')}
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {r.source === 'auto' ? t('xhx.logSourceAuto') : t('xhx.logSourceManual')}
                    </TableCell>
                    <TableCell className={cn('pr-4 text-xs', r.success ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-500')}>
                      {r.message || (r.success ? t('common.success') : t('common.failure'))}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
        {(page?.total ?? 0) > PAGE_SIZE && (
          <div className="flex justify-end gap-2 p-3">
            <Button variant="ghost" size="sm" className="rounded-full" disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
              {t('common.previousPage')}
            </Button>
            <Button variant="ghost" size="sm" className="rounded-full"
              disabled={offset + PAGE_SIZE >= (page?.total ?? 0)}
              onClick={() => setOffset(offset + PAGE_SIZE)}>
              {t('common.nextPage')}
            </Button>
          </div>
        )}
      </section>
    </div>
  );
}
