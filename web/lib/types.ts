export type Role = 'admin' | 'viewer';

export interface Me {
  username: string;
  role: Role;
}

/* ── 小浣熊账号 ─────────────────────────────────────────── */

/** 账号此刻的状态（后端 xhxaccounts.health）。 */
export type AccountState = 'ok' | 'disabled' | 'invalid' | 'expired' | 'cooling';

export interface AccountBalance {
  available: number | null;
  daily: number | null;
  reward: number | null;
  monthly: number | null;
  topup: number | null;
}

export interface AccountTask {
  key: string;
  status: string;
}

/** 邀请信息（来自积分任务接口；link 为官方「邀请好友」的分享链接） */
export interface AccountInvite {
  code: string;
  link: string;
  /** 已注册的被邀请人数 */
  invited: number;
  /** 还能拿奖励的名额 */
  remaining: number;
  /** 每邀请一人注册得多少积分 */
  reward: number;
  /** 邀请累计已到账积分 */
  granted: number;
}

/** 账号的公开视图：**不含任何令牌**（令牌只在服务端使用）。 */
export interface Account {
  id: number;
  uid: string;
  name: string;
  phone: string;
  note: string;
  source: string;
  enabled: boolean;
  state: AccountState;
  status: string;
  exp: number | null;
  remain_seconds: number | null;
  cooldown_until: number;
  last_error: string;
  last_error_at: number | null;
  last_used_at: number | null;
  requests: number;
  failures: number;
  in_flight: number;
  balance: AccountBalance | null;
  balance_at: number | null;
  tasks: AccountTask[];
  invite: AccountInvite | null;
  checkin_day: string;
  checked_in_today: boolean;
  checkin_at: number | null;
  created_at: number;
}

export interface AccountSummary {
  total: number;
  healthy: number;
  states: Partial<Record<AccountState, number>>;
  points_available: number;
  points_daily: number;
  checked_in_today: number;
  expiring_soon: number;
  in_flight: number;
  /** 全池已邀请人数 / 邀请累计到账积分 */
  invited?: number;
  invite_points?: number;
}

export interface TasksRunResult {
  accounts: number;
  checkin: number;
  refreshed: number;
  renewed: number;
}

export interface AccountsResponse {
  items: Account[];
  summary: AccountSummary;
  last_run: {at: number | null; result: TasksRunResult | null};
}

export type StreamMode = 'v1' | 'auto' | 'v2';

export interface AccountSettings {
  auto_checkin: boolean;
  auto_refresh: boolean;
  auto_renew: boolean;
  /** 每天允许开始自动签到的时刻（HH:MM，本地时区） */
  checkin_time: string;
  stream_mode: StreamMode;
  stream_modes: StreamMode[];
}

export interface OAuthStart {
  state: string;
  url: string;
  redirect: string;
  expires_in: number;
}

export interface OAuthPoll {
  status: 'pending' | 'done' | 'error' | 'expired' | 'unknown';
  error?: string;
  account?: Account | null;
}

export interface ClaimSummary {
  available: number | null;
  reward: number | null;
  daily: number | null;
  tasks: Record<string, string>;
  full_house: boolean;
  invite_code: string | null;
}

export interface AccountActionResult {
  ok: boolean;
  message?: string;
  latency_ms?: number;
  granted_points?: number;
  summary?: ClaimSummary;
  account: Account;
}

/** 微信扫码会话：content 就是要画成二维码的内容 */
export interface QrStart {
  code: string;
  content: string;
  expires_in: number;
  poll_interval: number;
}

export interface QrPoll {
  status: 'pending' | 'logging' | 'done' | 'canceled' | 'expired' | 'error' | 'unknown' | string;
  error?: string;
  account?: Account | null;
}

export interface BatchItem {
  id: number;
  name: string;
  ok: boolean;
  message?: string;
}

export interface BatchResult {
  ok: number;
  total: number;
  results: BatchItem[];
}

export interface ImportResult {
  ok: number;
  failed: number;
  results: {ok: boolean; name?: string; message?: string}[];
}

/** 实时指标用的账号池快照（`/api/upstream/status`）。 */
export interface UpstreamStatus {
  connected: boolean;
  error?: string;
  accounts: {uid: string; nickname: string; realm: string; in_flight: number; healthy: boolean}[];
  healthy: number;
  total: number;
}

/** 全局出口代理（访问小浣熊用）。 */
export interface ProxySettings {
  global_proxy_enabled: boolean;
  http_proxy: string;
  http_configured: boolean;
  env_http_proxy: string;
  effective: string;
  source: 'off' | 'panel' | 'env' | 'none';
  probe_url: string;
}

export interface ProxyProbe {
  ok: boolean;
  status?: number;
  ms: number;
  via?: string;
  error?: string;
}

export interface ModelInfo {
  id: string;
  owned_by?: string;
  /** 上下文窗口（上游动态拉取给出；静态回退表为固定值） */
  context_length?: number;
  context_window?: number;
  /**
   * 最大输出 token。**只有上游动态拉取的条目才带这个键**，内置静态回退表没有，
   * 前端据此判断列表来源（见 ModelListResponse.source）。
   */
  max_output_tokens?: number | null;
}

/** 模型列表来源：dynamic = 上游实时动态拉取；static = 上游内置静态回退表 */
export type ModelSource = 'dynamic' | 'static' | 'unknown';

export interface ModelListResponse {
  models: ModelInfo[];
  source: ModelSource;
  count: number;
}

/* ── 模型中心（模型目录）────────────────────────────────── */

/** 模型目录里的一条：比 /v1/models 多显示名与推理档位 */
export interface CatalogModel {
  id: string;
  /** 显示名，来自腾讯模型接口；上游回退数据为空串 */
  name: string;
  /** 上下文窗口（token，0 = 未知） */
  context_length: number;
  /** 最大输出（token，0 = 未知） */
  max_output_tokens: number;
  /** 支持的推理档位，如 ['low','high','max']；空数组 = 非推理模型或未提供 */
  efforts: string[];
  /** 模型描述（腾讯的 descriptionZh，中文）；空串 = 未提供 */
  description?: string;
  /**
   * 积分倍率原文（如 "x0.05"）：同一 prompt 在不同模型上的扣费倍率。
   * **仅展示**，不参与选号（与上游口径一致）。空串 = 未提供。
   */
  credits?: string;
  /** 上游计费分类（如 standard / free）；空串 = 未提供 */
  billing_category?: string;
  /** 上游计费状态（如 limited_free）；空串 = 未提供 */
  billing_status?: string;
  /** 上游计费/促销说明（如限免截止日期等）；空串 = 未提供 */
  billing_status_note?: string;
  /** 上游目录中是否标记为隐藏（visible=false） */
  hidden?: boolean;
  /** 厂商标识（如 volc / deepseek）；空串 = 未提供 */
  vendor?: string;
  /** 模型标签（含 badge:限时免费 等） */
  tags?: string[];
  /** 是否默认模型 */
  is_default?: boolean;
  supports_reasoning?: boolean;
  /** 思考模式是否允许关闭 */
  reasoning_can_disable?: boolean;
  supports_tool_call?: boolean;
  /** 纯推理模型（不产出正文，只出思维链） */
  only_reasoning?: boolean;
  /** 推理摘要模式（如 "auto"） */
  reasoning_summary?: string;
  /** 默认推理档位；空串 = 上游未声明（由上游自行回退到硬编码默认） */
  default_effort: string;
  /** 平台声明的图片输入能力；null 表示未知或冲突，不代表模型原生多模态 */
  supports_images: boolean | null;
  native_modality?: 'text' | 'multimodal' | 'router' | 'unknown';
  native_modality_source?: string;
  native_modality_verified_at?: string;
  image_input_conflict?: boolean;
  image_input_sources?: Record<string, boolean | null>;
  /** 系列归属（按 id 前缀推导，仅用于分组浏览） */
  series: string;
}

export interface CatalogSummary {
  total: number;
  /** 带推理档位的模型数 */
  reasoning: number;
  /** 上下文 ≥128K 的模型数 */
  large_context: number;
  /** 最大上下文（token） */
  max_context: number;
  /** 涉及系列 */
  series: string[];
  unique_ids: number;
  /** 上游隐藏模型数（visible=false） */
  hidden?: number;
  /** 限时免费 / x0 倍率模型数 */
  free?: number;
}

/**
 * 数据来源：
 * - `tencent`：直连腾讯模型接口，字段最全（含显示名与推理档位）
 * - `upstream`：回退到上游 /v1/models，字段有限
 * - `none`：两者都拿不到
 */
export type CatalogSourceKind = 'xhx' | 'none';

export interface ModelCatalog {
  models: CatalogModel[];
  source: CatalogSourceKind;
  /** 来源的中文说明，直接用于界面标注 */
  source_label: string;
  /** 本次数据取自哪个账号（回退时为 workbuddy2api） */
  via: string;
  /** 逐次尝试的失败原因，便于排查（不展示给普通用户也要留着） */
  errors: string[];
  /** 命中缓存时为 true */
  cached: boolean;
  /** 缓存已存在多少秒 */
  cache_age: number;
  summary: CatalogSummary;
}

/**
 * 上游接入点（多上游 / 账号池分组）。
 *
 * `id === null && is_default` 那条是**默认上游**：来自环境变量 / 上游 config.json，
 * 不是数据库记录，所以它没有 id、也不可改不可删。
 */
export interface UpstreamEndpoint {
  id: number | null;
  name: string;
  base_url: string;
  /**
   * 上游凭据**不明文回传**（与 api_key / upstash.token 同规矩）：接口只给
   * 「有没有配」与脱敏值。编辑时留空即不修改。
   */
  has_key: boolean;
  api_key_masked: string;
  note: string;
  enabled: boolean;
  is_default: boolean;
  /**
   * 该分组的**本地账号目录**（绝对路径）：面板按它列账号 / 添号 / 移动账号。
   * 空串 = 该分组只用于密钥转发，不管账号。默认分组 = 部署时的 WB_AUTH_DIR。
   */
  auth_dir: string;
  /**
   * 该分组上游实例的容器名（可选）：面板「重启该分组」按它 docker restart。
   * 空串 = 不能从面板重启（账号文件的增删改由上游热加载自动收录）。
   */
  container: string;
  /** 有多少把密钥绑定在它上面（默认上游那行 = 未绑定上游的密钥数） */
  bound_keys: number;
  created_at?: number | null;
  updated_at?: number | null;
}

export interface ApiKey {
  id: number;
  name: string;
  prefix: string;
  enabled: boolean;
  expires_at: number | null;
  max_ips: number;
  ip_allowlist: string[];
  models: string[];
  /**
   * 版本归属：'cn' | 'global'，空串 = 不限制（两版都能调）。
   *
   * 空串是**存量密钥**的形态（该字段引入前创建的），保持其原有行为不变；
   * 新建密钥会跟随当前所在版本写入。
   */
  realm: 'cn' | 'global' | '';
  quota: number | null;
  used_tokens: number;
  /**
   * 积分额度与已用量（issue #27）：按上游返回的**真实扣费**（usage.credit）累计。
   *
   * 与 token 额度各自独立，任一超限即拒绝调用；0 = 不限。
   * 为什么不只按 token 限额：同样 1M token，便宜模型与贵模型的扣费能差几十倍，
   * 按 token 估不出实际花了多少积分（提需求的人遇到的正是这个问题）。
   */
  quota_credit: number;
  used_credit: number;
  /** 每日 token 限额：0 = 不限；与 quota 各自独立，任一超限即拒绝 */
  daily_quota: number;
  /** 今天（服务器本地日期）已用的 token，次日 0 点归零 */
  daily_used_tokens: number;
  /**
   * 绑定的上游接入点（多上游 / 分组隔离）；null = 默认上游。
   *
   * 为什么是可空 id 而不是「上游名字」：默认上游不是数据库里的一行
   * （见 server/upstreamsvc.py），空值本身就代表「走默认」这个合法状态。
   */
  upstream_id?: number | null;
  /**
   * 来源红包的 id；null = 手工建的。
   *
   * 密钥列表按它分成两个 tab：红包一次生成一批、额度零碎，与手工建的混在
   * 一起很难看（也从没人会去逐把编辑红包发出去的密钥）。
   */
  packet_id: number | null;
  created_at: number;
  last_used_at: number | null;
  /** 仅在创建时返回一次 */
  key?: string;
}

/**
 * 密钥导出结果（`POST /api/keys/export`）。
 *
 * 两个客户端的载荷载体不同，故用可选字段而不是联合类型：调用方按 `client`
 * 取值即可，避免为两个分支各写一份收窄逻辑。
 *   · ccswitch → `app_type` + `settings_config`
 *   · zcode    → `provider`（片段，含 providerRule 与 providerModelRules）
 */
export interface VersionCheckInfo {
  current_version: string;
  current_commit: string;
  latest_version: string;
  latest_tag: string;
  latest_commit: string;
  commit_message: string;
  commit_at: string;
  has_update: boolean;
  update_kind: 'version' | 'commit' | null;
  repo: string;
  repo_url: string;
  release_url: string;
  checked: boolean;
  checked_at: number;
  error: string;
}

export interface KeyExportResult {
  client: 'ccswitch' | 'zcode';
  /** 面板对外地址 + /v1，客户端实际要填的 base URL */
  base_url: string;
  realm: 'cn' | 'global';
  /** **网关口径**的模型 id（带 cn: / global: 前缀） */
  models: string[];
  name: string;
  app_type?: 'claude' | 'codex';
  settings_config?: Record<string, unknown>;
  provider?: Record<string, unknown>;
}

/**
 * 本机一键导入：单个客户端的可写状态（见 server/services/keyimport.py）。
 *
 * `running` 是**三态**：true / false / null，null = 探测不到。后端把 null 也
 * 当作"不能写"（fail-closed）：漏判的代价是写坏用户本机配置，误判的代价只是
 * 让用户改用导出，两者不对称。
 */
export interface KeyImportClientStatus {
  client: 'ccswitch' | 'zcode';
  /** 该客户端的配置文件是否存在 */
  installed: boolean;
  /** 是否正在运行；null = 探测不到 */
  running: boolean | null;
  /** 综合结论：现在能不能*直接写*（客户端没在跑时才为 true） */
  importable: boolean;
  /** 不能直写的原因；可写时为空串 */
  reason: '' | 'not_installed' | 'client_running' | 'cannot_detect';
  /** 会被写入的文件路径 */
  target: string;
  /**
   * 面板认得的可执行文件；null = 还没定位到（界面提示可点「自动检测」）。
   * 直写模式下要在写完后把客户端拉起来，靠的就是它。
   */
  exe: string | null;
  /** 上面那个路径是从哪认出来的：env / process / protocol / cache / registry / known-dir / scan */
  exe_source: string;
  /** 正在运行、但可以自动关闭（定位到了 exe）——界面要提前说清"会先替你关掉它" */
  needs_close: boolean;
  /** 本机支持客户端官方的 ccswitch:// 深链导入（首选路径：不用关客户端、不用改它的库） */
  deeplink: boolean;
}

export interface KeyImportStatus {
  /** 面板侧开关（WB_LOCAL_IMPORT），默认关 */
  enabled: boolean;
  /** 这次请求是否来自面板所在机器；false 时只能导出后手动导入 */
  local_caller: boolean;
  clients: KeyImportClientStatus[];
}

/**
 * 导入结果。**不含密钥**——服务端刻意不回显：配置已经落盘，没必要再把明文
 * 放进响应体（明文只该在「创建密钥」那一次出现）。
 */
export interface KeyImportResult {
  client: 'ccswitch' | 'zcode';
  app: '' | 'claude' | 'codex';
  realm: 'cn' | 'global';
  base_url: string;
  model_count: number;
  /**
   * 走的是哪条路：
   *  · `deeplink` = 把配置拼成客户端官方的 ccswitch:// 链接交给系统，
   *    由客户端自己弹确认框、自己入库（此时 `action` 是 `handed-off`）；
   *  · `direct`   = 面板直接改它的配置/数据库。
   */
  method: 'deeplink' | 'direct';
  /** created = 新增；updated = 更新了已有项；handed-off = 已交给客户端去导入 */
  action: 'created' | 'updated' | 'handed-off';
  provider_id: string;
  /** 实际写入的文件（深链模式下为空：面板没碰文件） */
  target: string;
  /** 写入前的备份（可据此回滚）；深链模式下为空 */
  backup: string;
  /** 直写模式才有的进程生命周期：是否被面板关掉/重新拉起 */
  lifecycle: {
    stopped: boolean;
    forced: boolean;
    /** null = 没关过（谈不上重开）；false = 关了但没拉起来 */
    restarted: boolean | null;
    exe: string;
  } | null;
  name?: string;
  app_type?: 'claude' | 'codex';
  /** 深链模式：真正接收这条链接的客户端可执行文件 */
  handler?: string;
}

/** 自动检测客户端位置的结果（面板的「自动检测」按钮）。 */
export interface KeyImportDetectResult {
  client: 'ccswitch' | 'zcode';
  found: boolean;
  exe: string | null;
  /** 从哪找到的；没找到时为空串。界面据此说明"是从注册表/扫描里认出来的" */
  source: '' | 'env' | 'process' | 'protocol' | 'cache' | 'registry'
    | 'known-dir' | 'scan';
}

/**
 * 管理面**作用域化 API Token**（见 docs/api-tokens.md）。
 *
 * 与上面那把网关密钥（`ApiKey`）是**两套东西**：`ApiKey` 只授权模型调用；
 * 本类型授权的是管理接口 `/api/*`，供脚本 / CI 免登录调用。
 */
export interface ApiToken {
  id: number;
  name: string;
  /** 明文前 12 字符，用于展示与识别（明文本身不会再回传） */
  prefix: string;
  /** 权限：只读 / 管理员（角色由它决定） */
  scope: 'readonly' | 'admin';
  enabled: boolean;
  /** 到期时刻（epoch 秒）；null = 永不过期 */
  expires_at: number | null;
  created_at: number;
  /** 创建者用户名（审计用） */
  created_by: string;
  last_used_at: number | null;
  last_used_ip: string | null;
}

/** 创建令牌的返回：比 ApiToken 多一个**仅此一次**的明文字段。 */
export interface CreatedApiToken extends ApiToken {
  token: string;
}

export interface RequestLog {
  id: number;
  ts: number;
  key_id: number | null;
  key_name: string | null;
  ip: string;
  model: string | null;
  mapped_model: string | null;
  /**
   * 思考强度（reasoning_effort）：客户端在请求体里**显式传的**档位
   * （low / medium / high / max…，不同模型档位不同）。
   *
   * null = 客户端没传（走模型默认档）或该字段上线前的历史记录——界面显示「—」。
   * 刻意不做推断：把「默认」写成某个具体档位，排查时会误判客户端行为
   * （例如以为客户端一直在要 max）。
   */
  effort: string | null;
  /**
   * 客户端渠道（issue #233）：按 User-Agent 归类（codex / vscode / cli / wb /
   * web / api / other / unknown）。
   *
   * 只用于排查「哪类客户端在把账号打进 429」，**不改变网关行为**。
   * null = 该列上线前的历史记录（界面显示「—」）。
   */
  channel: string | null;
  status: number;
  prompt_tokens: number;
  completion_tokens: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 这个模型没收录价目（glm / kimi / minimax…）或该行在功能上线前写入，
   * 界面显示「—」——不能显示 ¥0，那会被读成「这次调用免费」。
   */
  cost: number | null;
  latency_ms: number;
  /**
   * 首字延迟（毫秒）：从发起上游请求到收到第一个含正文的 delta。
   * null = 未采集（非流式请求，或升级前的历史记录）。
   * 与 latency_ms 的区别：latency_ms 含模型生成全部内容的耗时，回答越长越大，
   * 反映不出上游响应快慢；首字延迟才是「上游多久开始回话」。
   */
  first_token_ms: number | null;
  /**
   * 首帧延迟（毫秒，issue #493）：从发起上游请求到收到第一个**带负载的
   * `data:` 帧**。不区分 role / 推理 / 正文，与上游 TTFB 同口径。
   * null = 未采集（非流式请求、只有保活帧与 [DONE] 的空流、或升级前的旧记录）。
   *
   * 与 first_token_ms 并存的原因：后者要等到首个含正文或推理的 delta，
   * `effort=max` 推理阶段很长时两者能差上百秒。判断「建连/排队快慢」只能看
   * 这一列，否则会把「模型想了多久」误读成「上游多久开始回话」。
   * 注意 0 是合法值（同一秒内就回帧），判断缺失必须用 `!= null`。
   */
  first_frame_ms: number | null;
  /**
   * 提示词缓存的三段 token（issue #69）：上游（腾讯）在流式末帧 usage 里给。
   * **null = 上游没给这三个字段**（老上游），与「给了 0」不是一回事——
   * 后者代表这次请求确实没命中缓存。界面据此显示「—」而不是 0%。
   *
   * 前缀缓存是**按账号**存的，所以「换了号」与「没命中」常常一起出现，
   * 与下面那个 account 列对着看才有意义。
   */
  cache_hit_tokens: number | null;
  cache_miss_tokens: number | null;
  cache_write_tokens: number | null;
  ua: string | null;
  error: string | null;
  stream: boolean;
  /** 本次调用的真实扣费（上游 usage.credit）；null = 上游未返回，不是 0 */
  credit: number | null;
  /**
   * 本次实际用了哪个上游账号，形如 `昵称(uid8)`。
   *
   * 账号由上游决定、不在响应里回传，本端是**采集上游容器日志后按时间对回来的**，
   * 所以比请求本身晚几秒——刚打完的请求这一列可能还是 null（界面显示「—」，
   * 稍后刷新即有）。null 也可能是「日志已滚掉」或「上游没在跑容器」。
   */
  account: string | null;
}

export interface UsagePoint {
  day: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  /** 当日实际扣费合计 */
  credit: number;
  /** 按 DeepSeek 官方价估算的费用（元）；null = 这天没有可计价的调用 */
  cost: number | null;
  /** 这天里没计入费用的请求数 */
  unpriced_requests: number;
  /**
   * 当日失败请求数（4xx + 5xx 合计）。
   *
   * 单独来自 `request_logs` 而非用量汇总——后者只含有 token 或扣费的请求，
   * 被拒绝的调用与全池不可用（503，零 token）在里面根本不存在。所以这一项
   * 补上了「用量表天然看不到失败」的盲区。
   *
   * 可选：老版本后端不返回该字段，界面按 0 处理（不显示失败）。
   */
  failed?: number;
  /** 当日成功请求数（2xx，issue #369 第 3 点）；同样来自 request_logs。 */
  success?: number;
}

/**
 * 某一天**按小时**的用量（`/api/stats/hourly`）。
 *
 * 「今日」趋势图用：范围只有一天时按天聚合只会得到一根柱子（那正是用户反馈的
 * 「今日还是柱状图，不太对劲」）。与 `UsagePoint` **同源同口径** —— 小时表与
 * 按天表由同一处写入累计，所以图与页头卡片永远一致，清日志也不会打架。
 */
export interface UsageHourPoint {
  /** `YYYY-MM-DD` */
  day: string;
  /** 0-23（本地时区） */
  hour: number;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  credit: number;
  /** 该小时的失败请求数（来自请求日志，与 `UsagePoint.failed` 同一口径） */
  failed: number;
  /** 该小时的成功请求数（2xx） */
  success?: number;
}

/** 一天的积分收入 / 支出（`/api/stats/credits` 的 daily 项） */
export interface CreditsFlowPoint {
  day: string;
  /** 收入：余额增加流水（kind='credit'）当日合计 */
  income: number;
  /** 支出：调用实际扣费（usage.credit）当日合计 */
  expense: number;
  /** income - expense */
  net: number;
}

/**
 * 单日按小时桶（`days=1` 时后端额外返回，粒度规则与用量趋势图一致）。
 *
 * 固定 24 个桶补零：X 轴长度不随「今天走到几点」变化，图上不会因为还没到的
 * 时段而抖动。
 */
export interface CreditsFlowHourPoint {
  day: string;
  hour: number;
  income: number;
  expense: number;
  net: number;
}

/**
 * 积分收支统计。
 *
 * 收入与支出是**两套口径**（见后端 `credits_flow` 的说明）：收入是「余额比
 * 上次查询增加的部分」，按查询时刻归日，属于近似值；支出是每次调用的真实扣费，
 * 精确到请求。所以界面上必须分开标注，不能只拿「净额」下结论。
 */
export interface CreditsFlow {
  days: number;
  from: string;
  to: string;
  today: {income: number; expense: number; net: number};
  week: {income: number; expense: number; net: number};
  total: {income: number; expense: number; net: number};
  daily: CreditsFlowPoint[];
  /** 范围只有一天时为 hour（此时带 hourly），否则 day。旧后端不返回。 */
  granularity?: 'day' | 'hour';
  /** 24 个小时桶；仅 granularity === 'hour' 时存在。 */
  hourly?: CreditsFlowHourPoint[];
}

export interface AccountUsageRow {
  day: string;
  account: string;
  nickname: string;
  uid8: string;
  requests: number;
  tokens: number;
  credit: number;
  cost: number | null;
}

export interface AccountModelUsageRow {
  account: string;
  nickname: string;
  uid8: string;
  model: string;
  requests: number;
  tokens: number;
  credit: number;
  cost: number | null;
}

export interface AccountModelUsageResponse {
  items: AccountModelUsageRow[];
  total: number;
  truncated: boolean;
  from: string;
  to: string;
}

export interface AccountUsageResponse {
  items: AccountUsageRow[];
  total: number;
  truncated: boolean;
  from: string;
  to: string;
}

export interface UsageBreakdown {
  name: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  /** 该维度实际扣费合计 */
  credit: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 这个模型没收录价目（glm / kimi / minimax…）或全在该列上线前，
   * 界面显示「—」。**不是 0**：0 会被读成「免费」。
   */
  cost: number | null;
  /** 同一维度里没有计入费用的请求数（模型不在价目表 / 历史行） */
  unpriced_requests: number;
  /**
   * 输出速率（tokens/秒，issue #214）：按「生成耗时 = 总耗时 − 首字耗时」估算。
   * null / 缺省 = 没有可用样本（日志已清或该模型没成功请求），界面显示「—」。
   */
  tokens_per_sec?: number | null;
  /** 参与速率计算的请求条数（只覆盖日志保留期内的成功请求） */
  throughput_samples?: number;
}

/**
 * 实时指标（`GET /api/stats/realtime`）。
 *
 * 与 `StatsSummary` 那类累计值口径不同，界面上必须分组显示：
 * `inflight` / `capacity` 是**此刻**的瞬时值（来自上游 `/status`），上游不可达时
 * 整组缺失；`rpm_*` / `peaks` / `series` 来自本库 `request_logs`，只含已完成请求。
 */
export interface StatsRealtimeSeries {
  /** 窗口长度（秒） */
  window: number;
  /** 每个桶多少秒 */
  step: number;
  /** 窗口起点（epoch 秒，已对齐到 step 的整数倍） */
  start: number;
  end: number;
  /** 每个桶的请求数 */
  rpm: number[];
  /** 每个桶内的并发峰值 */
  concurrency: number[];
}

export interface StatsRealtimePeaks {
  concurrency: number;
  rpm: number;
  /** 参与计算的行数：0 表示这段时间没有任何已完成请求 */
  samples: number;
}

export interface StatsRealtime {
  /** 上游 `/status` 是否取到；false 时只有 rpm_* / peaks / series 有效 */
  available: boolean;
  /**
   * 客户端在途：面板正在处理、还没把响应写完的条数（含流式全过程、含排队）。
   * 与 `inflight`（上游槽位占用）是两个视角，界面上一个当主数字、一个当小字。
   */
  client_inflight?: number;
  /** 取不到上游时的原因（直接展示，服务端文案） */
  error?: string;
  days: number;
  updated_at: number;
  /** 最近 60 秒的请求数（即「此刻的 RPM」） */
  rpm_60: number;
  rpm_5m: number;
  rpm_3m: number;
  peaks: StatsRealtimePeaks;
  series: StatsRealtimeSeries;
  /** 以下仅在 available 时存在 */
  inflight?: number;
  busy_accounts?: number;
  accounts_total?: number;
  /** 国内版（`cn`）账号的单账号在途上限（`pool.max_in_flight`） */
  per_account_limit?: number;
  /** 国际版账号的单账号在途上限（`pool.max_in_flight_global`，不是全池上限） */
  per_account_limit_global?: number;
  /** 全池同时在途上限 = 各账号按 realm 取上限后求和 */
  /** 总在途上限；`null` = 不限（上游 `pool.max_in_flight` 为 0）。缺失 = 上游不可达。 */
  capacity?: number | null;
  full_accounts?: number;
  healthy?: number;
  sticky?: number;
}
export interface StatsSummary {
  today_requests: number;
  today_tokens: number;
  /** 实际扣费（上游 usage.credit 合计）；上游未返回该字段时恒为 0 */
  today_credit: number;
  week_credit: number;
  total_credit: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 该区间内没有任何可计价的调用（与「0 元」不同，界面显示「—」）。
   */
  today_cost: number | null;
  week_cost: number | null;
  total_cost: number | null;
  /** 同一区间内**没有**计入费用的请求数——有它才能说清金额只覆盖了一部分调用 */
  today_unpriced: number;
  week_unpriced: number;
  total_unpriced: number;
  /** 费用币种（目前只有 CNY） */
  cost_currency: string;
  week_requests: number;
  week_tokens: number;
  total_requests: number;
  total_tokens: number;
  active_keys: number;
  top_model: string | null;
  /**
   * 统计写入的健康状态。`ok: false` 时详情说明为什么可疑。
   *
   * 存在意义：统计是旁路写入（失败不影响转发），坏了以后界面看不出异常——
   * 数字只是停着不动，页面照常轮询。所以要把「今天有请求但统计为 0」这种
   * 组合显式报出来，而不是等用户自己发现。
   */
  /**
   * `logs_today` 是**本该累计用量**的今日调用数（服务端按与 `bump_usage`
   * 相同的条件统计）。界面用它拼译文，不要去正则解析 `detail` 那句中文——
   * 那样改文案会让译文静默失效（曾经如此）。
   */
  usage_health?: {ok: boolean; detail: string; logs_today?: number};
  /**
   * 失败请求数（4xx / 5xx 分档，今天与近 7 天）。
   *
   * 为什么不在 `today_requests` 里体现：那个数来自用量汇总，只含**成功**
   * 请求（有 token 或有扣费）。失败请求在汇总里完全不存在，于是界面上的
   * 「请求数」与趋势图都只反映成功量——全池中断那天看起来像「没有请求」。
   * 这一项把失败显式补出来。
   *
   * 可选：老版本后端不返回，界面按全 0 处理（不显示失败相关提示）。
   */
  failures?: {
    today_4xx: number;
    today_5xx: number;
    week_4xx: number;
    week_5xx: number;
  };
}

export interface IpRule {
  id: number;
  kind: 'allow' | 'deny';
  cidr: string;
  note: string;
  created_at: number;
}

export interface IpAccessLog {
  id: number;
  ts: number;
  ip: string;
  path: string;
  blocked: boolean;
  ua: string | null;
  /**
   * 拦截原因短码（issue #33）：missing_key / invalid_key / ip_blocked /
   * key_disabled / key_expired / quota_exhausted / daily_quota_exhausted / credit_quota_exhausted /
   * ip_not_allowed / too_many_ips / realm_mismatch / model_not_allowed /
   * rate_limited / key_auth_flood 等。
   *
   * `key_auth_flood` 不是「这一条被什么拦了」，而是一条**汇总标记**：同一个 IP
   * 在一分钟窗口内用无效/缺失密钥刷了太多次，后面的同类记录被折叠，这一行代表
   * 那批被折叠的请求（后端 `_auth_log_verdict`）。
   *
   * 稳定短码而非散文：展示侧按语言翻译，改文案不必迁移历史数据。
   * 存量记录为 null（那时没记原因），界面显示「未记录」。
   */
  reason?: string | null;
}

export interface SecurityConfig {
  enabled: boolean;
  mode: 'whitelist' | 'blacklist';
}

export interface UserItem {
  username: string;
  role: Role;
}

/** 一个套餐的到期时刻与它名下的可用额度 */
export interface CreditExpiry {
  /** 到期时刻（epoch 秒）。腾讯下发的是 UTC+8 墙钟，后端已换算成绝对时刻 */
  at: number;
  /** 该套餐当前的可用额度 */
  amount: number;
}

/** 积分查询来源：实时查询 or 命中 60 秒缓存 */
export interface CreditsMeta {
  cached: boolean;
  cache_age: number | null;
  message?: string;
  /** 各套餐到期时间，按到期时刻升序；只含仍有余额的套餐 */
  expiries?: CreditExpiry[];
}

export interface CheckinLog {
  id: number;
  ts: number;
  uid: string;
  nickname: string;
  /** 触发来源：manual 手动 / manual-batch 批量 / add 添加账号 / auto 上游自动 */
  source: string;
  /** 类型：checkin 签到 / keepalive 保活 */
  kind: string;
  success: boolean;
  code: number | null;
  message: string;
  /** true = 来自上游自动签到（采集器落库），false = 本端触发 */
  auto?: boolean;
}

/**
 * 成长任务一键执行的状态（调用上游自带的 scripts/task_runner.py）。
 *
 * 三种模式按**风险分级**，界面必须让用户看清区别：
 *   preview 只查询（dry-run，不发写请求）
 *   claim   只领已完成任务的奖励（幂等，不伪造行为）
 *   full    点亮 + 领奖（会伪造活跃上报，有风控风险，需二次确认）
 */

/** 签到记录分页返回 */
export interface CheckinLogPage {
  items: CheckinLog[];
  /** 当前筛选下的总条数（本端触发 + 上游自动） */
  total: number;
  /** 其中本端触发的条数 */
  local_total?: number;
  /** 其中上游自动签到的条数 */
  auto_total?: number;
}

/**
 * GitHub 镜像（issue #216）：国内机器直连 GitHub 超时时，用加速服务取
 * Release 元信息与发布包。走镜像时**不会**发送 GitHub Token。
 */
/**
 * 账号列的自诊断（issue #232）。
 *
 * 请求日志的「账号」来自上游运行日志回填，面板转发时并不知道用了哪个号。
 * 这一列空的时候有四种完全不同的原因，后端把事实与判断依据一起返回。
 */
export interface AccountBackfillInfo {
  /** native = 日志文件；docker = docker logs；systemd = journal */
  mode: 'native' | 'docker' | 'systemd';
  /** native 是文件路径，docker 是容器名，systemd 是 unit 名 */
  source: string;
  /** 最近一次采集的时刻（epoch 秒，0 = 还没跑过） */
  checked_at: number;
  /** 那次读到的日志行数 */
  lines: number;
  /** 解析出的请求行数 */
  parsed: number;
  /** 成功回填到本地请求记录的行数 */
  filled: number;
  /** 采集抛出的异常原文（空 = 没有异常） */
  error: string;
  /** native: 日志文件是否存在；docker: 能否操作 docker */
  exists: boolean;
  /** native 的日志文件大小（字节） */
  size?: number;
  /** 人读的判断结论；空串表示当前没有异常 */
  hint: string;
}

/**
 * 网关数据面 CORS（issue #445）。
 *
 * 与 `WB_CORS_ORIGINS`（管理面 `/api/*`，Cookie 会话）是**两套**东西：
 * 这里管 `/v1`、`/v2`，鉴权走 Bearer，所以允许 `*`。
 */
export interface GatewayCors {
  enabled: boolean;
  /** 来源白名单；`*` = 任意，`null` = file:// 页面的字面量来源 */
  origins: string[];
  /** 预检结果缓存秒数（0 = 不缓存） */
  max_age: number;
  /** 条数上限（超过时保存会被拒） */
  max_origins: number;
  /** 本配置作用的路径前缀 */
  prefixes: string[];
  /** 管理面来源（`WB_CORS_ORIGINS`，只读展示） */
  admin_origins: string[];
}

export interface Page<T> {
  total: number;
  items: T[];
}

/* ── 聊天测试台 ─────────────────────────────────────── */

export interface PlaygroundModel {
  id: string;
  name: string;
  /** 支持的推理档位；空数组 = 该模型不支持调整 */
  efforts: string[];
  series: string;
}

export interface PlaygroundModels {
  models: PlaygroundModel[];
  source: CatalogSourceKind;
  source_label: string;
}

/* ── 管理端审计日志 ─────────────────────────────────── */

export interface AuditLog {
  id: number;
  ts: number;
  /** 操作者用户名（anonymous 表示未认证） */
  actor: string;
  /** login / login_failed / update_user / delete_user ... */
  action: string;
  target: string;
  detail: string;
  ip: string;
}

export interface AuditLogPage {
  items: AuditLog[];
  total: number;
}



/* ── 红包：一次建一批带额度的密钥，管理员自己分发 ──────────
 * 见 server/redpacket.py 的模块说明（为什么不做领取页/分享码）。 */

/**
 * 额度类别。两者**限制的对象不同**，不只是单位不同：
 * credit 限制上游返回的真实扣费（口径准）；token 限制 token 总数（直观）。
 */
export type RedPacketKind = 'credit' | 'token';

/** 分配方式：lucky = 拼手气（有人多有人少），even = 均分 */
export type RedPacketMode = 'lucky' | 'even';

export interface RedPacket {
  id: number;
  title: string;
  quota_kind: RedPacketKind;
  total_amount: number;
  shares: number;
  mode: RedPacketMode;
  /**
   * 限定的模型范围。**token 红包非空、积分红包恒为空**（两类规则相反，见
   * server/redpacket.py 的 validate）：token 是「量」与模型强相关，
   * 积分是「钱」任何模型都能用。
   */
  models: string[];
  /**
   * 抽奖码 —— 拼出分享链接用。**它是凭据**：拿到就能抽走一份，
   * 所以只在管理端接口下发，不要贴到公开场合。
   */
  code: string;
  created_by: string;
  created_at: number;
  expires_at: number;
  /** 已被抽走的份数（抽奖式红包看的就是这个进度） */
  claimed: number;
  /** 整批都已停用 = 已收回（部分停用不算，那种情况去密钥页看单把） */
  revoked: boolean;
}

/** 红包里的一份（= 一个密钥）。**不含明文** —— 库里只有哈希。 */
export interface RedPacketItem {
  key_id: number;
  prefix: string;
  amount: number;
  enabled: boolean;
  used_tokens: number;
  used_credit: number;
}

export interface RedPacketDetail extends RedPacket {
  items: RedPacketItem[];
}

/**
 * 创建红包的结果：含**明文 key**，且**仅此一次**（与 keyApi.create 同理）。
 *
 * 界面上必须提示「离开后无法再看到」并提供复制/导出 —— 这是「直接发 key」
 * 方案的固有代价，不是缺陷。
 */
/** 抽奖页的元信息。**不含密钥** —— 没点「开启」之前不该能拿到。 */
export interface ClaimInfo {
  title: string;
  quota_kind: RedPacketKind;
  shares: number;
  /** 还剩几份 */
  left: number;
  models: string[];
  expires_at: number;
  expired: boolean;
  /** 本机（IP）是不是已经抽过了 */
  claimed: boolean;
  /**
   * 本机领到的那一份（没领过时为 null）。
   *
   * 第二次打开时会**直接展示**：关掉弹窗才想起没存密钥是很常见的，而明文
   * 只显示那一次 —— 刷新就能找回来，比「请联系发红包的人」有用。
   * 代价是同一 NAT 出口下的人能看到彼此的那份（红包的熟人场景下可接受）。
   */
  my_amount: number | null;
  my_key: string | null;
}

/** 抽到的那一份。`key` 是**明文**，只在抽的这一刻返回。 */
export interface DrawResult {
  amount: number;
  quota_kind: RedPacketKind;
  models: string[];
  key: string;
  expires_at: number;
}

export interface CreatedRedPacket {
  id: number;
  title: string;
  quota_kind: RedPacketKind;
  total_amount: number;
  shares: number;
  mode: RedPacketMode;
  /** 同上：token 红包非空、积分红包恒为空 */
  models: string[];
  /** 抽奖码 —— 拼分享链接用（仅此一次能拿到，之后详情接口还会给） */
  code: string;
  created_at: number;
  expires_at: number;
  keys: ApiKey[];
}

/* ── PostgreSQL 异地备份（设置 → 数据备份）────────────── */

/**
 * 连接配置。密码在读取时恒为掩码（`********`），保存时原样回传表示「不改动」——
 * 见 `server/services/pgsync.py` 的 merge_form。
 */
export interface PgSyncConfig {
  /** 是否开启定时自动备份 */
  enabled: boolean;
  host: string;
  port: number;
  dbname: string;
  user: string;
  password: string;
  /** libpq 的 sslmode；prefer 是默认值，不写进连接串 */
  sslmode: string;
  /** 自动备份间隔（分钟）；0 = 只手动 */
  interval_minutes: number;
  /** 恢复前是否自动备份本地库 */
  keep_local_backup: boolean;
  /** 上次导出完成的时刻（0 = 从未） */
  last_export_at: number;
  /** 上次恢复完成的时刻（0 = 从未） */
  last_import_at: number;
}

export interface PgSyncLogLine {
  ts: number;
  level: string;
  text: string;
}

export interface PgSyncStatus {
  running: boolean;
  /** 空串 = 从未跑过 */
  kind: '' | 'export' | 'import';
  /** null = 未运行过 */
  ok: boolean | null;
  step: string;
  /** 0-100 */
  percent: number;
  tables_total: number;
  tables_done: number;
  rows: number;
  logs: PgSyncLogLine[];
  started_at: number;
  finished_at: number;
}

export interface PgSyncConfigResponse {
  config: PgSyncConfig;
  status: PgSyncStatus;
}

export interface PgSyncTestResult {
  ok: boolean;
  message: string;
  server_version?: string;
}

/* ── 数据库维护（设置 → 数据备份，issue #492 第二步）──── */

/** 服务端固定统计的几张主要表；不存在时后端返回 0。 */
export interface DatabaseTableCounts {
  request_logs: number;
  tap_turns: number;
  checkin_logs: number;
  account_risk_events: number;
  task_logs: number;
}

/**
 * 最近一次维护结果。`kind='prune'` 是周期清理，`kind='compact'` 是手动压缩；
 * `ok=false` 时带 `error`（原库未被替换）。
 */
export interface DatabaseMaintenanceLast {
  kind: 'prune' | 'compact' | string;
  at: number;
  ok: boolean;
  before_bytes?: number;
  after_bytes?: number;
  saved_bytes?: number;
  duration_ms?: number;
  removed?: number;
  error?: string;
}

export interface DatabaseStatus {
  db_bytes: number;
  wal_bytes: number;
  shm_bytes: number;
  tables: DatabaseTableCounts;
  last: DatabaseMaintenanceLast | null;
}

export interface DatabaseCompactResult {
  ok: boolean;
  before_bytes: number;
  after_bytes: number;
  saved_bytes: number;
  duration_ms: number;
}

/* ── 页面监控（watchdog）──────────────────────────────── */

/* ── 计费价目（issue #380）──────────────────────────────── */
export interface PricingModelRate {
  cache_hit?: {peak?: number; off_peak?: number};
  cache_miss?: {peak?: number; off_peak?: number};
  output?: {peak?: number; off_peak?: number};
}

export interface PricingVersion {
  effective_from: string;
  verified_at: string;
  source: string;
  source_note?: string;
  holiday_source?: string;
  models: Record<string, PricingModelRate & {label?: string}>;
  peak_windows: number[][];
  peak_days: number[];
  holiday_years: string[];
  /** 是否是管理员自己覆盖的版本（不是随版本分发的那份） */
  overridden: boolean;
  /** 距上次核对官方价目的天数；null = 没写核验日期 */
  age_days: number | null;
}

/**
 * 价目表状态。
 *
 * `missing_holiday_years` 非空表示**节假日安排缺这一年**：那段时间的高峰判定
 * 会退化成「只看周几」，节假日里本来该按空闲价算的调用会被按高峰价计（高估一倍）。
 */
export interface PricingInfo {
  currency: string;
  money_unit: string;
  versions: PricingVersion[];
  active: Record<string, unknown> | null;
  is_peak_now: boolean;
  override: Record<string, unknown> | null;
  has_override: boolean;
  missing_holiday_years: number[];
  stale_after_days: number;
  aliases: Record<string, string>;
  priced_models: string[];
}

/* ── 调用抓包（Trace Tap，见 docs/api-traffic-tap.md）──────────────────
 *
 * 与请求日志（`RequestLog`）是两套数据：那边的每一行只是**计量**，
 * 这里的每一行是**证据** —— 完整请求体、完整响应、重建后的模型输出。
 */

/** 抓包开关与容量。 */
export interface TapConfig {
  enabled: boolean;
  /** 单条请求/响应的存储上限（字节），超出即截断并标记。 */
  max_body: number;
  /** 保留天数。 */
  retention_days: number;
  /** 会话数上限。 */
  max_sessions: number;
}

export interface TapStats {
  sessions: number;
  turns: number;
  prompt_tokens: number;
  completion_tokens: number;
  first_at: number | null;
  last_at: number | null;
}

export interface TapConfigResponse {
  config: TapConfig;
  stats: TapStats;
}

/** 一次 agent 任务（按 system + 首条 user 消息的指纹归并）。 */
export interface TapSession {
  id: number;
  fingerprint: string;
  key_id: number | null;
  key_name: string | null;
  client: string | null;
  /** 原始 UA。`client` 是从它派生的分类，版本号也从这里取。 */
  client_ua?: string | null;
  /** `main` = 一轮对话；`title` 等 = 辅助调用（会话标题生成），属于某条主会话。 */
  kind: string;
  /** 辅助调用所属的主会话 id。 */
  parent_id: number | null;
  /** 这条主会话底下挂了几次辅助调用（标题 / 压缩）。 */
  aux_count?: number;
  /** 客户端说的协议：chat / anthropic / responses。 */
  protocol: string;
  model: string | null;
  started_at: number;
  updated_at: number;
  turns: number;
  prompt_tokens: number;
  completion_tokens: number;
}

/** 会话里的一轮（详情列表项，不含正文）。 */
export interface TapTurnBrief {
  id: number;
  seq: number;
  ts: number;
  status: number | null;
  stream: boolean;
  latency_ms: number | null;
  first_token_ms: number | null;
  model: string | null;
  mapped_model: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  cache_hit_tokens: number | null;
  cache_miss_tokens: number | null;
  cost: number | null;
  error: string | null;
  truncated: boolean;
  protocol: string | null;
  request_bytes: number;
  response_bytes: number;
}

export interface TapSessionDetail extends TapSession {
  items: TapTurnBrief[];
  /** 挂在它名下的辅助调用（点一下可跳转）。 */
  aux?: {id: number; kind: string; ts: number; model: string | null}[];
}

/** 请求体的结构摘要（后端现算，不落库）。 */
export interface TapTurnSummary {
  messages: number;
  roles: Record<string, number>;
  tools: number;
  system_chars: number;
  tool_names: string[];
}

export interface TapToolCall {
  id: string;
  name: string;
  arguments: string;
}

/** 流式响应重建的结果。 */
export interface TapRecon {
  text: string;
  reasoning: string;
  tool_calls: TapToolCall[];
  finish?: string | null;
  events?: number;
  done?: boolean;
}

/** 一轮完整内容。 */
export interface TapTurn extends Omit<TapTurnBrief, 'request_bytes' | 'response_bytes'> {
  session_id: number;
  path: string | null;
  request: Record<string, unknown> | null;
  /** false = 被截断或格式异常，只能看原文（`request_raw`）。 */
  request_ok: boolean;
  request_raw: string | null;
  response: unknown;
  response_ok: boolean;
  response_raw: string | null;
  recon: TapRecon;
  usage: Record<string, unknown>;
  summary: TapTurnSummary;

  /* ── 两端视角 ────────────────────────────────────────────────
   *
   * 一次调用有两份请求、两份响应，缺哪一份都排不了「网关/转换层改了什么」：
   *   · 请求：`request.body` 是客户端**原样**发的，`request.upstream_body`
   *     是网关改写后发往上游的；
   *   · 响应：`upstream_*` 是网关卡在上游与客户端中间看到的原文，
   *     `client_*` 是客户端手里真正收到的那份。
   *
   * 对 Chat 协议两者相同（透传），`passthrough` 为 true。
   */
  upstream_response: unknown;
  upstream_response_ok: boolean;
  upstream_recon: TapRecon;
  client_response: unknown;
  client_response_ok: boolean;
  /** 客户端视角无法解析成 JSON 时的原文（流式或已截断）。 */
  client_response_raw: string | null;
  client_recon: TapRecon | null;
  passthrough: boolean;
  client_protocol: string;
  /** 关联键：网关发往上游时带的 X-Trace-ID（对账用）。NULL = 老记录。 */
  trace_id?: string | null;
}

/** 两轮请求的结构化差异（claude-tap 的 diff 视图）。 */
export interface TapDiff {
  before: {id: number; seq: number; ts: number; model: string | null};
  after: {id: number; seq: number; ts: number; model: string | null};
  params: {key: string; before: string | null; after: string | null}[];
  system: {
    changed: boolean;
    before_chars: number;
    after_chars: number;
    before: string;
    after: string;
  };
  messages: {
    before_total: number;
    after_total: number;
    common: number;
    added: {index: number; role: string; preview: string; chars: number}[];
    removed: {index: number; role: string; preview: string}[];
    changed: {index: number; role: string; before: string; after: string}[];
  };
  tools: {
    added: string[];
    removed: string[];
    changed: {name: string; before: string; after: string}[];
  };
  summary: {
    params: number;
    system: number;
    added: number;
    removed: number;
    changed: number;
    tools: number;
  };
  /**
   * true = 两轮请求体都被截断，这次比的是**摘要**（逐条消息的角色 + 内容哈希），
   * 而不是请求体全文 —— 截断会把两轮切在同一位置，比前缀必然「完全一致」。
   */
  from_digest?: boolean;
}
