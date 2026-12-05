'use client';

/**
 * 设置 → 小浣熊：流式策略 + 定时任务开关。
 *
 * 数据由设置页外壳（layout.tsx）统一取好再传进来——切 Tab 不重新取数。
 */

import {useEffect, useState} from 'react';
import {CalendarCheck, Loader2, Play, Radio} from 'lucide-react';
import {accountApi, errText} from '@/lib/api';
import type {AccountSettings, StreamMode} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';

const MODES: StreamMode[] = ['v1', 'auto', 'v2'];

export function XhxSettingsPanel({settings, onSaved}: {
  settings: AccountSettings;
  onSaved: () => void;
}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const [busy, setBusy] = useState<string | null>(null);
  const [checkinTime, setCheckinTime] = useState(settings.checkin_time);
  useEffect(() => {
    setCheckinTime(settings.checkin_time);
  }, [settings.checkin_time]);

  async function save(key: string, body: Partial<Omit<AccountSettings, 'stream_modes'>>) {
    setBusy(key);
    try {
      await accountApi.saveSettings(body);
      notify.ok(t('xhx.settingsSaved'));
      onSaved();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  async function runNow() {
    setBusy('run');
    try {
      const r = await accountApi.runTasks();
      notify.ok(t('xhx.runDone', {checkin: r.checkin, refreshed: r.refreshed}));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  const toggles: {key: 'auto_checkin' | 'auto_refresh' | 'auto_renew'; label: string; desc: string}[] = [
    {key: 'auto_checkin', label: t('xhx.autoCheckin'), desc: t('xhx.autoCheckinDesc')},
    {key: 'auto_refresh', label: t('xhx.autoRefresh'), desc: t('xhx.autoRefreshDesc')},
    {key: 'auto_renew', label: t('xhx.autoRenew'), desc: t('xhx.autoRenewDesc')},
  ];

  return (
    <div className="space-y-4">
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 flex items-center gap-2 text-sm font-medium">
          <Radio className="h-4 w-4" />
          {t('xhx.streamMode')}
        </div>
        <p className="mb-3 text-[11px] leading-5 text-muted-foreground">{t('xhx.streamModeDesc')}</p>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          {MODES.map((m) => {
            const active = settings.stream_mode === m;
            return (
              <button
                key={m}
                type="button"
                disabled={!isAdmin || !!busy}
                aria-pressed={active}
                onClick={() => !active && save('mode', {stream_mode: m})}
                className={cn(
                  'rounded-2xl border px-3 py-2.5 text-left transition-colors disabled:cursor-not-allowed',
                  active ? 'border-primary bg-background' : 'border-transparent bg-background/50 hover:bg-background',
                )}
              >
                <div className="flex items-center gap-1.5 text-xs font-medium">
                  {t(`xhx.stream_${m}`)}
                </div>
                <div className="mt-0.5 text-[11px] leading-4 text-muted-foreground">{t(`xhx.stream_${m}Desc`)}</div>
              </button>
            );
          })}
        </div>
      </div>

      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <CalendarCheck className="h-4 w-4" />
          <span className="text-sm font-medium">{t('xhx.tasksTitle')}</span>
          {isAdmin && (
            <Button size="sm" variant="outline" className="ml-auto rounded-full" disabled={!!busy} onClick={runNow}>
              {busy === 'run' ? <Loader2 className="animate-spin" /> : <Play />}
              {t('xhx.runTasks')}
            </Button>
          )}
        </div>
        <div className="divide-y divide-border/60">
          {toggles.map(({key, label, desc}) => (
            <div key={key} className="flex items-start justify-between gap-4 py-2.5">
              <div>
                <div className="text-xs font-medium">{label}</div>
                <div className="mt-0.5 text-[11px] leading-4 text-muted-foreground">{desc}</div>
              </div>
              <Switch
                checked={settings[key]}
                disabled={!isAdmin || !!busy}
                aria-label={label}
                onCheckedChange={(v) => save(key, {[key]: v})}
              />
            </div>
          ))}
          <div className="flex items-start justify-between gap-4 py-2.5">
            <div>
              <div className="text-xs font-medium">{t('xhx.checkinTime')}</div>
              <div className="mt-0.5 text-[11px] leading-4 text-muted-foreground">{t('xhx.checkinTimeDesc')}</div>
            </div>
            <Input
              type="time"
              value={checkinTime}
              disabled={!isAdmin || !!busy}
              aria-label={t('xhx.checkinTime')}
              className="h-8 w-28 bg-background text-xs"
              onChange={(e) => setCheckinTime(e.target.value)}
              onBlur={() => {
                if (checkinTime && checkinTime !== settings.checkin_time) {
                  save('time', {checkin_time: checkinTime});
                }
              }}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
