'use client';

/**
 * 邀请好友：展示某个账号的邀请码、官方分享链接（/events/refer?code=…）与二维码，
 * 以及邀请进度（已邀请人数 / 剩余奖励名额 / 已到账积分）。
 *
 * 数据来自积分任务接口（账号刷新积分时一并拉取），这里只读、不调上游。
 */

import {QRCodeSVG} from 'qrcode.react';
import type {Account} from '@/lib/types';
import {fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {CopyButton} from '@/components/ui/copy-button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

export function InviteDialog({acct, open, onOpenChange}: {
  acct: Account;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const inv = acct.invite;
  const label = acct.name || acct.phone || acct.uid.slice(-8);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* 不用 DialogBody：它是 Radix ScrollArea，视口内层是 display:table，长链接会把
          内容撑得比弹窗还宽（统计卡片和链接被裁掉）。内容不多，普通容器纵向滚动即可。 */}
      <DialogContent className="max-w-md">
        <DialogHeader className="pr-12">
          <DialogTitle>{t('xhx.inviteTitle', {name: label})}</DialogTitle>
          <DialogDescription>
            {inv
              ? t('xhx.inviteDesc', {reward: fmtNumber(inv.reward), remaining: fmtNumber(inv.remaining)})
              : t('xhx.inviteNone')}
          </DialogDescription>
        </DialogHeader>
        {inv && (
          <div className="min-h-0 min-w-0 space-y-4 overflow-y-auto px-6 pb-6">
            <div className="flex justify-center">
              <div className="rounded-2xl bg-white p-3">
                <QRCodeSVG value={inv.link} size={184} level="M" />
              </div>
            </div>

            <div className="grid grid-cols-3 gap-2 text-center">
              <div className="rounded-xl bg-muted px-2 py-2">
                <div className="text-base font-semibold tabular-nums">{fmtNumber(inv.invited)}</div>
                <div className="text-[11px] text-muted-foreground">{t('xhx.inviteInvited')}</div>
              </div>
              <div className="rounded-xl bg-muted px-2 py-2">
                <div className="text-base font-semibold tabular-nums">{fmtNumber(inv.remaining)}</div>
                <div className="text-[11px] text-muted-foreground">{t('xhx.inviteRemaining')}</div>
              </div>
              <div className="rounded-xl bg-muted px-2 py-2">
                <div className="text-base font-semibold tabular-nums">{fmtNumber(inv.granted)}</div>
                <div className="text-[11px] text-muted-foreground">{t('xhx.inviteGranted')}</div>
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">{t('xhx.inviteCode')}</div>
              <div className="flex items-center gap-2 rounded-xl bg-muted py-1.5 pl-3 pr-1.5">
                <span className="min-w-0 flex-1 break-all font-mono text-xs leading-5">{inv.code}</span>
                <CopyButton value={inv.code} label={t('xhx.inviteCopyCode')} title={t('xhx.inviteCopyCode')} />
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="text-xs text-muted-foreground">{t('xhx.inviteLink')}</div>
              <div className="flex items-center gap-2 rounded-xl bg-muted py-1.5 pl-3 pr-1.5">
                <span className="min-w-0 flex-1 break-all font-mono text-xs leading-5">{inv.link}</span>
                <CopyButton value={inv.link} label={t('xhx.inviteCopyLink')} title={t('xhx.inviteCopyLink')} />
              </div>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}