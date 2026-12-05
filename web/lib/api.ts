import axios, {AxiosError} from 'axios';
import {BASE_PATH} from './base-path';
import {t, tp} from './i18n';
import type {Realm} from './realm-context';
import type {
  Account,
  AccountActionResult,
  AccountSettings,
  AccountSummary,
  AccountsResponse,
  BatchResult,
  CreditsFlow,
  AccountUsageResponse,
  AccountModelUsageResponse,
  ApiKey,
  ApiToken,
  AuditLogPage,
  CheckinLogPage,
  ClaimInfo,
  ProxyProbe,
  ProxySettings,
  CreatedApiToken,
  CreatedRedPacket,
  DatabaseCompactResult,
  DatabaseStatus,
  DrawResult,
  AccountBackfillInfo,
  GatewayCors,
  ImportResult,
  IpAccessLog,
  IpRule,
  KeyExportResult,
  KeyImportDetectResult,
  KeyImportResult,
  KeyImportStatus,
  Me,
  ModelCatalog,
  OAuthPoll,
  OAuthStart,
  QrPoll,
  QrStart,
  PricingInfo,
  ModelListResponse,
  Page,
  PgSyncConfig,
  PgSyncConfigResponse,
  PgSyncStatus,
  PgSyncTestResult,
  PlaygroundModels,
  RedPacket,
  RedPacketDetail,
  RedPacketKind,
  RedPacketMode,
  RequestLog,
  SecurityConfig,
  StatsSummary,
  StatsRealtime,
  TapConfigResponse,
  TapDiff,
  TapSession,
  TapSessionDetail,
  TapTurn,
  TasksRunResult,
  UpstreamEndpoint,
  UpstreamStatus,
  UsageBreakdown,
  UsageHourPoint,
  UsagePoint,
  UserItem,
  VersionCheckInfo,
} from './types';

export const http = axios.create({
  // 子路径部署时接口也挂在前缀下（反向代理剥掉前缀再转发给本服务）。
  // 这里必须用 basePath，否则所有请求都会打到域名根路径的 /api 上。
  baseURL: BASE_PATH,
  withCredentials: true,
  timeout: 60000,
});

/**
 * 统一抽取后端错误信息。
 *
 * 后端的报错是中文（服务端不做多语言，见 README 的多语言说明），这里过一遍
 * 短语表：命中已收录的后端文案就换成当前语言，没收录的原样展示——既不需要
 * 后端改造，也不会因为漏收录而显示成键名或空白。
 *
 * 403 **不做统一改写**。这个状态码在本项目里有四种互不相干的含义：角色不够
 * （`require_admin`）、接口只收会话不收 API Token（`require_session_admin`）、
 * 本机导入的开关没开、以及调用方不是面板所在的机器。后两种的原文是**可照做的
 * 操作说明**（去哪儿开开关、改用「导出配置」），一律改写成「权限不足」会把
 * 用户唯一能照着做的那句话抹掉。所以只要后端给了文案，就永远优先用它。
 *
 * 兜底只在后端**没给**文案时生效。那种情况下原本会露出 axios 自己的英文
 * message（"Request failed with status code 403"）——界面明明是多语言的，
 * 偏偏在这条路径上漏出英文，而且对用户没有任何指导意义。
 */
export function errText(e: unknown): string {
  const ax = e as AxiosError<{detail?: string; error?: string}>;
  const d = ax?.response?.data;
  const raw = (typeof d === 'string' ? d : d?.detail || d?.error) || '';
  if (raw) return tp(raw);
  if (ax?.response?.status === 403) return t('error.forbidden');
  const fallback = ax?.message || '';
  return fallback ? tp(fallback) : tp('请求失败');
}

http.interceptors.response.use(
  (r) => r,
  (error: AxiosError) => {
    if (error.response?.status === 401 && typeof window !== 'undefined') {
      // 会话失效：清掉缓存的登录态，避免仍显示管理员入口。
      // `hadSession` 决定要不要说「会话已过期」：首次访问本来就没有会话，
      // 那是「请登录」而不是「过期了」（用户会以为面板坏了）。
      const hadSession = !!window.sessionStorage.getItem('wb-me');
      window.sessionStorage.removeItem('wb-me');
      const path = window.location.pathname;
      // **公开页不跳登录页**：红包抽奖页就是给没账号的人看的（同事朋友收到链接
      // 直接打开），而它自己也会加载 /api/me（根 layout 的 AuthProvider 一挂载
      // 就校验一次会话）—— 未登录必然 401，于是被这个拦截器立刻踢去登录页，
      // 用户根本没机会点「开启」。那正是「不注册也能领」的反面。
      // 这不改变服务端的鉴权（那些端点本来就是公开的），只是别在前端自己拦自己。
      // 将来再加公开页，往这个清单里加一条即可。
      // 路径必须带 basePath：basePath 只自动作用于 next/router 的跳转，裸的
      // window.location.href 会跳到域名根（通常 404）—— 登录页与公开页都一样。
      const loginPath = `${BASE_PATH}/login`;
      const publicPaths = [loginPath, `${BASE_PATH}/claim`];
      // 根路径只是「跳到 /dashboard」的中转页，不在这里拦（否则首次访问者
      // 会先被重定向到登录页并显示「会话已过期」）。
      const isRoot = path === BASE_PATH || path === `${BASE_PATH}/`;
      if (!isRoot && !publicPaths.some((p) => path.startsWith(p))) {
        // 带上 `?expired=1`：登录页据此显示「会话已过期，请重新登录」，而不是毫无
        // 解释地把人丢回登录页 —— 实测用户会以为自己点了退出、或面板坏了（明明刚才
        // 还在用）。服务端鉴权不受影响，这只是给跳转补一个原因。
        window.location.href = `${loginPath}${hadSession ? '?expired=1' : ''}`;
      }
    }
    return Promise.reject(error);
  },
);

const get = async <T>(url: string, params?: Record<string, unknown>): Promise<T> =>
  (await http.get<T>(url, {params})).data;
const post = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.post<T>(url, body)).data;
const patch = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.patch<T>(url, body)).data;
const put = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.put<T>(url, body)).data;
const del = async <T>(url: string): Promise<T> => (await http.delete<T>(url)).data;

/* ── 鉴权 ───────────────────────────────────────────── */
export const authApi = {
  me: () => get<Me>('/api/me'),
  login: (username: string, password: string) =>
    post<{ok: boolean; username: string; role: string}>('/api/login', {username, password}),
  logout: () => post<{ok: boolean}>('/api/logout'),
  /** 吊销当前用户的**全部**会话（含本机）——服务端递增会话版本，所有 cookie 立即失效。 */
  revokeSessions: () => post<{ok: boolean; relogin_required: boolean}>('/api/sessions/revoke'),
};

/* ── 小浣熊账号 ─────────────────────────────────────── */
/**
 * 账号池接口。所有返回的账号视图都**不含令牌**（令牌只在服务端使用）。
 *
 * 把凭据写进池里的动作（OAuth / 验证码 / 令牌 / 导入）、删除与续期只接受**会话**
 * 管理员（API Token 不行）；签到、刷新、启停等日常动作管理员令牌也可调用。
 */
export const accountApi = {
  list: () => get<AccountsResponse>('/api/accounts'),
  summary: () => get<AccountSummary>('/api/accounts/summary'),
  settings: () => get<AccountSettings>('/api/accounts/settings'),
  saveSettings: (body: Partial<Omit<AccountSettings, 'stream_modes'>>) =>
    put<AccountSettings>('/api/accounts/settings', body),
  runTasks: () => post<TasksRunResult>('/api/accounts/run-tasks'),
  /** 发起 OAuth 授权；port 为回调地址 `http://127.0.0.1:<port>/auth/callback` 的端口 */
  oauthStart: (port?: number) => post<OAuthStart>('/api/accounts/login/oauth/start', port ? {port} : {}),
  oauthPoll: (state: string) => get<OAuthPoll>('/api/accounts/login/oauth/poll', {state}),
  /** 远程部署时：把浏览器地址栏里的回调地址粘回来完成授权 */
  oauthComplete: (callbackUrl: string) =>
    post<Account>('/api/accounts/login/oauth/complete', {callback_url: callbackUrl}),
  /** 微信扫码：申请会话 → 前端画二维码 → 轮询，扫码确认后后端自动入库 */
  qrStart: () => post<QrStart>('/api/accounts/login/qr/start'),
  qrPoll: (code: string) => get<QrPoll>('/api/accounts/login/qr/poll', {code}),
  /** 读本机小浣熊桌面端的凭据文件（~/.box-agent/config/auth.json）导入 */
  importDesktop: () => post<ImportResult>('/api/accounts/login/desktop'),
  loginSms: (phone: string, code: string, nation = '86') =>
    post<Account>('/api/accounts/login/sms', {phone, code, nation}),
  loginToken: (token: string, name = '') =>
    post<Account>('/api/accounts/login/token', {token, name}),
  /** 导入「小浣熊反代」的 data/tokens.json（或每行一个令牌） */
  importTokens: (content: string) => post<ImportResult>('/api/accounts/import', {content}),
  update: (id: number, body: {enabled?: boolean; note?: string; name?: string}) =>
    patch<Account>(`/api/accounts/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/accounts/${id}`),
  reset: (id: number) => post<Account>(`/api/accounts/${id}/reset`),
  refresh: (id: number) => post<AccountActionResult>(`/api/accounts/${id}/refresh`),
  checkin: (id: number) => post<AccountActionResult>(`/api/accounts/${id}/checkin`),
  claimFirstLogin: (id: number) => post<AccountActionResult>(`/api/accounts/${id}/claim-first-login`),
  renew: (id: number) => post<AccountActionResult>(`/api/accounts/${id}/renew`),
  test: (id: number) => post<AccountActionResult>(`/api/accounts/${id}/test`),
  checkinAll: async () => (await http.post<BatchResult>(
    '/api/accounts/checkin-all', {}, {timeout: 300000})).data,
  refreshAll: async () => (await http.post<BatchResult>(
    '/api/accounts/refresh-all', {}, {timeout: 300000})).data,
  checkinLogs: (limit = 20, offset = 0, uid?: string, days?: number) =>
    get<CheckinLogPage>('/api/checkin-logs', {limit, offset, uid, days}),
  clearCheckinLogs: () => post<{ok: boolean}>('/api/checkin-logs/clear'),
};

export const upstreamApi = {
  /** 上游运行状态。upstreamId 非空时查**该分组**的实例（多账号池）。 */
  status: (upstreamId?: number | null) =>
    get<UpstreamStatus>('/api/upstream/status',
                        upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 上游模型简表；realm 非空时只返回该版本的条目 */
  models: (realm?: Realm) => get<ModelListResponse>('/api/models', {realm}),
};

/* ── 模型中心 ───────────────────────────────────────── */
export const modelApi = {
  /** 指定版本的模型目录；force=true 绕过 5 分钟缓存 */
  catalog: (realm: Realm = 'cn', force = false) =>
    get<ModelCatalog>('/api/model-catalog', {realm, force}),
};

/* ── 聊天测试台 ─────────────────────────────────────── */
export const playgroundApi = {
  /** 指定版本的可选模型 + 各自支持的推理档位（与模型中心同源） */
  models: (realm: Realm = 'cn') =>
    get<PlaygroundModels>('/api/playground/models', {realm}),
};

/* ── API 密钥 ───────────────────────────────────────── */
/* ── 多上游（账号池分组，见 server/upstreamsvc.py）────
 * 密钥绑定上游后，它的请求只走那个上游的账号池；未绑定 = 默认上游。
 * 写接口是**会话管理员**专属（带着上游 api_key，属配置级凭据）。
 *
 * 注意 `UpstreamWrite` 与 `UpstreamEndpoint` 是**两套形状**：`api_key` 只在请求里
 * 出现（响应只回脱敏值与 has_key，见 routers/upstreams.py 的 _serialize）。 */
export type UpstreamWrite = {
  name: string;
  base_url: string;
  api_key?: string;
  note?: string;
  enabled?: boolean;
  /**
   * 该分组的本地账号目录（绝对路径）。账号页的「分组」视图按它列账号 /
   * 添号 / 移动账号；空串 = 该分组只用于密钥转发。
   */
  auth_dir?: string;
  /** 该分组上游实例的容器名（可选）：「重启该分组」按它 docker restart。 */
  container?: string;
};

export const upstreamsApi = {
  list: () => get<{items: UpstreamEndpoint[]}>('/api/upstreams'),
  create: (body: UpstreamWrite) => post<UpstreamEndpoint>('/api/upstreams', body),
  update: (id: number, body: Partial<UpstreamWrite>) =>
    patch<UpstreamEndpoint>(`/api/upstreams/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/upstreams/${id}`),
  /** 探测该上游是否可达（走它的 /healthz）；失败原因原样返回给界面。 */
  probe: (id: number) => post<{ok: boolean; message: string}>(`/api/upstreams/${id}/probe`),
};

export const keyApi = {
  list: () => get<ApiKey[]>('/api/keys'),
  create: (body: Partial<ApiKey>) => post<ApiKey>('/api/keys', body),
  update: (id: number, body: Partial<ApiKey>) => patch<ApiKey>(`/api/keys/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/keys/${id}`),
  resetUsage: (id: number) => post<{ok: boolean}>(`/api/keys/${id}/reset-usage`),
  /**
   * 取回一把已创建密钥的明文（「再复制一次」）。
   *
   * 面板现在把明文也存了一份（只为这一下；网关校验仍走哈希）。这条接口要求
   * **会话管理员**，且每次调用都写一条审计日志——列表只回前缀，只能在这里拿。
   * 存量密钥（保存明文之前的版本）回 409，界面据此提示「需要重新建一把」。
   */
  reveal: (id: number) => post<{id: number; name: string; prefix: string; key: string}>(
    `/api/keys/${id}/reveal`),
  /**
   * 检查模型白名单里哪些名字匹配不到已知模型（issue #46）。
   *
   * 判据在后端（与调用侧同一份），前端只负责显示——不然就是第二份事实来源。
   * `checked: false` 表示拿不到模型清单（缓存未就绪），此时**不能**把空
   * `unknown` 当成「全部正确」展示。
   */
  checkModels: (models: string[], realm: string) =>
    post<{checked: boolean; unknown: string[]; reason?: string}>(
      '/api/keys/check-models', {models, realm}),
  /**
   * 把一把**刚创建**的密钥导出为客户端配置片段（cc-switch / ZCode）。
   *
   * 必须传明文 `token`：面板只存哈希，库里拿不回明文——这个端点的存在前提
   * 就是「调用方此刻手里有明文」。因此它只在一次性展示弹窗里被调用，
   * 密钥列表那行（只有 prefix）导不出来。
   */
  exportConfig: (body: {
    client: 'ccswitch' | 'zcode';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
  }) => post<KeyExportResult>('/api/keys/export', body),
  /**
   * 本机导入的可用状态（**只读探测**，不写任何东西）。
   *
   * 要看三件事：面板侧开关是否打开、这次请求是否来自面板所在机器、目标
   * 客户端是否已安装且未在运行。三者齐了才谈得上「一键导入」——界面据此
   * 提前把不能用的原因说清楚，用户就不会点完才知道不行。
   *
   * 开关关着时返回 200 + `enabled: false`（报错会被当成故障，而这里只是
   * 一个默认关闭的可选特性）。
   */
  importLocalStatus: () => get<KeyImportStatus>('/api/keys/import-local/status'),
  /**
   * 把刚创建的密钥**直接写进本机**的 cc-switch / ZCode 配置（真一键）。
   *
   * 与 `exportConfig` 同一份参数、同一份配置生成逻辑，区别只在去向：导出把
   * 片段交给用户，导入替用户落盘。返回体里**没有密钥**。
   *
   * 可预期的失败都有明确状态码，`errText` 能直接取到可照做的说明：
   * 403 = 开关没开或不是本机访问；404 = 本机没装该客户端；
   * 409 = 客户端正在运行（或探测不到），退出客户端后可重试。
   */
  importLocal: (body: {
    client: 'ccswitch' | 'zcode';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
    /** 是否把导入的供应商设为当前（cc-switch 置 is_current；ZCode 移到最前） */
    setCurrent?: boolean;
    /**
     * 导入方式。`auto`（默认）= 能走客户端官方深链就走深链；
     * `deeplink` / `direct` 是给它兜底和排障用的强制值。
     */
    mode?: 'auto' | 'deeplink' | 'direct';
    /**
     * 直写方式下，客户端正在运行就替用户关掉、写完再拉起来。
     * 关掉前会先确认定位得到它的可执行文件——关掉却拉不起来比不改更糟。
     */
    closeRunning?: boolean;
  }) => post<KeyImportResult>('/api/keys/import-local', body),
  /**
   * 自动检测客户端装在哪（「自动检测」按钮）。
   *
   * 为什么需要：安装路径因机器而异——绿色版可能解压在 `E:\cc swich\`，安装版在
   * `%LOCALAPPDATA%\Programs\…`。检测顺序是"可信度从高到低"：环境变量 →
   * 运行中的进程 → 注册表里的协议处理器 → 上次结果 → 常见安装位 → 受限扫描。
   * 命中后会缓存在面板数据目录，之后不用再扫。**只读**，不写用户配置。
   */
  importLocalDetect: (client: 'ccswitch' | 'zcode' = 'ccswitch') =>
    get<KeyImportDetectResult>('/api/keys/import-local/detect', {client}),
};

/* ── 红包：批量发放带额度的密钥（见 server/redpacket.py）────
 * create 返回**明文 key**，且仅此一次（库里只存哈希）。 */
export const redPacketApi = {
  list: () => get<RedPacket[]>('/api/red-packets'),
  detail: (id: number) => get<RedPacketDetail>(`/api/red-packets/${id}`),
  create: (body: {
    title: string;
    quota_kind: RedPacketKind;
    total_amount: number;
    shares: number;
    mode: RedPacketMode;
    /** 有效期（天）。null = 用后端默认值（7 天） */
    ttl_days: number | null;
    /** 模型白名单：**token 红包必填、积分红包必须为空**（见 server/redpacket.py） */
    models: string[];
  }) => post<CreatedRedPacket>('/api/red-packets', body),
  /** 收回整批（停用这批密钥，可逆）。返回停用的数量。 */
  revoke: (id: number) => post<{revoked: number}>(`/api/red-packets/${id}/revoke`),
};

/* ── 抽奖（**公开**，不需要登录）─────────────────────────
 * 收到链接的是同事朋友，不该要求他们注册账号。防滥用靠「每 IP 一次」
 * + 128 位抽奖码 + 有效期。 */
export const claimApi = {
  info: (code: string) => get<ClaimInfo>(`/api/claim/${encodeURIComponent(code)}`),
  /** 抽一份。同一 IP 第二次会 409（提示「你已经抽过了」）。 */
  draw: (code: string) => post<DrawResult>(`/api/claim/${encodeURIComponent(code)}`, {}),
};

/* ── 访问令牌（管理面作用域化 API Token）──────────────────
 * 与 keyApi 是两套：那个是给下游调模型的网关密钥，这个授权管理接口。
 * 明文只在创建时返回一次。 */
export const tokenApi = {
  list: () => get<ApiToken[]>('/api/tokens'),
  create: (body: {name: string; scope: 'readonly' | 'admin'; expires_at: number | null}) =>
    post<CreatedApiToken>('/api/tokens', body),
  update: (id: number, body: {
    name?: string;
    scope?: 'readonly' | 'admin';
    enabled?: boolean;
    expires_at?: number | null;
  }) => patch<ApiToken>(`/api/tokens/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/tokens/${id}`),
};

/* ── 日志 ───────────────────────────────────────────── */
export const logApi = {
  list: (params: Record<string, unknown>) => get<Page<RequestLog>>('/api/logs', params),
  clear: () => post<{ok: boolean}>('/api/logs/clear'),
  /** 账号列的自诊断：日志从哪读、读到几行、为什么可能是空的（issue #232） */
  accountBackfill: () => get<AccountBackfillInfo>('/api/logs/account-backfill'),
};

/* ── 调用抓包（Trace Tap）───────────────────────────── */
export const tapApi = {
  config: () => get<TapConfigResponse>('/api/tap/config'),
  saveConfig: (
    body: Partial<{enabled: boolean; max_body: number; retention_days: number; max_sessions: number}>,
  ) => put<TapConfigResponse>('/api/tap/config', body),
  prune: () => post<{turns: number; stats: TapConfigResponse['stats']}>('/api/tap/prune'),
  sessions: (params: Record<string, unknown>) =>
    get<{total: number; items: TapSession[]}>('/api/tap/sessions', params),
  /** 触发一次历史重算：按库里已有的 UA 重新归类、并把辅助调用挂回主会话。 */
  backfill: () => post<{changed: number; aux: number}>('/api/tap/backfill'),
  session: (id: number) => get<TapSessionDetail>(`/api/tap/sessions/${id}`),
  remove: (id: number) => del<{ok: boolean}>(`/api/tap/sessions/${id}`),
  turn: (id: number) => get<TapTurn>(`/api/tap/turns/${id}`),
  diff: (before: number, after: number) =>
    get<TapDiff>('/api/tap/diff', {before, after}),
  clear: () => post<{ok: boolean; turns: number}>('/api/tap/clear'),
  /**
   * 导出自包含 HTML 的地址。
   *
   * 走浏览器原生下载（而不是 axios 取文本再拼 Blob）：附件带
   * `Content-Disposition`，由浏览器决定落在哪里，也不会把几十 KB 的 HTML
   * 塞进前端内存再拼一遍。带 BASE_PATH —— 子路径部署时裸路径会 404。
   */
  exportUrl: (id: number) => `${BASE_PATH}/api/tap/sessions/${id}/export`,
};

/* ── 用量统计 ───────────────────────────────────────── */
/** 自定义日期范围（issue #257）：两端都含；与 days 同时传时后端优先用日期。 */
export interface StatsRange {
  start?: string;
  end?: string;
}

export const statsApi = {
  /** realm 非空时只统计该版本（界面按版本切换时传） */
  summary: (realm?: Realm) => get<StatsSummary>('/api/stats/summary', {realm}),
  daily: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsagePoint[]>('/api/stats/daily', {days, realm, ...range}),
  /**
   * 某天**按小时**的用量（默认今天）。「今日」趋势图用它 —— 范围只有一天时
   * 按天聚合只有一根柱子。后端固定返回 24 个桶（补零），前端不必再补。
   */
  hourly: (day?: string, realm?: Realm) =>
    get<UsageHourPoint[]>('/api/stats/hourly', {day, realm}),

  /** 积分收支（收入 / 支出）按天聚合 + 今日 / 近 7 天合计 */
  creditsFlow: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<CreditsFlow>('/api/stats/credits', {days, realm, ...range}),
  byModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-model', {days, realm, ...range}),
  byKey: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-key', {days, realm, ...range}),
  /** 按「日期 × 账号」聚合（issue #402）；同一范围解析规则 */
  byAccount: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountUsageResponse>('/api/stats/by-account', {days, realm, ...range}),
  /** 按「账号 × 模型」聚合（issue #369） */
  byAccountModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountModelUsageResponse>('/api/stats/by-account-model', {days, realm, ...range}),
  /**
   * 上游自己那份统计（issue #59）。口径与本页其它数字不同：含**直连上游**的调用，
   * 且是自上游进程启动以来的累计（没有时段概念）。
  /** 按请求日志回填用量缺口（幂等） */
  rebuildUsage: () =>
    post<{rows_before: number; rows_after: number; requests_delta: number; tokens_delta: number}>(
      '/api/stats/rebuild-usage',
    ),
  repairUsage: () =>
    post<{repaired: number; requests: number; tokens: number}>('/api/stats/repair-usage'),
  /**
   * 实时并发 / RPM / 近 3 分钟走势。
   *
   * 与上面那些「按天聚合」的不是一回事：`inflight`/`capacity` 是**此刻**的瞬时值
   * （来自上游 /status），`rpm_*`/`peaks`/`series` 来自本库、只含已完成请求。所以
   * 它们的刷新节奏也不同（界面每 1 秒拉一次），也不跟 `range` 自定义区间走。
   */
  realtime: (days = 1) => get<StatsRealtime>('/api/stats/realtime', {days}),
};

/* ── 安全 / IP ──────────────────────────────────────── */
export const securityApi = {
  config: () => get<SecurityConfig>('/api/security/config'),
  saveConfig: (body: SecurityConfig) => post<SecurityConfig>('/api/security/config', body),
  rules: () => get<IpRule[]>('/api/security/rules'),
  addRule: (body: {kind: 'allow' | 'deny'; cidr: string; note?: string}) =>
    post<IpRule>('/api/security/rules', body),
  removeRule: (id: number) => del<{ok: boolean}>(`/api/security/rules/${id}`),
  logs: (limit = 200) => get<IpAccessLog[]>('/api/security/logs', {limit}),
  logsClear: () => post<{ok: boolean}>('/api/security/logs/clear'),
};

/* ── 上游配置 / 用户 ───────────────────────────────── */
/** 代理线路与全局出口代理（设置 → 代理）。凭据一律走服务端的脱敏口径。 */
/* ── 出口代理（访问小浣熊用）──────────────────────────── */
export const proxyApi = {
  settings: () => get<ProxySettings>('/api/settings/proxy'),
  saveSettings: (body: {http_proxy?: string; global_proxy_enabled?: boolean}) =>
    put<ProxySettings>('/api/settings/proxy', body),
  probeGlobal: () => post<ProxyProbe>('/api/settings/proxy/probe', {}),
};

export const settingsApi = {
  /** 计费价目表（issue #380）：版本、生效档、覆盖情况、节假日缺口 */
  pricing: () => get<PricingInfo>('/api/settings/pricing'),
  /** 保存覆盖价目；传 null 恢复成随版本分发的那份 */
  savePricing: (body: Record<string, unknown> | null) =>
    put<PricingInfo>('/api/settings/pricing', body),
  modelMap: () => get<Record<string, string>>('/api/settings/model-map'),
  saveModelMap: (body: Record<string, string>) =>
    post<Record<string, string>>('/api/settings/model-map', body),
  users: () => get<UserItem[]>('/api/users'),
  /** 管理端审计日志（登录/改密码/增删用户等，仅管理员可读） */
  auditLogs: (limit = 200) => get<AuditLogPage>('/api/audit-logs', {limit}),
  addUser: (body: {username: string; password: string; role: string}) =>
    post<UserItem>('/api/users', body),
  /** 改密码 / 改角色；会吊销该用户的既有会话（改自己则需重新登录） */
  updateUser: (username: string, body: {password?: string; role?: string}) =>
    patch<UserItem & {sessions_revoked?: boolean; relogin_required?: boolean}>(
      `/api/users/${encodeURIComponent(username)}`, body),
  removeUser: (username: string) => del<{ok: boolean}>(`/api/users/${encodeURIComponent(username)}`),
};

export type {Account};

/* ── 系统设置（网关 CORS）──────────────────────────────── */
export const systemApi = {
  /** 服务名与运行版本（后端为准） */
  sysinfo: () => get<{service: string; version: string; commit?: string; repo_url?: string}>('/api/sysinfo'),
  /** 检测 GitHub 最新版本标签与 main 分支最新提交 */
  versionCheck: (force = false) =>
    get<VersionCheckInfo>('/api/version-check', force ? {force: 1} : undefined),
  /** 网关数据面 CORS（issue #445）：给浏览器里的前端页面直连 `/v1` 用 */
  gatewayCors: () => get<GatewayCors>('/api/settings/gateway-cors'),
  saveGatewayCors: (body: Partial<Pick<GatewayCors, 'enabled' | 'origins' | 'max_age'>>) =>
    put<GatewayCors>('/api/settings/gateway-cors', body),
};

/* ── PostgreSQL 异地备份（设置 → 数据备份）────────────── */
export const pgSyncApi = {
  config: () => get<PgSyncConfigResponse>('/api/settings/pg-sync'),
  /** 保存连接配置；password 传掩码或空串表示沿用已保存的值 */
  save: (body: Partial<PgSyncConfig>) =>
    post<{config: PgSyncConfig}>('/api/settings/pg-sync', body),
  /** 探测连通性。表单里刚填的值优先，没填的字段回落到已保存的配置 */
  test: (body: Partial<PgSyncConfig>) =>
    post<PgSyncTestResult>('/api/settings/pg-sync/test', body),
  /** 把本地数据全量推到 PostgreSQL（只读本地，不会改动它） */
  exportData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/export'),
  /** 从 PostgreSQL 拉回数据。**会覆盖本地数据**，前端必须先二次确认 */
  importData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/import'),
  status: () => get<PgSyncStatus>('/api/settings/pg-sync/status'),
};

/* ── 数据库维护（issue #492 第二步）────────────────────── */
export const maintenanceApi = {
  database: () => get<DatabaseStatus>('/api/maintenance/database'),
  /**
   * 压缩数据库。3GB 级别的库在机械盘上可能要一两分钟，远超默认 60s 超时；
   * 后端只在替换完成（或明确失败）后返回，所以这里单独放宽。
   */
  compact: async () => (await http.post<DatabaseCompactResult>(
    '/api/maintenance/database/compact', {}, {timeout: 600000})).data,
};
