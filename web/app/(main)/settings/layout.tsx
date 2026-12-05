'use client';

import {useCallback, useEffect, useState} from 'react';
import {
  Settings as SettingsIcon,
  RefreshCw,
  Plus,
  Trash2,
  Users,
  Server,
  Shuffle,
  Info,
  Database,
  KeyRound,
  Route,
  ShieldCheck,
} from 'lucide-react';
import {usePathname} from 'next/navigation';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {accountApi, settingsApi, upstreamApi, errText} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {UpstreamEndpoints} from '@/components/settings/UpstreamEndpoints';
import {
  DEFAULT_SETTINGS_TAB,
  SETTINGS_TABS,
  SETTINGS_TAB_LABEL_KEYS,
  settingsTabFromPath,
  settingsTabHref,
  type SettingsTab,
} from '@/lib/settings-tabs';
import type {AccountSettings, ModelInfo, UserItem} from '@/lib/types';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {SectionTabs, type SectionTabItem} from '@/components/common/layout/SectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {ResetPasswordDialog} from '@/components/common/settings/ResetPasswordDialog';
import {useAuth} from '@/lib/auth-context';
import {PgSyncPanel} from '@/components/common/settings/PgSyncPanel';
import {DatabaseMaintenancePanel} from '@/components/common/settings/DatabaseMaintenancePanel';
import {GatewayCorsPanel} from '@/components/common/settings/GatewayCorsPanel';
import {ProxyPanel} from '@/components/common/settings/ProxyPanel';
import {TokensPanel} from '@/components/common/settings/TokensPanel';
import {PricingPanel} from '@/components/common/settings/PricingPanel';
import {XhxSettingsPanel} from '@/components/common/settings/XhxSettingsPanel';
import {VersionStatusCard} from '@/components/common/layout/VersionBadge';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
// 只留 Tabs / TabsContent：导航那一行是 SectionTabs（每项是一条真实路由）
import {Tabs, TabsContent} from '@/components/ui/tabs';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

/**
 * 设置页外壳。
 *
 * 当前 Tab 只由**路径**决定（`/settings/<tab>`）；各个子路由的 page 不渲染内容，
 * 全部数据在这里一次取好——切 Tab 不重新取数、表单编辑不会被冲掉。
 */
export default function SettingsLayout({children}: {children: React.ReactNode}) {
  const {t} = useI18n();
  const {isAdmin} = useAuth();
  const tab: SettingsTab = settingsTabFromPath(usePathname()) ?? DEFAULT_SETTINGS_TAB;

  const TAB_META: Record<SettingsTab, {icon: React.ReactNode}> = {
    upstream: {icon: <Server className="h-3.5 w-3.5" />},
    proxy: {icon: <Route className="h-3.5 w-3.5" />},
    models: {icon: <Shuffle className="h-3.5 w-3.5" />},
    users: {icon: <Users className="h-3.5 w-3.5" />},
    tokens: {icon: <KeyRound className="h-3.5 w-3.5" />},
    system: {icon: <ShieldCheck className="h-3.5 w-3.5" />},
    backup: {icon: <Database className="h-3.5 w-3.5" />},
    about: {icon: <Info className="h-3.5 w-3.5" />},
  };
  const tabItems: SectionTabItem[] = SETTINGS_TABS.map((name) => ({
    href: settingsTabHref(name),
    label: t(SETTINGS_TAB_LABEL_KEYS[name]),
    icon: TAB_META[name].icon,
  }));

  /**
   * 主数据是 `xhx`（小浣熊转发与定时任务设置）——它没到就不渲染 Tab 区；
   * `modelMap` / `users` 是配件，各自独立成败。
   */
  const {values, errors, isRefreshing, reload} = useAsyncAll({
    xhx: () => accountApi.settings(),
    modelMap: () => settingsApi.modelMap(),
    users: () => settingsApi.users(),
  }, []);

  /** 主数据：小浣熊转发与定时任务设置。null = 还没取到（加载中或失败） */
  const cfg: AccountSettings | null = values.xhx ?? null;
  const users: UserItem[] = values.users ?? [];
  const usersFailed = 'users' in errors;
  /** 模型映射的乐观值：保存成功后、刷新落地前先显示新值 */
  const [optimisticMap, setOptimisticMap] = useState<Record<string, string> | null>(null);
  const modelMap: Record<string, string> = optimisticMap ?? values.modelMap ?? {};

  const [models, setModels] = useState<ModelInfo[]>([]);
  const loadModels = useCallback(async () => {
    try {
      const res = await upstreamApi.models();
      setModels(res.models || []);
    } catch {
      setModels([]);
    }
  }, []);
  useEffect(() => {
    loadModels();
  }, [loadModels]);

  const [mapAlias, setMapAlias] = useState('');
  const [mapTarget, setMapTarget] = useState('');
  const [newUser, setNewUser] = useState({username: '', password: '', role: 'viewer'});
  const [busy, setBusy] = useState(false);

  async function saveModelMap(next: Record<string, string>) {
    setOptimisticMap(next);
    try {
      await settingsApi.saveModelMap(next);
      notify.ok(t('settings.modelMapSaved'));
      if (await reload()) setOptimisticMap(null);
    } catch (e) {
      setOptimisticMap(null);
      notify.err(errText(e));
    }
  }

  const header = (
    <PageHeader
      title={t('settings.title')}
      description={t('xhx.settingsDesc')}
      actions={
        <Button
          variant="outline"
          size="sm"
          className="rounded-full"
          title={t('settings.reloadTitle')}
          onClick={() => {
            reload();
            loadModels();
          }}
        >
          <RefreshCw />
          {t('settings.reload')}
        </Button>
      }
    />
  );

  if (!cfg) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {'xhx' in errors ? <LoadError variant="page" onRetry={reload} /> : <SettingsSkeleton />}
        {/* children 在这个分支里也要渲染：`/settings` 的重定向挂在子路由的 page 上 */}
        {children}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      <Tabs value={tab}>
        <div className="-mx-1 overflow-x-auto px-1 pb-1">
          <SectionTabs items={tabItems} active={settingsTabHref(tab)} />
        </div>

        {/* ═══ 小浣熊：转发策略 / 定时任务 / 额外上游 ═══ */}
        <TabsContent value="upstream" className="mt-3 space-y-4">
          <XhxSettingsPanel settings={cfg} onSaved={reload} />
          <UpstreamEndpoints />
        </TabsContent>

        {/* ═══ 模型映射 ═══ */}
        <TabsContent value="models" className="mt-4 space-y-4">
          {/* 计费价目（issue #380）挂在「模型管理」下面：它回答的是同一件事的
              下半句——「这些模型用起来值多少钱」。单开一个 Tab 会改动导航清单
              （项目把它钉死为 10 项，改数量要同步路线图与 CHANGELOG），不值得。 */}
          <PricingPanel />
          <div className="rounded-[20px] bg-muted p-4">
            <div className="mb-1 text-sm font-medium">{t('settings.mapNewAlias')}</div>
            <div className="mb-3 text-[11px] text-muted-foreground">
              <RichText text={t('settings.mapNewAliasDesc')} />
            </div>
            <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-4">
              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('settings.mapAlias')}</Label>
                <Input value={mapAlias} onChange={(e) => setMapAlias(e.target.value)} placeholder="gpt-4o-mini" className="bg-background" disabled={!isAdmin} />
              </div>
              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('settings.mapTarget')}</Label>
                <Select value={mapTarget} onValueChange={setMapTarget} disabled={!isAdmin}>
                  <SelectTrigger className="bg-background" aria-label={t('settings.mapTarget')}><SelectValue placeholder={t('chat.selectModel')} /></SelectTrigger>
                  <SelectContent>
                    {models.map((m) => (
                      <SelectItem key={m.id} value={m.id}>{m.id}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="sm:col-span-2">
                <Button
                  className="rounded-full"
                  disabled={!isAdmin || !mapAlias.trim() || !mapTarget}
                  onClick={() => {
                    saveModelMap({...modelMap, [mapAlias.trim()]: mapTarget});
                    setMapAlias('');
                    setMapTarget('');
                  }}
                >
                  <Plus />
                  {t('settings.mapAdd')}
                </Button>
              </div>
            </div>
          </div>

          <div className="overflow-hidden rounded-[20px] bg-muted">
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('settings.mapAlias')}</TableHead>
                  <TableHead className="text-[11px] text-muted-foreground">{t('settings.mapTarget')}</TableHead>
                  {isAdmin && <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">{t('accounts.colActions')}</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {Object.entries(modelMap).map(([alias, target]) => (
                  <TableRow key={alias} className="border-b border-border/40">
                    <TableCell className="pl-4 font-mono text-xs">
                      {/* 兜底那条（键为 `*`）直接显示成「兜底模型」，别让用户去记星号 */}
                      {alias === '*' ? (
                        <span className="flex items-center gap-1.5">
                          <span className="font-sans text-[11px] font-medium">
                            {t('settings.mapFallbackRow')}
                          </span>
                          <code className="text-muted-foreground">*</code>
                        </span>
                      ) : (
                        alias
                      )}
                    </TableCell>
                    <TableCell className="font-mono text-xs text-muted-foreground">{target}</TableCell>
                    {isAdmin && (
                      <TableCell className="pr-4 text-right">
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 rounded-md text-red-500 hover:text-red-600"
                          onClick={() => {
                            const next = {...modelMap};
                            delete next[alias];
                            saveModelMap(next);
                          }}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!Object.keys(modelMap).length && (
              <div className="py-10 text-center text-xs text-muted-foreground">
                {t('settings.mapEmpty')}
              </div>
            )}
          </div>
        </TabsContent>

        {/* ═══ 管理用户 ═══ */}
        <TabsContent value="users" className="mt-4 space-y-4">
          {isAdmin && (
            <div className="rounded-[20px] bg-muted p-4">
              <div className="mb-1 text-sm font-medium">{t('settings.usersNew')}</div>
              <div className="mb-3 text-[11px] text-muted-foreground">
                {t('settings.usersNewDesc')}
              </div>
              <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-4">
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('login.username')}</Label>
                  <Input value={newUser.username} onChange={(e) => setNewUser({...newUser, username: e.target.value})} className="bg-background" />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('login.password')}</Label>
                  <Input type="password" value={newUser.password} onChange={(e) => setNewUser({...newUser, password: e.target.value})} className="bg-background" />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('settings.usersRole')}</Label>
                  <Select value={newUser.role} onValueChange={(v) => setNewUser({...newUser, role: v})}>
                    <SelectTrigger className="bg-background" aria-label={t('settings.usersRole')}><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="admin">{t('settings.roleAdmin')}</SelectItem>
                      <SelectItem value="viewer">{t('settings.roleViewer')}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <Button
                  className="rounded-full"
                  disabled={busy}
                  onClick={async () => {
                    if (!newUser.username.trim() || !newUser.password) {
                      notify.err(t('settings.usersRequired'));
                      return;
                    }
                    setBusy(true);
                    try {
                      await settingsApi.addUser(newUser);
                      notify.ok(t('settings.usersCreated'));
                      setNewUser({username: '', password: '', role: 'viewer'});
                      reload();
                    } catch (e) {
                      notify.err(errText(e));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  <Plus />
                  {t('keys.create')}
                </Button>
              </div>
            </div>
          )}

          <div className="overflow-hidden rounded-[20px] bg-muted">
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('login.username')}</TableHead>
                  <TableHead className="text-[11px] text-muted-foreground">{t('settings.usersRole')}</TableHead>
                  {isAdmin && <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">{t('accounts.colActions')}</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {users.map((u) => (
                  <TableRow key={u.username} className="border-b border-border/40">
                    <TableCell className="pl-4 text-sm font-medium">{u.username}</TableCell>
                    <TableCell>
                      <Badge variant="secondary" className="rounded-full">
                        {u.role === 'admin' ? t('profile.roleAdmin') : t('profile.roleViewer')}
                      </Badge>
                    </TableCell>
                    {isAdmin && (
                      <TableCell className="pr-4 text-right">
                        <div className="flex justify-end gap-1">
                          {/* 重置密码走与「删除用户」同一套对话框（原来这里是
                              window.prompt，同一行里两种风格）。校验、清空、
                              改完自己要不要重新登录等逻辑都在组件里。 */}
                          <ResetPasswordDialog
                            username={u.username}
                            trigger={
                              <Button variant="ghost" size="sm" className="h-7 rounded-full text-xs">
                                {t('settings.resetPassword')}
                              </Button>
                            }
                          />
                          <ConfirmDialog
                            title={t('settings.deleteUserTitle', {name: u.username})}
                            description={t('settings.deleteUserDesc')}
                            confirmText={t('keys.delete')}
                            destructive
                            onConfirm={async () => {
                              try {
                                await settingsApi.removeUser(u.username);
                                notify.ok(t('keys.deleted'));
                                reload();
                              } catch (e) {
                                notify.err(errText(e));
                              }
                            }}
                            trigger={
                              <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md text-red-500 hover:text-red-600">
                                <Trash2 className="h-3.5 w-3.5" />
                              </Button>
                            }
                          />
                        </div>
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {/* 取不到用户列表时**不能**说「暂无管理用户」——那等于断言「这个系统里
                一个账号都没有」，而实际是没取到。两者含义完全相反（前者会让人以为
                管理员账号被清空了），所以失败时如实说「未取到」并给「重试」。 */}
            {!users.length && (
              usersFailed ? (
                <LoadError message={t('state.partialFailed')} onRetry={reload} />
              ) : (
                <EmptyState
                  icon={Users}
                  title={t('settings.usersEmpty')}
                  description={t('settings.usersEmptyDesc')}
                  className="flex flex-col items-center justify-center py-12 text-center"
                />
              )
            )}
          </div>
        </TabsContent>

        {/* ═══ 出口代理 ═══ */}
        <TabsContent value="proxy" className="mt-4 space-y-4">
          <ProxyPanel />
        </TabsContent>

        {/* ═══ 访问令牌 ═══ */}
        <TabsContent value="tokens" className="mt-4 space-y-4">
          <TokensPanel />
        </TabsContent>

        {/* ═══ 系统：网关跨域 ═══ */}
        <TabsContent value="system" className="mt-4 space-y-4">
          <GatewayCorsPanel />
        </TabsContent>

        {/* ═══ 数据备份 ═══ */}
        <TabsContent value="backup" className="mt-4 space-y-4">
          <PgSyncPanel />
          <DatabaseMaintenancePanel />
        </TabsContent>

        {/* ═══ 关于 ═══ */}
        <TabsContent value="about" className="mt-4 space-y-4">
          <VersionStatusCard />
          <div className="rounded-[20px] bg-muted p-5 text-xs leading-6 text-muted-foreground">
            <div className="mb-2 flex items-center gap-2 text-sm font-medium text-foreground">
              <SettingsIcon className="h-4 w-4" />
              XHX Manager
            </div>
            <p>{t('xhx.aboutDesc')}</p>
            <p className="mt-3">{t('xhx.aboutCredits')}</p>
            <p className="mt-3">
              <RichText text={t('xhx.aboutUsage')} />
            </p>
          </div>
        </TabsContent>
      </Tabs>

      {/* 子路由的 page 不渲染内容（只让 URL 存在） */}
      {children}
    </div>
  );
}

/**
 * 首屏骨架。
 *
 * 形状照着真实版面走（一条 Tab 栏 + 两张卡片），数据到位时不会整版跳一下。
 * 用 `SkeletonBar` 而不是 `Skeleton`：卡片是 `bg-muted`，而 `Skeleton` 自带的
 * `bg-accent` 与它在两套主题下是同一个字面量，放上去等于画了看不见的条
 * （见 components/common/states/SkeletonBar.tsx）。
 */
function SettingsSkeleton() {
  return (
    <>
      <SkeletonBar className="h-9 w-72 max-w-full rounded-full" />

      <div className="rounded-[20px] bg-muted p-4">
        <SkeletonBar className="mb-4 h-3.5 w-24" />
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4">
          {Array.from({length: 8}, (_, i) => (
            <SkeletonBar key={i} className="h-9 w-full rounded-xl" />
          ))}
        </div>
      </div>

      <div className="rounded-[20px] bg-muted p-4">
        <SkeletonBar className="mb-4 h-3.5 w-32" />
        <div className="space-y-3">
          {Array.from({length: 6}, (_, i) => (
            <SkeletonBar key={i} className="h-9 w-full rounded-xl" />
          ))}
        </div>
      </div>
    </>
  );
}
