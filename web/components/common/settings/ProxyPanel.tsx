'use client';

/**
 * 设置 → 出口代理：面板访问小浣熊时使用的全局代理（HTTP / HTTPS / SOCKS5）。
 *
 * 只对会话管理员开放（地址里可能带用户名密码）；回显时密码打码为 `***`，
 * 原样提交 `***` 表示沿用已保存的密码。
 */

import {useCallback, useEffect, useState} from 'react';
import {Globe2, Loader2, Save, Wifi} from 'lucide-react';
import {errText, proxyApi} from '@/lib/api';
import type {ProxySettings} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';

export function ProxyPanel() {
  const t = useT();
  const {isAdmin} = useAuth();
  const [cfg, setCfg] = useState<ProxySettings | null>(null);
  const [failed, setFailed] = useState(false);
  const [url, setUrl] = useState('');
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const r = await proxyApi.settings();
      setCfg(r);
      setUrl(r.http_proxy);
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, []);

  useEffect(() => {
    if (isAdmin) load();
  }, [isAdmin, load]);

  if (!isAdmin) {
    return <div className="rounded-[20px] bg-muted p-4 text-xs text-muted-foreground">{t('xhx.proxyAdminOnly')}</div>;
  }
  if (failed) return <LoadError onRetry={load} />;
  if (!cfg) return <SkeletonBar className="h-40 w-full rounded-[20px]" />;

  async function save(body: {http_proxy?: string; global_proxy_enabled?: boolean}) {
    setBusy('save');
    try {
      const r = await proxyApi.saveSettings(body);
      setCfg(r);
      setUrl(r.http_proxy);
      notify.ok(t('xhx.settingsSaved'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  async function probe() {
    setBusy('probe');
    try {
      const r = await proxyApi.probeGlobal();
      if (r.ok) notify.ok(t('xhx.proxyTestOk', {status: r.status ?? 0, ms: r.ms, via: r.via || ''}));
      else notify.err(t('xhx.proxyTestFail', {error: r.error || `HTTP ${r.status ?? '?'}`}));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  const sourceText = cfg.source === 'panel'
    ? cfg.effective
    : cfg.source === 'env'
      ? `${cfg.effective}（${t('xhx.proxySourceEnv')}）`
      : t('xhx.proxyDirect');

  return (
    <div className="rounded-[20px] bg-muted p-4">
      <div className="mb-1 flex items-center gap-2 text-sm font-medium">
        <Globe2 className="h-4 w-4" />
        {t('xhx.proxyTitle')}
      </div>
      <p className="mb-3 text-[11px] leading-5 text-muted-foreground">{t('xhx.proxyDesc')}</p>
      <div className="mb-3 flex items-center justify-between gap-4 rounded-2xl bg-background/60 px-3 py-2">
        <span className="text-xs">{t('xhx.proxyEnabled')}</span>
        <Switch
          checked={cfg.global_proxy_enabled}
          disabled={!!busy}
          aria-label={t('xhx.proxyEnabled')}
          onCheckedChange={(v) => save({global_proxy_enabled: v})}
        />
      </div>
      <div className="flex flex-col gap-2 sm:flex-row">
        <Input
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="http://user:pass@127.0.0.1:7890"
          className="bg-background font-mono text-xs"
        />
        <div className="flex gap-2">
          <Button className="rounded-full" disabled={!!busy || url === cfg.http_proxy} onClick={() => save({http_proxy: url.trim()})}>
            {busy === 'save' ? <Loader2 className="animate-spin" /> : <Save />}
            {t('common.save')}
          </Button>
          <Button variant="outline" className="rounded-full" disabled={!!busy} onClick={probe}>
            {busy === 'probe' ? <Loader2 className="animate-spin" /> : <Wifi />}
            {t('xhx.proxyTest')}
          </Button>
        </div>
      </div>
      <p className="mt-2 text-[11px] text-muted-foreground">
        {t('xhx.proxyEffective', {value: cfg.global_proxy_enabled ? sourceText : t('xhx.proxyDirect')})}
      </p>
    </div>
  );
}
