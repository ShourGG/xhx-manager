'use client';

import {createContext, useCallback, useContext, useMemo} from 'react';

import {t as translate} from './i18n';
import {useI18n} from './i18n/provider';

/**
 * 版本（realm）上下文 —— 小浣熊只有一个版本，这里恒为 `cn`。
 *
 * 保留这一层是为了兼容沿用的页面与接口签名（统计 / 日志 / 密钥里的 realm 参数
 * 都还在，传 cn 即可）；切换入口已经去掉（RealmToggle 不再渲染）。
 */
export type Realm = 'cn' | 'global';

interface RealmCtx {
  realm: Realm;
  setRealm: (r: Realm) => void;
  label: string;
}

const Ctx = createContext<RealmCtx | null>(null);

export function RealmProvider({children}: {children: React.ReactNode}) {
  const {t} = useI18n();
  const setRealm = useCallback((r: Realm) => {
    void r; /* 单版本：忽略切换 */
  }, []);
  const value = useMemo<RealmCtx>(
    () => ({realm: 'cn', setRealm, label: t('realm.cn')}),
    [setRealm, t],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useRealm(): RealmCtx {
  const v = useContext(Ctx);
  if (!v) throw new Error('useRealm 必须在 RealmProvider 内使用');
  return v;
}

/**
 * realm 的显示名（给不带 hook 的地方用，如表格标签）。
 * 读模块级当前语言（由 I18nProvider 同步）；调用它的组件在切换语言时
 * 会随父级重渲染，因此这里不必是 Hook。
 */
export function realmLabel(r: string | null | undefined): string {
  return r === 'global' ? translate('realm.global') : translate('realm.cn');
}
