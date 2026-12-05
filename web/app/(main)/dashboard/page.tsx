'use client';

/**
 * 仪表盘：小浣熊账号池概况 + 近 14 天调用趋势 + 积分收支（来自积分账单）。
 */

import {useEffect, useMemo, useState} from 'react';
import Link from 'next/link';
import {Users, CalendarCheck, Activity, Coins, ChevronRight, Timer} from 'lucide-react';
import {
  Area,
  AreaChart,
  Bar,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {flowSeries, flowAxis, flowTop as niceFlowTop, flowBars as toFlowBars} from '@/lib/credits-flow-chart';
import {getCreditsChartType, setCreditsChartType, type CreditsChartType} from '@/lib/display-prefs';
import {accountApi, statsApi} from '@/lib/api';
import type {Account, AccountState, CreditsFlow, StatsSummary, UsagePoint} from '@/lib/types';
import {fmtCompact, fmtNumber, fmtRemain} from '@/lib/format';
import {cn} from '@/lib/utils';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {StatCard} from '@/components/common/layout/StatCard';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {useT} from '@/lib/i18n/provider';

const EMPTY_POINTS: UsagePoint[] = [];
const EMPTY_FLOW: CreditsFlow = {
  days: 0,
  from: '',
  to: '',
  today: {income: 0, expense: 0, net: 0},
  week: {income: 0, expense: 0, net: 0},
  total: {income: 0, expense: 0, net: 0},
  daily: [],
  granularity: 'day',
};

const STATE_DOT: Record<AccountState, string> = {
  ok: 'bg-emerald-500',
  cooling: 'bg-amber-500',
  invalid: 'bg-red-500',
  expired: 'bg-red-500',
  disabled: 'bg-muted-foreground/50',
};

export default function DashboardPage() {
  const t = useT();

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    accounts: () => accountApi.list(),
    summary: () => statsApi.summary(),
    daily: () => statsApi.daily(14),
  }, []);
  useHeartbeat(reload, 30000);

  const [flowDays, setFlowDays] = useState('7');
  const [flowChart, setFlowChart] = useState<CreditsChartType>('bar');
  useEffect(() => {
    setFlowChart(getCreditsChartType());
  }, []);
  const chooseFlowChart = (v: CreditsChartType) => {
    setFlowChart(v);
    setCreditsChartType(v);
  };
  const flowState = useAsyncAll({
    flow: () => statsApi.creditsFlow(Number(flowDays) || 7),
  }, [flowDays]);
  const rawFlow = flowState.values.flow;
  const flow: CreditsFlow =
    rawFlow && rawFlow.total && Array.isArray(rawFlow.daily) ? rawFlow : EMPTY_FLOW;
  const flowFailed = 'flow' in flowState.errors;
  const hasFlow = flow.total.income > 0 || flow.total.expense > 0;
  const {points: flowPoints, byHour: flowByHour} = flowSeries(flow);
  const flowXAxis = flowAxis(flowByHour);
  const flowBars = useMemo(() => toFlowBars(flowPoints), [flowPoints]);
  const flowTop = useMemo(() => niceFlowTop(flowPoints), [flowPoints]);

  const accounts: Account[] = values.accounts?.items ?? [];
  const pool = values.accounts?.summary;
  const summary: StatsSummary | null = values.summary ?? null;
  const daily: UsagePoint[] = values.daily ?? EMPTY_POINTS;
  const accountsFailed = 'accounts' in errors;

  const chartData = daily.map((d) => ({
    day: d.day.slice(5),
    requests: d.requests,
    tokens: d.prompt_tokens + d.completion_tokens,
    failed: d.failed ?? 0,
  }));
  const todayFailed =
    (summary?.failures?.today_4xx ?? 0) + (summary?.failures?.today_5xx ?? 0);
  const weekFailed =
    (summary?.failures?.week_4xx ?? 0) + (summary?.failures?.week_5xx ?? 0);

  const header = <PageHeader title={t('dashboard.title')} description={t('xhx.dashDesc')} />;

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <DashboardSkeleton />}
      </div>
    );
  }

  const total = pool?.total ?? 0;
  const healthy = pool?.healthy ?? 0;
  const snapshot = [...accounts].sort((a, b) =>
    (b.balance?.available ?? -1) - (a.balance?.available ?? -1)).slice(0, 9);

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}
      {accountsFailed && <LoadError message={t('dashboard.accountsLoadFailed')} onRetry={reload} />}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
        <StatCard
          label={t('xhx.statTotal')}
          value={accountsFailed ? '—' : fmtNumber(total)}
          hint={accountsFailed ? undefined : t('xhx.statTotalHint', {n: healthy})}
          icon={Users}
          tone={healthy < total ? 'warning' : 'success'}
        />
        <StatCard
          label={t('xhx.statPoints')}
          value={accountsFailed ? '—' : fmtNumber(pool?.points_available ?? 0)}
          hint={accountsFailed ? undefined : t('xhx.statPointsHint', {n: fmtNumber(pool?.points_daily ?? 0)})}
          icon={Coins}
          tone="accent"
          delay={0.05}
        />
        <StatCard
          label={t('xhx.statCheckin')}
          value={accountsFailed ? '—' : `${pool?.checked_in_today ?? 0} / ${total}`}
          icon={CalendarCheck}
          tone="info"
          delay={0.1}
        />
        <StatCard
          label={t('xhx.statExpiring')}
          value={accountsFailed ? '—' : fmtNumber(pool?.expiring_soon ?? 0)}
          hint={(pool?.expiring_soon ?? 0) > 0 ? t('xhx.statExpiringHint') : t('xhx.statExpiringOk')}
          icon={Timer}
          tone={(pool?.expiring_soon ?? 0) > 0 ? 'warning' : 'neutral'}
          delay={0.15}
        />
        <StatCard
          label={t('dashboard.todayTokens')}
          value={fmtCompact(summary?.today_tokens)}
          hint={todayFailed > 0
            ? t('dashboard.todayFailed', {n: fmtNumber(todayFailed)})
            : t('xhx.todayRequests', {n: fmtNumber(summary?.today_requests)})}
          icon={Activity}
          tone={todayFailed > 0 ? 'warning' : 'info'}
          hintTone={todayFailed > 0 ? 'warning' : undefined}
          delay={0.2}
        />
      </section>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <div className="text-sm font-medium">{t('dashboard.trend14')}</div>
            <div className="text-[11px] text-muted-foreground">
              {weekFailed > 0 ? t('xhx.weekFailed', {n: fmtNumber(weekFailed)}) : null}
            </div>
          </div>
          <div className="h-[220px] w-full">
            {chartData.length ? (
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={chartData} margin={{top: 4, right: 8, bottom: 0, left: 0}}>
                  <defs>
                    <linearGradient id="gReq" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="var(--chart-1)" stopOpacity={0.35} />
                      <stop offset="100%" stopColor="var(--chart-1)" stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                  <XAxis dataKey="day" tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
                  <YAxis tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
                  <Tooltip
                    contentStyle={{
                      background: 'var(--popover)',
                      border: '1px solid var(--border)',
                      borderRadius: 12,
                      fontSize: 12,
                    }}
                  />
                  <Area
                    type="monotone"
                    dataKey="requests"
                    name={t('metric.requests')}
                    stroke="var(--chart-1)"
                    fill="url(#gReq)"
                    strokeWidth={2}
                  />
                  {/* 失败曲线单独画（虚线、不发散填充）：它来自另一份数据源，
                      与请求数不是「同一条曲线的两个部分」，不该堆叠。
                      没有失败时这条线贴着 0，不干扰读数。 */}
                  <Area
                    type="monotone"
                    dataKey="failed"
                    name={t('dashboard.failedRequests')}
                    stroke="var(--destructive)"
                    fill="none"
                    strokeWidth={1.5}
                    strokeDasharray="4 3"
                  />
                </AreaChart>
              </ResponsiveContainer>
            ) : 'daily' in errors ? null : (
              <div className="grid h-full place-items-center text-xs text-muted-foreground">{t('dashboard.noCallData')}</div>
            )}
          </div>
        </div>


        <div className="rounded-[20px] bg-muted p-4">
          <div className="mb-3 flex items-center gap-2 text-sm font-medium">
            <Users className="h-4 w-4" />
            {t('xhx.poolTitle')}
            <Button asChild variant="ghost" size="sm" className="ml-auto h-7 rounded-full text-xs">
              <Link href="/accounts">
                {t('dashboard.viewAllAccounts')}
                <ChevronRight />
              </Link>
            </Button>
          </div>
          {snapshot.length ? (
            <ul className="space-y-2">
              {snapshot.map((a) => (
                <li key={a.id} className="flex items-center gap-2 text-xs">
                  <span className={cn('h-2 w-2 shrink-0 rounded-full', STATE_DOT[a.state])}
                        title={t(`xhx.state_${a.state}`)} />
                  <span className="min-w-0 flex-1 truncate">{a.name || a.phone || a.uid.slice(-8)}</span>
                  <span className="tabular-nums text-muted-foreground">
                    {a.balance ? fmtNumber(a.balance.available ?? 0) : '—'}
                  </span>
                  <span className="w-16 text-right tabular-nums text-[11px] text-muted-foreground">
                    {a.remain_seconds == null ? '—' : fmtRemain(a.remain_seconds)}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <EmptyState
              icon={Users}
              title={t('xhx.empty')}
              description={t('xhx.emptyDesc')}
              className="flex flex-col items-center justify-center py-8 text-center"
            />
          )}
        </div>
      </section>

      <section className="rounded-[20px] bg-muted p-4" aria-busy={flowState.isRefreshing}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
          <div className="flex items-center gap-2 text-sm font-medium">
            <Coins className="h-4 w-4" />
            {t('dashboard.creditsFlowTitle')}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {/* 图形切换（issue #263）：折线看趋势走势，发散柱看收支量级差与
                净增正负——双轴折线里两条线各自缩放，「哪根更高」不代表数值高低。 */}
            <div
              className="flex items-center gap-0.5 rounded-full bg-background p-0.5"
              role="group"
              aria-label={t('dashboard.creditsFlowTitle')}
            >
              <Button
                type="button"
                size="sm"
                variant={flowChart === 'bar' ? 'secondary' : 'ghost'}
                className="h-7 rounded-full px-3 text-xs"
                aria-pressed={flowChart === 'bar'}
                onClick={() => chooseFlowChart('bar')}
              >
                {t('dashboard.chartBar')}
              </Button>
              <Button
                type="button"
                size="sm"
                variant={flowChart === 'line' ? 'secondary' : 'ghost'}
                className="h-7 rounded-full px-3 text-xs"
                aria-pressed={flowChart === 'line'}
                onClick={() => chooseFlowChart('line')}
              >
                {t('dashboard.chartLine')}
              </Button>
            </div>
            <Select value={flowDays} onValueChange={setFlowDays}>
              <SelectTrigger
                className="h-8 w-[130px] rounded-full"
                aria-label={t('dashboard.creditsFlowTitle')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="1">{t('stats.today')}</SelectItem>
                <SelectItem value="3">{t('stats.last3')}</SelectItem>
                <SelectItem value="7">{t('stats.last7')}</SelectItem>
                <SelectItem value="15">{t('stats.last15')}</SelectItem>
                <SelectItem value="30">{t('stats.last30')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>

        {flowFailed && !flowState.values.flow ? (
          // 取不到不能说「暂无收支」——那是在断言「你没有收支」，而事实是没拿到。
          <div className="grid h-[120px] place-items-center text-xs text-muted-foreground">
            {t('dashboard.creditsFlowFailed')}
          </div>
        ) : (
          <>
            {/* 三个数字都跟着上面的时段走（收入 / 支出 / 净增），不再固定写死
                「今日」「近 7 天」。 */}
            <div className="grid grid-cols-3 gap-3">
              <CreditFlowTile
                label={t('dashboard.income')}
                value={flow.total.income}
                tone="income"
                title={t('xhx.incomeTip')}
              />
              <CreditFlowTile
                label={t('dashboard.expense')}
                value={flow.total.expense}
                tone="expense"
                title={t('xhx.expenseTip')}
              />
              <CreditFlowTile
                label={t('dashboard.creditsNet')}
                value={flow.total.net}
                tone="net"
                title={t('xhx.netTip')}
              />
            </div>

            {/* 图表的左边距不能给负数：轴宽 52 减去它才是刻度的可用宽度，
                4 位数的刻度会越出图表左边缘被裁掉（issue #184 的遮挡就是这么来的）。 */}
            <div className="mt-4 h-[220px] w-full">
              {hasFlow ? (
                <ResponsiveContainer width="100%" height="100%">
                  {flowChart === 'bar' ? (
                    /* 单轴发散柱（issue #263）：收入向上、支出向下（取负）、净增
                       折线叠在中间。同一根轴，任何高度差都是真实数值差；双轴折线
                       里两轴各自缩放，「哪根线更高」不代表数值高低。 */
                    <ComposedChart data={flowBars} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
                      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                      <XAxis
                        dataKey={flowXAxis.dataKey}
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)"
                        interval={flowXAxis.interval}
                        tickFormatter={(v) => flowXAxis.format(v)}
                      />
                      {/* 刻度取绝对值：支出柱是负值，但读数不该显示成「-600」。 */}
                      <YAxis
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)" width={52}
                        allowDecimals={false} domain={[-flowTop, flowTop]}
                        tickFormatter={(v) => fmtCompact(Math.abs(Number(v)))}
                      />
                      <ReferenceLine y={0} stroke="var(--muted-foreground)" strokeWidth={1} />
                      <Tooltip
                        contentStyle={{
                          background: 'var(--popover)',
                          border: '1px solid var(--border)',
                          borderRadius: 12,
                          fontSize: 12,
                        }}
                        formatter={(value, name) => {
                          const n = Number(value);
                          const shown = name === t('dashboard.expense') ? Math.abs(n) : n;
                          return [fmtNumber(shown), String(name)] as [string, string];
                        }}
                      />
                      <Legend wrapperStyle={{fontSize: 11}} />
                      <Bar dataKey="income" name={t('dashboard.income')} fill="var(--chart-2)"
                           radius={[3, 3, 0, 0]} maxBarSize={22} minPointSize={2} />
                      <Bar dataKey="expenseDown" name={t('dashboard.expense')}
                           fill="var(--destructive)" radius={[0, 0, 3, 3]}
                           maxBarSize={22} minPointSize={2} />
                      <Line dataKey="net" name={t('dashboard.creditsNet')}
                            stroke="var(--chart-3)" strokeWidth={2} dot={false} />
                    </ComposedChart>
                  ) : (
                    /* 折线（现状，保留）：看趋势走势更连续省空间。单日时段下
                       X 轴换成小时（issue #285），否则只会剩一个孤点。 */
                    <LineChart data={flowPoints} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
                      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                      <XAxis
                        dataKey={flowXAxis.dataKey}
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)"
                        interval={flowXAxis.interval}
                        tickFormatter={(v) => flowXAxis.format(v)}
                      />
                      {/* 双 Y 轴：收入常是几千、支出常是几十。同一根轴会把支出压成
                          贴着 0 的直线，等于没画。左轴收入、右轴支出，颜色与曲线对应。 */}
                      <YAxis yAxisId="inc" tickLine={false} axisLine={false} fontSize={11}
                             stroke="var(--chart-2)" width={52} />
                      <YAxis yAxisId="exp" orientation="right" tickLine={false} axisLine={false}
                             fontSize={11} stroke="var(--destructive)" width={48} />
                      <Tooltip
                        contentStyle={{
                          background: 'var(--popover)',
                          border: '1px solid var(--border)',
                          borderRadius: 12,
                          fontSize: 12,
                        }}
                        formatter={(value, name) => {
                          const n = Number(value);
                          return [fmtNumber(n), String(name)] as [string, string];
                        }}
                      />
                      <Legend wrapperStyle={{fontSize: 11}} />
                      <Line yAxisId="inc" type="monotone" dataKey="income"
                            name={t('dashboard.income')} stroke="var(--chart-2)"
                            strokeWidth={2} dot={false} />
                      <Line yAxisId="exp" type="monotone" dataKey="expense"
                            name={t('dashboard.expense')} stroke="var(--destructive)"
                            strokeWidth={2} dot={false} />
                    </LineChart>
                  )}
                </ResponsiveContainer>
              ) : (
                <div className="grid h-full place-items-center text-xs text-muted-foreground">
                  {t('dashboard.creditsFlowEmpty')}
                </div>
              )}
            </div>
          </>
        )}
      </section>

    </div>
  );
}

/** 统计卡片的骨架。外壳与 StatCard 逐项对齐（同高、同圆角、同底色），到位时不跳 */
function StatCardSkeleton() {
  return (
    <div className="min-h-[88px] rounded-[20px] bg-muted px-3.5 py-3 sm:min-h-[96px] sm:px-4">
      <div className="flex items-start justify-between gap-2">
        <SkeletonBar className="h-2.5 w-16" />
        <SkeletonBar className="h-6 w-6 rounded-full" />
      </div>
      <SkeletonBar className="mt-3 h-6 w-20" />
      <SkeletonBar className="mt-2 h-2.5 w-24" />
    </div>
  );
}

/** 首屏骨架：结构与真实内容逐块对应，数据到位时版面不跳。 */
function DashboardSkeleton() {
  return (
    <>
      <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
        {Array.from({length: 5}, (_, i) => <StatCardSkeleton key={i} />)}
      </section>
      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
          <SkeletonBar className="mb-3 h-3.5 w-28" />
          <SkeletonBar className="h-[220px] w-full rounded-2xl" />
        </div>
        <div className="space-y-3 rounded-[20px] bg-muted p-4">
          {Array.from({length: 6}, (_, i) => <SkeletonBar key={i} className="h-3 w-full" />)}
        </div>
      </section>
      <section className="rounded-[20px] bg-muted p-4">
        <SkeletonBar className="h-[220px] w-full rounded-2xl" />
      </section>
    </>
  );
}

/**
 * 积分收支小卡片：收入（正）绿、支出红，悬停给出统计口径。
 *
 * 为什么不用顶部那个 StatCard：本块在 `bg-muted` 的 section 内部，再嵌一层
 * 同色的 bg-muted 会看不出卡片边界；这里用 `bg-background/60` 区分层次。
 */
function CreditFlowTile({label, value, tone, title}: {
  label: string;
  value: number;
  tone: 'income' | 'expense' | 'net';
  title: string;
}) {
  // 收入绿、支出红；净增按正负取色（正绿负红、零中性）。
  const color =
    tone === 'income'
      ? 'text-emerald-600 dark:text-emerald-400'
      : tone === 'expense'
        ? 'text-red-600 dark:text-red-400'
        : value > 0
          ? 'text-emerald-600 dark:text-emerald-400'
          : value < 0
            ? 'text-red-600 dark:text-red-400'
            : 'text-gray-900 dark:text-gray-100';
  // 符号把「进 / 出」直接写在数字上：收入 +、支出 −、净增按正负。
  // 金额一律取绝对值再拼符号，避免出现「−-120」这种双重负号。
  const sign = tone === 'expense' || (tone === 'net' && value < 0) ? '−' : '+';
  return (
    <div className="rounded-2xl bg-background/60 px-3 py-2.5" title={title}>
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className={'mt-1 text-lg font-semibold tabular-nums ' + color}>
        {sign}
        {fmtNumber(Math.abs(value))}
      </div>
    </div>
  );
}
