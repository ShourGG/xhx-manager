'use client';

/**
 * 上游（账号池分组）的新增 / 编辑弹窗。
 *
 * 为什么抽成公共组件：这个表单有两个入口——「设置 → 上游」的管理面板，以及
 * 账号页的「添加分组」（分组的日常入口在账号页：加号、移号都在那儿发生）。
 * 两份拷贝会漂移，而这里每个字段都直接影响路由行为（地址错了请求打错地方、
 * 目录错了账号管到别的组去）。
 *
 * **账号页的入口用 `simple` 模式：只显示名称一个字段**——地址与账号目录的默认值
 * 静默带出（地址 = 默认分组的、目录 = 默认目录同级 + 名称后缀），要细调到
 * 「设置 → 上游」。用户反馈：添加分组只想填个名字。
 *
 * 新增时的**建议值**：
 *   · 上游地址默认带出「默认分组」的地址（同址 = 与默认分组共用实例；
 *     api_key 留空时服务端自动沿用默认那把，见 server/upstreamsvc.forward_api_key）；
 *   · 账号目录默认带出默认分组目录的同级路径（跟随名称变化，手动改过就不再跟）。
 *
 * 编辑时**不回填明文 api_key**（接口只回脱敏值，见 routers/upstreams.py）：
 * 留空 = 不修改。
 */
import {useEffect, useState} from 'react';

import {errText, upstreamsApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {UpstreamEndpoint} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';

interface FormState {
  name: string;
  base_url: string;
  api_key: string;
  note: string;
  enabled: boolean;
  auth_dir: string;
  container: string;
}

const emptyForm: FormState = {
  name: '',
  base_url: '',
  api_key: '',
  note: '',
  enabled: true,
  auth_dir: '',
  container: '',
};

export function UpstreamFormDialog({
  open,
  onOpenChange,
  editing,
  onSaved,
  defaultUpstream,
  simple = false,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  /** null = 新建；非空 = 编辑该上游 */
  editing: UpstreamEndpoint | null;
  /** 保存成功后的回调（新建时拿到新行——账号页用它直接切到新分组） */
  onSaved?: (item: UpstreamEndpoint) => void;
  /**
   * 「默认分组」那一行：新建时用它的地址 / 账号目录给表单带出建议值。
   * 只取两个字符串参与依赖，避免父组件每次刷新列表都把正在填的表单重置掉。
   */
  defaultUpstream?: UpstreamEndpoint | null;
  /**
   * true = 极简模式（账号页「添加分组」）：**只显示名称**，其余字段不出现，
   * 用默认值提交（地址 = 默认分组、账号目录 = 建议路径）。
   */
  simple?: boolean;
}) {
  const t = useT();
  const [form, setForm] = useState<FormState>(emptyForm);
  const [busy, setBusy] = useState(false);

  const defaultBaseUrl = defaultUpstream?.base_url || '';

  // 打开时按 editing / 默认分组重置。依赖只取字符串（见上面的注释）。
  useEffect(() => {
    if (!open) return;
    if (editing) {
      setForm({
        name: editing.name,
        base_url: editing.base_url,
        api_key: '', // 不回填明文；留空 = 不修改
        note: editing.note || '',
        enabled: editing.enabled,
        // 还没配账号目录的分组：带出建议路径，用户直接保存即可开始用
        auth_dir: editing.auth_dir || '',
        container: editing.container || '',
      });
    } else {
      // 新建的是「外接上游」：地址留空让用户填（默认上游是进程内账号池，不能复用其地址）
      setForm({...emptyForm, base_url: simple ? defaultBaseUrl : ''});
    }
  }, [open, editing, defaultBaseUrl, simple]);

  async function submit() {
    if (busy) return;
    // simple 模式下列表可能还没加载完（默认分组行未就绪）：地址兜底再校验，
    // 免得「只填了名称」却在保存时才报「地址不能为空」。
    const baseUrl = form.base_url.trim() || (simple ? defaultBaseUrl : '');
    if (!form.name.trim() || !baseUrl) {
      notify.err(t('upstreams.nameUrlRequired'));
      return;
    }
    const payload = {...form, base_url: baseUrl};
    setBusy(true);
    try {
      const saved = editing
        ? await upstreamsApi.update(editing.id as number, payload)
        : await upstreamsApi.create(payload);
      notify.ok(editing ? t('upstreams.updated') : t('upstreams.created'));
      onOpenChange(false);
      onSaved?.(saved);
    } catch (e) {
      // 校验失败（目录不是绝对路径、容器名非法等）后端回 400 且给出原因——原样弹
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[440px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>{editing ? t('upstreams.editTitle') : t('upstreams.addTitle')}</DialogTitle>
          {!simple && <DialogDescription>{t('upstreams.formGroupHint')}</DialogDescription>}
        </DialogHeader>
        {/* 布局类（space-y-4 / px-6）必须写在 Body **里面**这层：DialogBody 的
            className 落在 ScrollArea 的 Root 上，写在那儿字段之间会没有间距
            （见 DialogBody 的注释）。 */}
        <DialogBody className="max-h-[min(640px,calc(100dvh-12rem))]">
          <div className="space-y-4 px-6 pb-2">
            <div className="space-y-1.5">
              <Label className="text-[11px] text-muted-foreground">{t('upstreams.fieldName')}</Label>
              <Input
                value={form.name}
                onChange={(e) => {
                  const name = e.target.value;
                  setForm((f) => ({
                    ...f,
                    name,
                    // 名称变了、目录没被手动改过：建议路径跟着刷新
                    auth_dir: f.auth_dir,
                  }));
                }}
                placeholder={t('upstreams.fieldNamePlaceholder')}
                maxLength={64}
              />
            </div>
            {!simple && (
              <>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('upstreams.fieldUrl')}</Label>
                  <Input
                    value={form.base_url}
                    onChange={(e) => setForm({...form, base_url: e.target.value})}
                    placeholder="http://127.0.0.1:7863"
                    maxLength={500}
                  />
                  <p className="text-[11px] leading-4 text-muted-foreground">
                    {t('upstreams.fieldUrlHint')}
                  </p>
                </div>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('upstreams.fieldKey')}</Label>
                  <Input
                    value={form.api_key}
                    onChange={(e) => setForm({...form, api_key: e.target.value})}
                    // 编辑时不回填明文（接口只回脱敏值），当前值显示在占位里，「留空 = 不修改」
                    placeholder={editing && editing.has_key
                      ? t('upstreams.fieldKeyKeep', {masked: editing.api_key_masked})
                      : t('upstreams.fieldKeyPlaceholder')}
                    maxLength={500}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('upstreams.fieldNote')}</Label>
                  <Textarea
                    value={form.note}
                    onChange={(e) => setForm({...form, note: e.target.value})}
                    maxLength={200}
                    rows={2}
                  />
                </div>
                <div className="flex items-center justify-between">
                  <Label className="text-[11px] text-muted-foreground">{t('upstreams.fieldEnabled')}</Label>
                  <Switch checked={form.enabled} onCheckedChange={(v) => setForm({...form, enabled: v})} aria-label={t('upstreams.fieldEnabled')} />
                </div>
              </>
            )}
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <Button className="rounded-full" disabled={busy} onClick={submit}>
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
