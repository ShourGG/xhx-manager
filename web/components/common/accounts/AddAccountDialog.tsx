'use client';

/**
 * 添加小浣熊账号：OAuth 授权 / 微信扫码 / 令牌（含批量导入、本机桌面端导入）/ 手机验证码。
 *
 * OAuth 的回调约束（小浣熊实测）：redirect 必须是 `http://127.0.0.1:<端口>/auth/callback`。
 *   · 面板就在本机且用 127.0.0.1 访问时，授权完浏览器直接回到本服务，自动入库；
 *     这里每 2 秒轮询一次授权状态，完成后自动关闭；
 *   · 面板在远程时，浏览器会跳到一个打不开的 127.0.0.1 地址 —— 把地址栏里的完整
 *     网址粘回来即可（后端会从中取出 code 与 state）。
 */

import {useCallback, useEffect, useRef, useState} from 'react';
import {ExternalLink, KeyRound, Loader2, MessageSquareText, MonitorDown, QrCode, ShieldCheck, Upload} from 'lucide-react';
import {QRCodeSVG} from 'qrcode.react';
import {accountApi, errText} from '@/lib/api';
import type {Account, ImportResult, OAuthStart, QrStart} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Textarea} from '@/components/ui/textarea';
import {CopyButton} from '@/components/ui/copy-button';
import {Tabs, TabsContent, TabsList, TabsTrigger} from '@/components/ui/tabs';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

type Mode = 'oauth' | 'qr' | 'token' | 'sms';

export const ACCOUNTS_CHANGED_EVENT = 'xhx-manager:accounts-changed';

function announceChange() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(ACCOUNTS_CHANGED_EVENT));
}

/**
 * 轮询的唤醒事件（唯一一份列表，加与摘都遍历它）。
 *
 * 浏览器会把后台 / 被遮挡窗口的定时器压到约 1 次/分钟：用户在另一个标签页点完
 * 「确认授权」切回来，界面可能要干等一分钟。所以除了定时轮询，切回标签页
 * （visibilitychange）、窗口获得焦点、以及任何点击 / 按键都立即补查一次。
 */
function wakeEvents(): Array<[EventTarget, string]> {
  return [
    [document, 'visibilitychange'],
    [window, 'focus'],
    [window, 'pointerdown'],
    [window, 'keydown'],
  ];
}

/** 面板自己是否就在本机（127.0.0.1 / localhost）—— 决定回调端口用哪个。 */
function localPort(): number | undefined {
  if (typeof window === 'undefined') return undefined;
  const {hostname, port, protocol} = window.location;
  if (hostname !== '127.0.0.1' && hostname !== 'localhost') return undefined;
  const n = Number(port || (protocol === 'https:' ? 443 : 80));
  return Number.isFinite(n) && n > 0 ? n : undefined;
}

export function AddAccountDialog({
  open,
  onOpenChange,
  onSuccess,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSuccess?: (account?: Account) => void;
}) {
  const t = useT();
  const [mode, setMode] = useState<Mode>('oauth');
  const [busy, setBusy] = useState(false);

  // ── OAuth ──
  const [oauth, setOauth] = useState<OAuthStart | null>(null);
  const [callbackUrl, setCallbackUrl] = useState('');
  const pollTimer = useRef<number | null>(null);
  /** 当前这一轮授权的查询函数（存 ref：唤醒监听器与定时器调用同一份） */
  const tickRef = useRef<(() => void) | null>(null);

  // ── 微信扫码 ──
  const [qr, setQr] = useState<QrStart | null>(null);
  const [qrStatus, setQrStatus] = useState('');

  // ── 令牌 / 导入 ──
  const [token, setToken] = useState('');
  const [tokenName, setTokenName] = useState('');
  const [importText, setImportText] = useState('');

  // ── 验证码 ──
  const [nation, setNation] = useState('86');
  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');

  const stopPolling = useCallback(() => {
    if (pollTimer.current !== null) {
      window.clearInterval(pollTimer.current);
      pollTimer.current = null;
    }
    if (tickRef.current) {
      wakeEvents().forEach(([target, event]) =>
        target.removeEventListener(event, tickRef.current!),
      );
      tickRef.current = null;
    }
  }, []);

  const finish = useCallback((account?: Account) => {
    stopPolling();
    announceChange();
    onSuccess?.(account);
    onOpenChange(false);
  }, [onOpenChange, onSuccess, stopPolling]);

  /**
   * 统一的轮询：定时 + 唤醒事件（切回标签页 / 获得焦点 / 点击 / 按键时立即补查）。
   * OAuth 与扫码共用这一个入口：开始新一轮时先停掉上一轮，监听器只在这里加、只在
   * stopPolling 里摘。
   */
  const startPolling = useCallback((tick: () => Promise<void>, intervalMs: number) => {
    stopPolling();
    let inFlight = false;
    const run = async () => {
      // 隐藏时不发请求（切回来时 visibilitychange 会再触发一次）
      if (document.hidden || inFlight) return;
      inFlight = true;
      try {
        await tick();
      } catch {
        /* 轮询失败不打扰：网络抖动时下一轮再试 */
      } finally {
        inFlight = false;
      }
    };
    tickRef.current = () => {
      void run();
    };
    pollTimer.current = window.setInterval(tickRef.current, intervalMs);
    wakeEvents().forEach(([target, event]) => target.addEventListener(event, tickRef.current!));
  }, [stopPolling]);

  // 关闭时清理所有输入与轮询，下次打开从头开始
  useEffect(() => {
    if (open) return;
    stopPolling();
    setOauth(null);
    setQr(null);
    setQrStatus('');
    setCallbackUrl('');
    setToken('');
    setTokenName('');
    setImportText('');
    setCode('');
    setBusy(false);
  }, [open, stopPolling]);

  useEffect(() => stopPolling, [stopPolling]);

  const startOauth = async () => {
    setBusy(true);
    try {
      const started = await accountApi.oauthStart(localPort());
      setOauth(started);
      startPolling(async () => {
        const r = await accountApi.oauthPoll(started.state);
        if (r.status === 'done') {
          notify.ok(t('xhx.oauthDone', {name: r.account?.name || r.account?.uid || ''}));
          finish(r.account ?? undefined);
        } else if (r.status === 'error' || r.status === 'expired') {
          stopPolling();
          if (r.status === 'expired') notify.warn(t('xhx.oauthExpired'));
          else notify.err(r.error || t('common.failure'));
        }
      }, 2000);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const startQr = async () => {
    setBusy(true);
    try {
      const started = await accountApi.qrStart();
      setQr(started);
      setQrStatus('pending');
      startPolling(async () => {
        const r = await accountApi.qrPoll(started.code);
        setQrStatus(r.status);
        if (r.status === 'done') {
          notify.ok(t('xhx.added', {name: r.account?.name || r.account?.uid || ''}));
          finish(r.account ?? undefined);
        } else if (['canceled', 'expired', 'error', 'unknown'].includes(r.status)) {
          stopPolling();
          if (r.status === 'error') notify.err(r.error || t('common.failure'));
        }
      }, Math.max(1, started.poll_interval) * 1000);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const importDesktop = async () => {
    setBusy(true);
    try {
      const r: ImportResult = await accountApi.importDesktop();
      const summary = t('xhx.importDone', {ok: r.ok, failed: r.failed});
      if (r.failed) notify.warn(summary, r.results.find((x) => !x.ok)?.message);
      else notify.ok(summary);
      if (r.ok) finish();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const completeOauth = async () => {
    if (!callbackUrl.trim()) return;
    setBusy(true);
    try {
      const acct = await accountApi.oauthComplete(callbackUrl.trim());
      notify.ok(t('xhx.oauthDone', {name: acct.name || acct.uid}));
      finish(acct);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const submitToken = async () => {
    if (!token.trim()) return;
    setBusy(true);
    try {
      const acct = await accountApi.loginToken(token.trim(), tokenName.trim());
      notify.ok(t('xhx.added', {name: acct.name || acct.uid}));
      finish(acct);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const submitImport = async () => {
    if (!importText.trim()) return;
    setBusy(true);
    try {
      const r = await accountApi.importTokens(importText.trim());
      const summary = t('xhx.importDone', {ok: r.ok, failed: r.failed});
      const firstErr = r.results.find((x) => !x.ok)?.message;
      if (r.failed) notify.warn(summary, firstErr);
      else notify.ok(summary);
      if (r.ok) finish();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const submitSms = async () => {
    if (!phone.trim() || !code.trim()) return;
    setBusy(true);
    try {
      const acct = await accountApi.loginSms(phone.trim(), code.trim(), nation.trim() || '86');
      notify.ok(t('xhx.added', {name: acct.name || acct.uid}));
      finish(acct);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>{t('xhx.addTitle')}</DialogTitle>
          <DialogDescription>{t('xhx.addDesc')}</DialogDescription>
        </DialogHeader>
        <DialogBody>
          <Tabs value={mode} onValueChange={(v) => setMode(v as Mode)}>
            <TabsList className="w-full">
              <TabsTrigger value="oauth" className="flex-1">
                <ShieldCheck className="h-3.5 w-3.5" />
                {t('xhx.tabOauth')}
              </TabsTrigger>
              <TabsTrigger value="qr" className="flex-1">
                <QrCode className="h-3.5 w-3.5" />
                {t('xhx.tabQr')}
              </TabsTrigger>
              <TabsTrigger value="token" className="flex-1">
                <KeyRound className="h-3.5 w-3.5" />
                {t('xhx.tabToken')}
              </TabsTrigger>
              <TabsTrigger value="sms" className="flex-1">
                <MessageSquareText className="h-3.5 w-3.5" />
                {t('xhx.tabSms')}
              </TabsTrigger>
            </TabsList>

            <TabsContent value="oauth" className="mt-3 space-y-3">
              <p className="text-xs leading-5 text-muted-foreground">{t('xhx.oauthStep1')}</p>
              {!oauth ? (
                <Button className="rounded-full" disabled={busy} onClick={startOauth}>
                  {busy ? <Loader2 className="animate-spin" /> : <ShieldCheck />}
                  {t('xhx.oauthStart')}
                </Button>
              ) : (
                <div className="space-y-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <Button asChild className="rounded-full">
                      <a href={oauth.url} target="_blank" rel="noopener noreferrer">
                        <ExternalLink />
                        {t('xhx.oauthOpen')}
                      </a>
                    </Button>
                    <CopyButton value={oauth.url} label={t('xhx.oauthCopy')} showLabel variant="outline" size="sm" />
                    <span className="inline-flex items-center gap-1.5 text-[11px] text-muted-foreground">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      {t('xhx.oauthWaiting')}
                    </span>
                  </div>
                  <div className="space-y-1.5 rounded-2xl bg-muted p-3">
                    <p className="text-[11px] leading-5 text-muted-foreground">{t('xhx.oauthRemoteHint')}</p>
                    <Input
                      value={callbackUrl}
                      onChange={(e) => setCallbackUrl(e.target.value)}
                      placeholder={`${oauth.redirect}?code=…&state=…`}
                      className="bg-background font-mono text-xs"
                    />
                    <div className="flex justify-end gap-2">
                      <Button variant="ghost" size="sm" className="rounded-full" onClick={startOauth} disabled={busy}>
                        {t('xhx.oauthRestart')}
                      </Button>
                      <Button size="sm" className="rounded-full" disabled={busy || !callbackUrl.trim()} onClick={completeOauth}>
                        {busy && <Loader2 className="animate-spin" />}
                        {t('xhx.oauthSubmit')}
                      </Button>
                    </div>
                  </div>
                </div>
              )}
            </TabsContent>

            <TabsContent value="qr" className="mt-3 space-y-3">
              <p className="text-xs leading-5 text-muted-foreground">{t('xhx.qrHint')}</p>
              {!qr ? (
                <Button className="rounded-full" disabled={busy} onClick={startQr}>
                  {busy ? <Loader2 className="animate-spin" /> : <QrCode />}
                  {t('xhx.qrStart')}
                </Button>
              ) : (
                <div className="flex flex-col items-center gap-3">
                  <div className="rounded-2xl bg-white p-3">
                    <QRCodeSVG value={qr.content} size={196} level="M" />
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {qrStatus === 'logging'
                      ? t('xhx.qrScanned')
                      : qrStatus === 'canceled'
                        ? t('xhx.qrCanceled')
                        : qrStatus === 'expired' || qrStatus === 'unknown'
                          ? t('xhx.qrExpired')
                          : t('xhx.qrWaiting')}
                  </p>
                  <Button variant="ghost" size="sm" className="rounded-full" disabled={busy} onClick={startQr}>
                    {t('xhx.qrRegenerate')}
                  </Button>
                </div>
              )}
            </TabsContent>

            <TabsContent value="token" className="mt-3 space-y-4">
              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('xhx.tokenLabel')}</Label>
                <Textarea
                  value={token}
                  onChange={(e) => setToken(e.target.value)}
                  placeholder="eyJhbGciOi…"
                  rows={3}
                  className="font-mono text-xs"
                />
                <div className="flex items-end gap-2">
                  <div className="flex-1 space-y-1.5">
                    <Label className="text-[11px] text-muted-foreground">{t('xhx.tokenNameLabel')}</Label>
                    <Input value={tokenName} onChange={(e) => setTokenName(e.target.value)} />
                  </div>
                  <Button className="rounded-full" disabled={busy || !token.trim()} onClick={submitToken}>
                    {busy ? <Loader2 className="animate-spin" /> : <KeyRound />}
                    {t('xhx.tokenSubmit')}
                  </Button>
                </div>
              </div>
              <div className="space-y-1.5 border-t border-border/60 pt-3">
                <Label className="text-[11px] text-muted-foreground">{t('xhx.importLabel')}</Label>
                <p className="text-[11px] leading-5 text-muted-foreground">{t('xhx.importHint')}</p>
                <Textarea
                  value={importText}
                  onChange={(e) => setImportText(e.target.value)}
                  rows={4}
                  className="font-mono text-xs"
                  placeholder={'[{"token": "eyJ…", "name": "…"}]'}
                />
                <div className="flex flex-wrap justify-end gap-2">
                  <Button variant="ghost" className="rounded-full" disabled={busy} onClick={importDesktop}
                    title={t('xhx.desktopHint')}>
                    <MonitorDown />
                    {t('xhx.desktopImport')}
                  </Button>
                  <Button variant="outline" className="rounded-full" disabled={busy || !importText.trim()} onClick={submitImport}>
                    {busy ? <Loader2 className="animate-spin" /> : <Upload />}
                    {t('xhx.importSubmit')}
                  </Button>
                </div>
              </div>
            </TabsContent>

            <TabsContent value="sms" className="mt-3 space-y-3">
              <p className="text-[11px] leading-5 text-muted-foreground">{t('xhx.smsHint')}</p>
              <div className="grid grid-cols-[80px_1fr] gap-2">
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('xhx.smsNation')}</Label>
                  <Input value={nation} onChange={(e) => setNation(e.target.value)} inputMode="numeric" />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('xhx.smsPhone')}</Label>
                  <Input value={phone} onChange={(e) => setPhone(e.target.value)} inputMode="tel" />
                </div>
              </div>
              <div className="flex items-end gap-2">
                <div className="flex-1 space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('xhx.smsCode')}</Label>
                  <Input value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" maxLength={8} />
                </div>
                <Button className="rounded-full" disabled={busy || !phone.trim() || !code.trim()} onClick={submitSms}>
                  {busy && <Loader2 className="animate-spin" />}
                  {t('xhx.smsSubmit')}
                </Button>
              </div>
            </TabsContent>
          </Tabs>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
