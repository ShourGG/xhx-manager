# 更新日志

## v1.2.12（2026-12-11）

### 事件循环去阻塞与高并发 TPS / SQLite 写入深度优化
- **全协议异步落库与抓包快路径短路**：新增 `gateway._arecord` 与 `gateway._acapture`（内置 `config.shield_cancel()` 保护与 `asyncio.to_thread` 下沉），`/v1/chat/completions`、`/v2/chat/completions`、`/v1/models`、`/v1/responses`、`/responses`、`/v1/messages` 与 `/api/playground/chat` 全部异步入口改为 `await _arecord(...)`；新增 `gateway._should_capture()` 快路径，在默认未开启 Trace Tap 抓包且未打桩时彻底跳过 `asyncio.to_thread` 调度与 `raw_stream.text()` 字符串拼接，消除请求收尾阶段的事件循环阻塞。
- **SQLite 事务合并、嵌套保存点与 `settings` 强一致内存缓存**：`db.connect()` 显式启用 `timeout=10.0` 与 `PRAGMA busy_timeout=10000`；新增可重入 `db.transaction()` 与嵌套 `db.savepoint()`，将单次 `gateway._record` 原先最多 7 次独立提交合并为 **1 次原子提交**（同时保留日志与用量两段 savepoint 故障隔离，且达到清理阈值时将 `_prune_request_logs()` 推迟到提交后执行）；`keysvc.touch()` 将最多 4 条独立 `UPDATE api_keys` 合并为单条 SQL；`db.get_setting()` 引入基于 `(DB_PATH, id(conn), _settings_write_seq)` 失效的强一致内存缓存（返回独立 `json.loads` 对象防调用方污染，任意 `settings` 写 SQL 或连接切换立即失效）。
- **账号池热路径缓存、无封禁 O(1) 短路与选号计数合并刷盘**：`xhxaccounts.model_unavailable_everywhere()` 在无有效模型封禁时 0 SQL 内存短路；基于 `_accounts_write_seq` 维护强一致候选号池内存缓存，异步事件循环下 `pick()` 原地更新 LRU 时间戳并在内存累积 `requests` 计数，以 2 秒窗口批量合并刷入 SQLite（同步环境、`all_raw()`/`get()`/`get_by_uid()`/`delete()` 与应用停机 `lifespan` 均自动即时排空，零丢账且任何原生 `xhx_accounts` 写 SQL 立即刷新缓存）。
- **`v1` 合成流分批收敛与 `httpcore` 连接池参数调优**：将 `XHX_SYNTH_PACE_MS` 默认值调整为 `2ms` 并新增 `XHX_SYNTH_MAX_BATCHES`（默认 `3` 批），在保持多 TCP 包流式形态、避免下游 single-chunk 质检误判的同时将主循环重排队次数降低 70%+；收敛出站连接池默认参数为 `XHX_KEEPALIVE=45`、`XHX_POOL_MAX_CONNECTIONS=520`、`XHX_POOL_MAX_KEEPALIVE=64`。

## v1.2.11（2026-12-11）

### 透出官方隐藏模型与面板模型中心展示修复
- **透出小浣熊官方 `visible: false` 隐藏模型（`XHX_INCLUDE_HIDDEN_MODELS=1` 默认开启）**：`xhx.model_catalog` 新增 `include_hidden` 参数并默认透出上游目录中标记为 `visible: false` 的隐藏模型（设 `XHX_INCLUDE_HIDDEN_MODELS=0` 可恢复隐藏），同时自动识别各分类 `default_model` / `default_models` 标注 `is_default=True`；`modelcatalog._build` 按「可见模型在前、隐藏模型在后、`Office-Raccoon-Default` 置底」稳定排序，`/api/model-catalog` 与 `/v1/models` 同步可见。
- **修复模型中心多模态、限免、纯推理与促销说明展示**：`modelcatalog.decorate` 补齐 `hidden`、`is_default`、`billing_status_note`、`native_modality`（依据 `vision` tag 准确区分 `multimodal` / `text`，消除原先全部显示「待核实」的问题）及 `native_modality_source`；当 `billing_status == 'limited_free'` 或倍率为 `0` 时自动追加 `限时免费` tag，`hidden` 模型追加 `hidden` tag；修正 `only_reasoning` 恒为 `False`（小浣熊 `can_disable=false` 表示强制带思考同时输出正文，不再误标为「仅推理」）；`summarize()` 补充 `hidden` 与 `free` 统计。
- **模型中心筛选与多语言补全**：`isFreeModel` 扩展支持 `billing_status === 'limited_free'` 与 `x0` / `x0.0` 倍率（严防 `x0.2` / `x0.25` 误判）；模型中心新增「限时免费」「隐藏」筛选胶囊、可用模型统计卡隐藏数量副文案、限免翠绿徽章与 `billing_status_note` 促销说明、琥珀色「隐藏」徽章，以及 `商汤 SenseNova` / `通义千问 Qwen` / `小浣熊` 系列配色与 5 语言（`zh-CN / zh-TW / en / ja / ko`）本地化文案。

## v1.2.10（2026-12-10）

### 断连轮询降耗：晚高峰单核 CPU 打满、首字延迟 75~140s 的根因修复
- **`BaseHTTPMiddleware` 全部改写为纯 ASGI 中间件**：`@app.middleware('http')` 的 `cache_headers`（缓存头 / 安全头 / 会话续期）与 `limit_api_body`（`/api/*` Content-Length 413）分别改写为 `SecurityHeadersMiddleware`、`ApiContentLengthLimitMiddleware`，注册位置与行为逐项不变。此前每次 `request.is_disconnected()` 都要穿过两层 `BaseHTTPMiddleware.receive_or_disconnect`，各新建一个 anyio `TaskGroup` + 2 个任务 + `CancelScope`（线上 py-spy 实测占主线程 49.3%）；改写后单次调用 361µs → 53µs、TaskGroup 新建 2 → 0，同时每个请求不再被转成内存流二次转发。
- **去掉 `DisconnectAwareByteReader` 逐 chunk 断连检查**：流式阶段 Starlette `StreamingResponse` 自带 `listen_for_disconnect`，客户端一断就取消生成器，由 v1.2.9 的 `shield_cancel` 清理链路回收上游；逐块再查一次纯属冗余（占主线程 15.5%）。`/v1/messages` 的逐块检查同步改为按间隔节流。
- **新增 `XHX_DISCONNECT_POLL_INTERVAL`（默认 5.0s，原硬编码 1.0s）**：`await_with_disconnect`（响应头前）与 `DisconnectAwareByteReader`（流式静默期）共用。断连止损 / 499 记账语义不变：流式断连仍由 `listen_for_disconnect` 秒级发现，非流式在「间隔 + 少量时间」内取消上游并记 `499 client disconnected`。
- 纯 ASGI 后 `StaticGzipMiddleware` 的 `minimum_size` 对非流式小响应恢复生效（如 `/_next/static/*` 的 404 JSON 不再被压缩）。

## v1.2.9（2026-12-09）

### 根治客户端断连 `anyio` 取消作用域截断引发的 `httpx` 连接池 `ACTIVE` 泄漏死锁
- **独立上下文异步任务与 `anyio` 取消屏蔽清理（根治 500 槽位耗尽与 `asynchronous generator is already running`）**：新增 `config.spawn_detached_task()`（以独立 `contextvars.Context()` 启动内部读取与合成流任务，阻断外层 Starlette `anyio` `CancelScope` 穿透误杀 `httpcore` 内部 `anyio.Lock`）与 `config.shield_cancel()`（`anyio.CancelScope(shield=True)`）；全面加固 `DisconnectAwareByteReader`、`await_with_disconnect`、`GuardedStreamingResponse`（覆盖生成器未首次迭代即断连场景）、`_GenStream`、`_synth_stream`、`_wrap_v2_sse`、`_office` 以及 `/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/api/playground/chat` 的 `finally` 清理链路，确保内部读取任务 100% 退出后再关闭异步生成器与底层 `httpx.Response`，彻底消除 `499` 客户端断连后的孤儿 `ACTIVE` 连接与 `CLOSE-WAIT` 套接字堆积。
- **补齐 `_chat_timeout()` 连接池排队超时（`XHX_POOL_TIMEOUT=15s`）并阻断 `PoolTimeout` 无效换号重试**：修复 `xhx._chat_timeout()` 未显式指定 `pool` 超时而隐式继承 `XHX_CHAT_TIMEOUT=600s` 的隐患（现显式配置 `pool=15.0s, write=120.0s`）；在 `_v1_call` 与 `_v2_stream` 的 `TransportError` 换号重试条件中显式排除 `httpx.PoolTimeout`，本机连接池满载时立即快速失败返回 `502` 而不再空转重试 3 次。
- **连接池孤儿 `ACTIVE` 连接自愈保险丝（Defense-in-Depth）**：新增 `config.reap_orphan_pool_connections()`，在周期性巡检及捕获 `httpx.PoolTimeout` 时自动扫描并关闭已脱离 `_requests` 队列却仍滞留在非 `IDLE`/`CLOSED` 态的孤儿连接。

## v1.2.8（2026-12-09）

### 模型级并发舱壁零泄漏重构与合成流延迟选号归属修复
- **自研零泄漏 `_ModelBulkhead` 槽位控制器（根治 Python 3.12 `wait_for(sem.acquire())` 同 tick 取消/超时漏槽位）**：彻底弃用标准库 `asyncio.Semaphore` + `asyncio.wait_for`，改用单线程事件循环下显式所有权移交的 `_ModelBulkhead`（空闲无排队时同步加计数零 `await` 断点；排队唤醒与外层 `task.cancel()` 同 tick 碰撞时由 `except BaseException` 守卫立即原子转交槽位给下一存活 waiter 或归还 `_active`），消除高并发 `499` 客户端断连与排队超时并发交织时的信号量永久归零死锁。
- **调优 `XHX_MODEL_QUEUE_TIMEOUT` 默认值为 `35s`（低于 `XHX_SYNTH_COMMIT_AFTER=45s`）**：模型级并发舱壁排队超时现默认在 `v1` 合成流提前提交 `HTTP 200` 保活响应头之前触发，确保下游负载均衡与网关按真实 `HTTP 429 rate_limit_exceeded` 状态码换路重试或限流，不再落入流内错误帧。
- **修复 `_synth_stream` 超过 `COMMIT_AFTER` 后延迟选号或换号重试的 `x-upstream-account` 回填**：将已构造的 `httpx.Response` 引用挂载至 `track`，当 `_v1_call` 在 `COMMIT_AFTER` 之后才结束排队选上账号或中途换号重试时，实时同步更新 `resp.headers['x-upstream-account']`，确保外层 `/v1/responses` 与 `/v1/chat/completions` 在流结束 `finally` 落库时 100% 记录真实账号归属。

## v1.2.7（2026-12-09）

### 模型级并发舱壁、客户端断连秒级止损与路由/风控加固
- **去特征化默认出站 `User-Agent` 与收紧 `v2` 单号并发（`XHX_V2_MAX_IN_FLIGHT=1`）**：默认出站 `XHX_USER_AGENT` 调整为标准桌面 Chrome 浏览器 UA（仍支持环境变量覆盖），消除自定义 UA 特征；`XHX_V2_MAX_IN_FLIGHT` 默认值由 `2` 收紧为 `1`，降低单账号原生流并发撞 `[200109]` 的概率，超出部分自动平滑溢出走 `v1`。
- **`llm/v1` 模型级并发舱壁排队与 `_GenStream` 未消费关闭防泄漏**：新增 `XHX_MODEL_CONCURRENCY`（逗号分隔的 `模型子串:最大在途并发数`，如 `kimi-k3:65`，默认空串不限制）与 `XHX_MODEL_QUEUE_TIMEOUT`（默认 `120s`），在 `_v1_call` 选号前按事件循环隔离的信号量排队限流（超时返回 `429 rate_limit_exceeded`，且绝不阻塞 `_v2_stream` 原生流）；为 `_GenStream` 增加幂等 `on_close` 清理钩子，确保 `_wrap_v2_sse`、`_office` 与 `_synth_stream` 即使在下游首次拉取 chunk 前直接 `aclose()` 也必定关闭底层响应、取消后台任务并释放账号 `_in_flight` 计数。
- **客户端断连秒级止损（`< 1s` 轮询）与 `/v1/responses` 账号归属及 `499` 状态码修正**：补齐 `/v1/responses` 非流式、开流前错误及流式收尾 3 处 `request_logs.account` 归属记录；在 `/v1/responses` 与 `/v1/chat/completions` 等待上游响应头及流式等待下一 chunk 超过 `1.0s` 时按 `1.0s` 间隔检测 `request.is_disconnected()`，客户端断开后立即取消上游协程并释放连接、账号与舱壁槽位，未产出真实内容即断连的请求统一按 `499`（`client disconnected`）记账而不再误记为 `0 token` 假 `200`。
- **修复未知 `POST /v1/*` 命中 SPA 兜底路由误报 `405`**：`_json_http_error` 在 `/v1/`、`/v2/` 路径触发 `405` 且 `Allow` 仅含 `GET`/`HEAD`、同时无对应真实 API 路由时（如 `POST /v1/embeddings`、`POST /v1/completions` 落到 `GET /{full_path:path}` 静态兜底），统一返回 `404 not_found` JSON，保留真实网关路径方法错误（如 `DELETE /v1/chat/completions`、`PUT /v1/models`）返回 `405 method_not_allowed`。

## v1.2.6（2026-12-09）

### 协议转换层与原生流长思考保活加固
- **`/v1/responses` 与 `/v1/messages` 流式协议转换层保活帧透传**：将上游 `v1` 合成流等待期间下发的空 `delta` 保活帧（及持续无新增下游事件时的间隔心跳）与上游 `:` SSE 注释保活帧统一向下游透传为标准 `: keep-alive\n\n` 注释帧，消除超长上下文或深度思考场景下协议转换层静默吞帧导致的下游反代/网关流数据间隔超时 `502`，且不写入转换后的客户端抓包流、不干扰标准事件序列与内容空闲看门狗。
- **`llm/v2` 原生 SSE 流静默期行边界安全心跳**：`_wrap_v2_sse` 改用不取消底层迭代器的 `asyncio.wait` 轮询，当上游长思考或大上下文预填充静默超过 `HEARTBEAT_EVERY` 且当前处于完整行边界（`at_line_start=True`）时自动下发 `: keep-alive\n\n` 保活帧，绝不在未换行的半行 TCP 分片中间插帧破坏 JSON 结构。

## v1.2.5（2026-12-09）

### 救援会话隔离、按模型分流真流与合成流平滑切片
- **内容救援 Step 4 会话级隔离（阻断跨会话 `sys_key` 污染）**：`rescue.remember_for_body` 现仅允许 100% 无损的 Step 2（`system` 按句拆分）写入全局 `sys_key`；会替换 `system` 提示词的破坏性 Step 4 改为优先写入会话级 `conv_key`，仅作用于触发该救援的当前会话自身，避免共享相同 `system + tools` 的其他独立会话被静默替换系统提示词或丢失前缀 KV 缓存。
- **支持按模型分流开启原生流（`XHX_AUTO_STREAM_MODELS`）**：新增环境变量 `XHX_AUTO_STREAM_MODELS`（逗号分隔的模型名匹配子串，默认空串）；当全局流式策略为 `v1` 时，命中匹配子串的模型（例如 `kimi-k3`）自动升级为 `auto`（优先走 `llm/v2` 原生 SSE 流式输出，受限时无感降级 `v1`），其余未命中模型保持 `v1` 通道。
- **`v1` 合成流短回复自适应切片与分批平滑异步下发（`XHX_SYNTH_PACE_MS`）**：`synth_frames` 针对 `<= 96` 字符的短回复自动缩小切片步长以拆分为多个独立的 `delta.content` 增量帧（消除短文本仅产出单 chunk 的假流特征），针对 `> 8192` 字符长文本放大至 `128` 字符步长降低序列化开销；`_synth_stream` 新增 `_paced_iter` 分批异步下发（默认间隔 `XHX_SYNTH_PACE_MS=8` 毫秒，最多 10 个微小批次，`0` 为关闭等待），使下游客户端接收到渐进的多包 SSE 流。

## v1.2.4（2026-12-08）

### Kimi K3 参数与多模态分块兼容兜底
- **`sn-kimi-k3` `presence_penalty` 兼容归一**：在 `temperature=1`、`top_p=0.95`、`frequency_penalty=0` 基础上补充将非零 `presence_penalty` 归一为 `0`，消除上游 `invalid presence_penalty: only 0 is allowed for this model` 报错。
- **`sn-kimi-k3` `reasoning_effort` 档位映射**：针对上游 Kimi K3 仅接受 `low` / `high` / `max` 的限制，自动将 OpenAI 风格的 `minimal` → `low`、`medium` → `high`、`xhigh` → `max`；当传 `none` 时移除 `reasoning_effort` 并在未显式指定 `thinking` 时转为 `thinking={"type": "disabled"}`（非 Kimi 模型保持原样透传）。
- **多模态 `content` 分块无损归一与空文本块清洗**：在 `/v1/chat/completions` 小浣熊适配层将混入的 Responses 风格 `input_text` 分块无损转换为标准 `text` 分块（解决 `Content parts only support text, image_url and video_url`），并在多块内容（如图文混排）中自动剔除纯空串文本块 `{"type": "text", "text": ""}`（解决 Kimi 多模态接口 `Invalid request: text content is empty` 报错）。

## v1.2.3（2026-12-08）

### 下游协议边角兼容兜底
- **`blobref:` 伪图片引用无损降级**：当下游客户端把已剥离字节的内部缓存图片占位符（`blobref:image/...`）发往上游时，自动降级替换为 `[image omitted: blobref:...]` 文本块（正常 `https://` 与 `data:image/...` 原样保留），避免多轮对话因一条失效图片引用永久 `400`。
- **`/v1/chat/completions` 思考模式 `reasoning_content` 自动补位**：当直通请求中带 `tool_calls` 或处于当前工具循环内的 `assistant` 消息缺失 `reasoning_content` 时，优先无损复制 `reasoning` 字段，仍为空则自动补单空格 `' '` 占位以通过上游思考模式校验（普通非工具对话与显式关闭思考的请求保持原样）。
- **`sn-kimi-k3` `frequency_penalty` 兼容归一**：在 `temperature=1`、`top_p=0.95` 基础上补充将非零 `frequency_penalty` 归一为 `0`，消除上游 `frequency_penalty only 0 is allowed` 报错。
- **`llm/v1` 瞬时 `502/503/504`（含兜底问候语信封）换号重试提升至 2 次**：最多跨 3 个健康账号重试，进一步压低上游偶发假 `200` 兜底信封漏网率。

## v1.2.2（2026-12-08）

### 协议兼容与误报恢复增强
- **上下文超限错误标准码归一（`context_length_exceeded`）**：识别 Qwen（`Range of input length should be [1, 983616]`）、Kimi（`Input token length too long`）及 DeepSeek（`Input tokens exceed` / `ContextWindowExceededError`）的非标上下文超限报错，统一转换为 OpenAI 标准 `type="invalid_request_error"`、`code="context_length_exceeded"`（附带 `prompt is too long` 提示），并在 `/v1/responses` 与 `/v1/messages` 完整保留上游错误码（修复 `responses` 流式错误体超 500 字节时先截断再解析导致丢失 `code` 的问题），使 Codex CLI / Claude Code 自动触发上下文压缩而不再原地死循环重试。
- **阿里百炼英文内容审核并入 8 阶救援**：将 `sn-qwen4-max` 等模型返回的 `Input text data may contain inappropriate content.` 与 `data_inspection_failed` 纳入敏感词误报识别词表，自动触发 8 阶无损优先脱敏救援与会话记忆重放。

## v1.2.1（2026-12-07）

### 稳定性与兼容性修复
- **反代连接池保活对齐**：`Dockerfile` 与 `server.serve` 将 `uvicorn` 的 `--timeout-keep-alive` 提高至 `75s`（高于 Nginx 默认 `60s` 上游连接池空闲保持），消除 `POST` 复用空闲连接撞上 5 秒关闭边界导致的瞬发 `502`。
- **治理 `v1` 合成流「假 200 断流」与日志漏记**：将 `XHX_SYNTH_COMMIT_AFTER` 默认等待窗口从 `8s` 抬升至 `45s`，使绝大部分慢失败按真实 `4xx/5xx` 状态码返回以触发下游重试；即使超长等待后在 SSE 流内返回错误帧，网关也会精确记录错误详情与真实失败状态码，不再记成 `0 token` 的静默 `200`。
- **`v1` 瞬时网关波动单次换号重试**：遇到 `ConnectTimeout` / `RemoteProtocolError` 或上游瞬时 `502/503/504` 时自动换号重试一次（读超时除外）。
- **`sn-kimi-k3` 采样参数自动兼容归一**：针对上游 `kimi-k3` 模型组强制要求 `temperature=1`、`top_p=0.95` 的限制，在出站前自动归一化自定义采样参数，避免客户端直接收到 `400`。

## v1.2.0（2026-12-05）

### 新增
- **面板版本号与 GitHub 更新同步提醒**：右上角全局展示当前运行版本号，自动对比 GitHub 仓库（`ShourGG/xhx-manager`）最新语义化版本标签与 `main` 分支最新提交；有新版本或新合并提交时高亮提示，点击可查看最新提交说明、一键复制升级命令或手动立即检测更新（「设置 → 关于」页同步展示）。

## v1.1.1（2026-12-05）

### 内容审核误报恢复增强
- **8 层「无损优先 → 渐进保底」阶梯**：默认优先执行零信息损失步骤（Step 1 全文与 `tool_calls`/`tools` 描述术语标准化 → Step 2 `system` 按句拆分 → Step 3 `system` 搬入首条 `user`），仅当前序仍报 `400` 时才启用后续降级与裁剪步骤（可通过 `XHX_RESCUE_ALLOW_DESTRUCTIVE=off` 关闭 4..8 层）。
- **单消息压缩包裹与工具输出清洗**：支持保留原版 `system` 仅裁旧历史（Step 5）、剥离 `<summary>` / `<system-reminder>` / 多段前置包裹文本并针对本轮 `role=tool` 机器输出脱敏连续中文串同时完整保留 IP/路径/命令（Step 7），以及单轮兜底恢复（Step 8）。
- **`v1` 合成流救援防提前提交**：合成流在救援爬坡期间自动延长响应头提交等待窗口，避免救援中途提前发出 `HTTP 200` 造成客户端流内报错。

## v1.1.0（2026-12-05）

### 性能与高并发稳定性
- **积分账单对账性能优化**：新增 `idx_logs_unsettled` 部分索引，将 `xhxbilling.settle()` 改为窄时间窗归并 + 二分查找 + 批量更新，并移入工作线程异步执行，消除 GB 级 SQLite 库下的事件循环阻塞与 `502` 流中断。
- **抓包脱敏降载**：`tap.capture` 改为先按字节预算裁剪再执行正则脱敏，并放入后台线程落库，避免超大上下文阻塞主循环。
- **原生流 `v2` 调度增强**：支持同会话账号亲和（Sticky Account）、单号 `v2` 在途上限（`XHX_V2_MAX_IN_FLIGHT`）与健康号池切换，高并发峰值平滑溢出。
- **思考模型空正文防护**：支持 `XHX_MIN_MAX_TOKENS` 抬升过小的 `max_tokens`，消除思考预算耗尽导致的无正文报错。

### 内容审核误报恢复（对齐 PR #301）
- **首轮前置记忆重放与双层隔离**：剥离动态 `x-anthropic-billing-header` 计费头，采用 `sys_key`（全局系统提示词级）与 `conv_key`（单会话级）双层记忆，救回后下一轮 1 次请求直出；记忆失效自动作废并回退。
- **跨标点拼接防护与术语标准化**：针对上游预归一化剥离标点/零宽字符的特性，新增中文跨标点边界隔离与工程术语转义，支持通过 `data/rescue-words.json` 自定义扩展词表。
- **`v2` 原生 SSE 流式救援**：`auto` / `v2` 流式请求触发审核误报时直接在 `v2` 原生流上按阶梯恢复并记录记忆，不再误降级为非流式合成。

## v1.0.0（2026-11-29）

从 [ithtelab/workbuddy-manager](https://github.com/ithtelab/workbuddy-manager) v2.12.0 分出，上游换成小浣熊。

### 新增
- 进程内小浣熊上游（`http://xhx.internal`）：网关 / Anthropic / Responses / 测试台无需改动即可转发到小浣熊账号池。
- 账号池：OAuth 授权（本机自动回调 / 远程粘贴回调地址）、微信扫码、手机验证码、粘贴令牌、批量导入旧项目 `tokens.json`、从本机桌面端凭据文件导入。
- 选号与失败处置：在途少优先 + LRU；凭证失效标记、429 / 200108 冷却、积分不足冷却到次日、账号问题自动换号重试；
  「账号无权用该模型」按（账号, 模型）屏蔽 1 小时，全部账号都屏蔽时直接 404。
- `Office-Raccoon-Default` 模型：走 office/v3，信封流转换成标准 OpenAI 流 / 非流式。
- 流式策略 `v1`（合成 SSE，默认）/ `auto` / `v2`，可在面板切换；v1 合成流在等待期间发心跳帧。
- 定时任务：每日签到（可设签到时刻，默认 00:05）、积分 / 新手任务刷新、积分账单增量同步；实验性的令牌续期（默认关闭，按账号加锁）。
- 一键领取（每日 + 首登）后返回积分汇总。
- `/healthz` 可选输出号池规模（`WB_HEALTHZ_DETAIL=1`）；nginx 反代示例、Windows 开机自启脚本。
- 积分收支统计改为基于小浣熊积分账单；请求日志直接记录实际使用的账号。
- 新的账号页、任务记录页、仪表盘、「设置 → 小浣熊 / 出口代理」。

### 移除
- workbuddy2api 上游及其补丁、腾讯 / CodeBuddy 登录与任务、国际版（realm）切换入口。
- 一键更新 / 自动更新 / 离线升级包（会拉取原项目发布包覆盖本项目）、页面监控、QQ 通知、更新日志页。
- 账号级代理线路与代理池、账号风控事件、Windows 安装器与启动器。
