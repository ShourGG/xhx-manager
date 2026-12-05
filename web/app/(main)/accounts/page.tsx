'use client';

/**
 * 小浣熊账号池。
 *
 * 一行一个账号：状态 / 积分 / 新手任务 / 令牌有效期 / 调用情况 / 操作。
 * 令牌不会出现在这里（后端的账号视图里就没有它）。
 */

import {useMemo, useState} from 'react';
import {
  CalendarCheck, CircleCheck, Coins, Gift, Loader2, MoreHorizontal, Plus, Power, RefreshCw,
  RotateCcw, Share2, Stethoscope, Timer, Trash2, Users, Zap, StickyNote,
} from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {accountApi, errText} from '@/lib/api';
import type {Account, AccountState} from '@/lib/types';
import {fmtAgo, fmtDateTime, fmtNumber, fmtRemain} from '@/lib/format';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {StatCard} from '@/components/common/layout/StatCard';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {AddAccountDialog} from '@/components/common/accounts/AddAccountDialog';
import {InviteDialog} from '@/components/common/accounts/InviteDialog';
import {CopyButton} from '@/components/ui/copy-button';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '@/components/ui/table';

const STATE_CLASS: Record<AccountState, string> = {
  ok: 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400',
  cooling: 'bg-amber-500/10 text-amber-600 dark:text-amber-400',
  invalid: 'bg-red-500/10 text-red-600 dark:text-red-400',
  expired: 'bg-red-500/10 text-red-600 dark:text-red-400',
  disabled: 'bg-muted-foreground/10 text-muted-foreground',
};

const TASK_KEYS = ['register_pack', 'desktop_login', 'mobile_login'] as const;

export default function AccountsPage() {
  const t = useT();
  const {isAdmin} = useAuth();
  const [addOpen, setAddOpen] = useState(false);
  const [batchBusy, setBatchBusy] = useState<string | null>(null);
  const [rowBusy, setRowBusy] = useState<Record<number, string>>({});

  const {values, isInitialLoading, isInitialFailed, isRefreshing, reload} =
    useAsyncAll({data: () => accountApi.list()}, []);
  useHeartbeat(reload, 30000);

  const items: Account[] = useMemo(() => values.data?.items ?? [], [values.data]);
  const summary = values.data?.summary;
  const lastRun = values.data?.last_run;

  const sorted = useMemo(() => {
    const order: Record<AccountState, number> = {ok: 0, cooling: 1, invalid: 2, expired: 3, disabled: 4};
    return [...items].sort((a, b) => (order[a.state] - order[b.state]) || a.id - b.id);
  }, [items]);

  async function rowAction(acct: Account, key: string, fn: () => Promise<unknown>, okText?: string) {
    setRowBusy((m) => ({...m, [acct.id]: key}));
    try {
      const r = await fn() as {ok?: boolean; message?: string} | undefined;
      if (r && r.ok === false) notify.err(r.message || t('common.failure'));
      else if (okText) notify.ok(okText);
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRowBusy((m) => {
        const next = {...m};
        delete next[acct.id];
        return next;
      });
    }
  }

  async function batch(key: string, fn: () => Promise<{ok: number; total: number}>) {
    setBatchBusy(key);
    try {
      const r = await fn();
      notify.ok(t('xhx.msgBatch', {ok: r.ok, total: r.total}));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBatchBusy(null);
    }
  }

  const header = (
    <>
    <PageHeader
      title={t('xhx.accountsTitle')}
      description={t('xhx.accountsDesc')}
      actions={isAdmin ? (
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" className="rounded-full" disabled={!!batchBusy || !items.length}
            onClick={() => batch('checkin', accountApi.checkinAll)}>
            {batchBusy === 'checkin' ? <Loader2 className="animate-spin" /> : <CalendarCheck />}
            {t('xhx.checkinAll')}
          </Button>
          <Button variant="outline" className="rounded-full" disabled={!!batchBusy || !items.length}
            onClick={() => batch('refresh', accountApi.refreshAll)}>
            {batchBusy === 'refresh' ? <Loader2 className="animate-spin" /> : <RefreshCw />}
            {t('xhx.refreshAll')}
          </Button>
          <Button className="rounded-full" onClick={() => setAddOpen(true)}>
            <Plus />
            {t('xhx.add')}
          </Button>
        </div>
      ) : null}
    />
    <PageSectionTabs />
    </>
  );

  const dialog = (
    <AddAccountDialog open={addOpen} onOpenChange={setAddOpen} onSuccess={() => reload()} />
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <AccountsSkeleton />}
        {dialog}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4 md:gap-4">
        <StatCard
          label={t('xhx.statTotal')}
          value={fmtNumber(summary?.total ?? 0)}
          hint={t('xhx.statTotalHint', {n: summary?.healthy ?? 0})}
          icon={Users}
          tone={(summary?.healthy ?? 0) < (summary?.total ?? 0) ? 'warning' : 'success'}
        />
        <StatCard
          label={t('xhx.statPoints')}
          value={fmtNumber(summary?.points_available ?? 0)}
          hint={t('xhx.statPointsHint', {n: fmtNumber(summary?.points_daily ?? 0)})}
          icon={Coins}
          tone="accent"
          delay={0.05}
        />
        <StatCard
          label={t('xhx.statCheckin')}
          value={`${summary?.checked_in_today ?? 0} / ${summary?.total ?? 0}`}
          hint={lastRun?.at ? t('xhx.lastRun', {time: fmtAgo(lastRun.at)}) : t('xhx.lastRunNever')}
          icon={CalendarCheck}
          tone="info"
          delay={0.1}
        />
        <StatCard
          label={t('xhx.statExpiring')}
          value={fmtNumber(summary?.expiring_soon ?? 0)}
          hint={(summary?.expiring_soon ?? 0) > 0 ? t('xhx.statExpiringHint') : t('xhx.statExpiringOk')}
          icon={Timer}
          tone={(summary?.expiring_soon ?? 0) > 0 ? 'warning' : 'neutral'}
          delay={0.15}
        />
      </section>

      <section className="overflow-hidden rounded-[20px] bg-muted">
        {!sorted.length ? (
          <EmptyState
            icon={Users}
            title={t('xhx.empty')}
            description={t('xhx.emptyDesc')}
            className="flex flex-col items-center justify-center py-14 text-center"
          >
            {isAdmin && (
              <Button className="mt-4 rounded-full" onClick={() => setAddOpen(true)}>
                <Plus />
                {t('xhx.add')}
              </Button>
            )}
          </EmptyState>
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-4 text-[11px]">{t('xhx.colAccount')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colState')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colPoints')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colTasks')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colInvite')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colExpiry')}</TableHead>
                  <TableHead className="text-[11px]">{t('xhx.colUsage')}</TableHead>
                  {isAdmin && <TableHead className="pr-4 text-right text-[11px]">{t('xhx.colActions')}</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {sorted.map((a) => (
                  <AccountRow
                    key={a.id}
                    acct={a}
                    busy={rowBusy[a.id]}
                    isAdmin={isAdmin}
                    onAction={(key, fn, okText) => rowAction(a, key, fn, okText)}
                  />
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      {dialog}
    </div>
  );
}

function AccountRow({acct, busy, isAdmin, onAction}: {
  acct: Account;
  busy?: string;
  isAdmin: boolean;
  onAction: (key: string, fn: () => Promise<unknown>, okText?: string) => void;
}) {
  const t = useT();
  const [note, setNote] = useState(acct.note);
  const [inviteOpen, setInviteOpen] = useState(false);
  const label = acct.name || acct.phone || acct.uid.slice(-8);
  const inv = acct.invite;
  const remain = acct.remain_seconds;
  const bal = acct.balance;
  const tasks = new Map(acct.tasks.map((x) => [x.key, x.status]));

  return (
    <TableRow className="border-b border-border/40 align-top">
      <TableCell className="pl-4">
        <div className="text-sm font-medium">{label}</div>
        <div className="text-[11px] text-muted-foreground">
          {acct.phone && <span className="mr-2">{acct.phone}</span>}
          <span className="font-mono">{acct.uid.slice(-8)}</span>
        </div>
        {acct.note && <div className="mt-0.5 text-[11px] text-muted-foreground">{acct.note}</div>}
      </TableCell>
      <TableCell>
        <span className={cn('inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium', STATE_CLASS[acct.state])}>
          {t(`xhx.state_${acct.state}`)}
        </span>
        {acct.state === 'cooling' && (
          <div className="mt-1 text-[11px] text-muted-foreground">
            {t('xhx.cooldownUntil', {time: fmtDateTime(acct.cooldown_until)})}
          </div>
        )}
        {acct.last_error && acct.state !== 'ok' && (
          <div className="mt-1 max-w-[220px] truncate text-[11px] text-red-500" title={acct.last_error}>
            {acct.last_error}
          </div>
        )}
        <div className="mt-1 text-[11px] text-muted-foreground">
          {acct.checked_in_today ? t('xhx.checkedIn') : t('xhx.notCheckedIn')}
        </div>
      </TableCell>
      <TableCell>
        {bal ? (
          <>
            <div className="text-sm font-semibold tabular-nums">{fmtNumber(bal.available ?? 0)}</div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {t('xhx.pointsBreakdown', {daily: fmtNumber(bal.daily ?? 0), reward: fmtNumber(bal.reward ?? 0)})}
            </div>
            {acct.balance_at && (
              <div className="text-[11px] text-muted-foreground">{t('xhx.updatedAgo', {time: fmtAgo(acct.balance_at)})}</div>
            )}
          </>
        ) : (
          <span className="text-[11px] text-muted-foreground">{t('xhx.notFetched')}</span>
        )}
      </TableCell>
      <TableCell>
        <div className="flex flex-wrap gap-1">
          {TASK_KEYS.map((k) => {
            const done = tasks.get(k) === 'completed';
            return (
              <Badge key={k} variant={done ? 'secondary' : 'outline'}
                className={cn('rounded-full text-[10px]', !done && 'text-muted-foreground')}
                title={done ? t('xhx.taskDone') : t('xhx.taskTodo')}>
                {done && <CircleCheck />}
                {t(`xhx.task_${k}`)}
              </Badge>
            );
          })}
        </div>
      </TableCell>
      <TableCell className="text-xs">
        {inv ? (
          <>
            <div className="flex items-center gap-0.5">
              <button type="button" onClick={() => setInviteOpen(true)} title={`${t('xhx.inviteOpen')} · ${inv.code}`}
                className="rounded font-mono text-xs font-medium underline-offset-2 hover:underline">
                {inv.code.length > 10 ? `${inv.code.slice(0, 8)}…` : inv.code}
              </button>
              <CopyButton value={inv.code} title={t('xhx.inviteCopyCode')} label={t('xhx.inviteCopyCode')}
                className="h-6 w-6 min-h-6 min-w-6" />
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {t('xhx.inviteStats', {n: fmtNumber(inv.invited), m: fmtNumber(inv.remaining)})}
            </div>
            {inv.granted > 0 && (
              <div className="text-[11px] text-emerald-600 tabular-nums dark:text-emerald-400">
                {t('xhx.inviteGrantedShort', {n: fmtNumber(inv.granted)})}
              </div>
            )}
          </>
        ) : (
          <span className="text-[11px] text-muted-foreground" title={t('xhx.inviteNone')}>—</span>
        )}
        <InviteDialog acct={acct} open={inviteOpen} onOpenChange={setInviteOpen} />
      </TableCell>
      <TableCell className="text-xs tabular-nums">
        {remain == null ? '—' : (
          <span className={cn(remain < 3 * 86400 && 'text-amber-600 dark:text-amber-400', remain <= 0 && 'text-red-500')}>
            {fmtRemain(remain)}
          </span>
        )}
        {acct.exp && <div className="text-[11px] text-muted-foreground">{fmtDateTime(acct.exp)}</div>}
      </TableCell>
      <TableCell className="text-xs">
        <div className="tabular-nums">{t('xhx.requests', {n: fmtNumber(acct.requests)})}</div>
        <div className="text-[11px] text-muted-foreground">
          {acct.last_used_at ? t('xhx.lastUsed', {time: fmtAgo(acct.last_used_at)}) : t('xhx.neverUsed')}
        </div>
        {acct.in_flight > 0 && (
          <div className="text-[11px] text-emerald-600 dark:text-emerald-400">{t('xhx.inFlight', {n: acct.in_flight})}</div>
        )}
      </TableCell>
      {isAdmin && (
        <TableCell className="pr-4 text-right">
          <div className="flex justify-end gap-1">
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('xhx.actCheckin')}
              disabled={!!busy || !acct.enabled}
              onClick={() => onAction('checkin', () => accountApi.checkin(acct.id), t('xhx.msgCheckinOk'))}>
              {busy === 'checkin' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CalendarCheck className="h-3.5 w-3.5" />}
            </Button>
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('xhx.actRefresh')}
              disabled={!!busy}
              onClick={() => onAction('refresh', () => accountApi.refresh(acct.id), t('xhx.msgRefreshOk'))}>
              {busy === 'refresh' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            </Button>
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('xhx.actTest')}
              disabled={!!busy}
              onClick={() => onAction('test', async () => {
                const r = await accountApi.test(acct.id);
                if (r.ok) notify.ok(t('xhx.msgTestOk', {ms: r.latency_ms ?? 0}));
                return r;
              })}>
              {busy === 'test' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Stethoscope className="h-3.5 w-3.5" />}
            </Button>
            <Popover>
              <PopoverTrigger asChild>
                <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('xhx.more')} disabled={!!busy}>
                  <MoreHorizontal className="h-3.5 w-3.5" />
                </Button>
              </PopoverTrigger>
              <PopoverContent align="end" className="w-64 space-y-1 p-2">
                <MenuButton icon={Power}
                  onClick={() => onAction('toggle', () => accountApi.update(acct.id, {enabled: !acct.enabled}), t('xhx.msgSaved'))}>
                  {acct.enabled ? t('xhx.actDisable') : t('xhx.actEnable')}
                </MenuButton>
                {(acct.state === 'invalid' || acct.state === 'cooling') && (
                  <MenuButton icon={RotateCcw}
                    onClick={() => onAction('reset', () => accountApi.reset(acct.id), t('xhx.msgSaved'))}>
                    {t('xhx.actReset')}
                  </MenuButton>
                )}
                <MenuButton icon={Share2} onClick={() => setInviteOpen(true)}>
                  {t('xhx.inviteOpen')}
                </MenuButton>
                <ConfirmDialog
                  title={t('xhx.claimTitle')}
                  description={t('xhx.claimDesc')}
                  confirmText={t('xhx.actClaim')}
                  onConfirm={() => onAction('claim', async () => {
                    const r = await accountApi.claimFirstLogin(acct.id);
                    if (r.ok === false) return r;
                    const sm = r.summary;
                    notify.ok(
                      t('xhx.msgClaimOk', {n: r.granted_points ?? 0}),
                      sm ? t('xhx.msgClaimSummary', {
                        available: fmtNumber(sm.available ?? 0),
                        reward: fmtNumber(sm.reward ?? 0),
                        daily: fmtNumber(sm.daily ?? 0),
                        tasks: sm.full_house ? t('xhx.claimFullHouse') : t('xhx.claimNotFull'),
                      }) : undefined,
                    );
                    return r;
                  })}
                  trigger={<MenuButton icon={Gift}>{t('xhx.actClaim')}</MenuButton>}
                />
                <ConfirmDialog
                  title={t('xhx.renewTitle')}
                  description={t('xhx.renewDesc')}
                  confirmText={t('xhx.actRenew')}
                  onConfirm={() => onAction('renew', () => accountApi.renew(acct.id), t('xhx.msgRenewOk'))}
                  trigger={<MenuButton icon={Zap}>{t('xhx.actRenew')}</MenuButton>}
                />
                <ConfirmDialog
                  title={t('xhx.noteTitle')}
                  content={<Input value={note} onChange={(e) => setNote(e.target.value)} maxLength={200}
                    placeholder={t('xhx.notePlaceholder')} />}
                  confirmText={t('common.save')}
                  onOpenChange={(o) => { if (o) setNote(acct.note); }}
                  onConfirm={() => onAction('note', () => accountApi.update(acct.id, {note}), t('xhx.msgSaved'))}
                  trigger={<MenuButton icon={StickyNote}>{t('xhx.actNote')}</MenuButton>}
                />
                <ConfirmDialog
                  title={t('xhx.deleteTitle', {name: acct.name || acct.uid.slice(-8)})}
                  description={t('xhx.deleteDesc')}
                  confirmText={t('common.delete')}
                  destructive
                  onConfirm={() => onAction('delete', () => accountApi.remove(acct.id), t('xhx.msgDeleted'))}
                  trigger={<MenuButton icon={Trash2} danger>{t('common.delete')}</MenuButton>}
                />
              </PopoverContent>
            </Popover>
          </div>
        </TableCell>
      )}
    </TableRow>
  );
}

function MenuButton({icon: Icon, children, onClick, danger}: {
  icon: typeof Power;
  children: React.ReactNode;
  onClick?: () => void;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors hover:bg-muted',
        danger && 'text-red-500 hover:text-red-600',
      )}
    >
      <Icon className="h-3.5 w-3.5 shrink-0" />
      {children}
    </button>
  );
}

function AccountsSkeleton() {
  return (
    <>
      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4 md:gap-4">
        {Array.from({length: 4}, (_, i) => (
          <div key={i} className="min-h-[88px] rounded-[20px] bg-muted px-4 py-3">
            <SkeletonBar className="h-2.5 w-16" />
            <SkeletonBar className="mt-3 h-6 w-20" />
            <SkeletonBar className="mt-2 h-2.5 w-24" />
          </div>
        ))}
      </section>
      <section className="space-y-3 rounded-[20px] bg-muted p-4">
        {Array.from({length: 5}, (_, i) => <SkeletonBar key={i} className="h-10 w-full rounded-xl" />)}
      </section>
    </>
  );
}
