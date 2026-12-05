# XHX Manager

**小浣熊（xiaohuanxiong.com）账号池管理面板 · OpenAI / Anthropic 兼容网关**

基于 [ithtelab/workbuddy-manager](https://github.com/ithtelab/workbuddy-manager)（MIT）改造：保留它的管理面板与网关
（密钥分发、IP 管控、用量统计、调用审计、红包、PostgreSQL 备份……），把上游从腾讯 CodeBuddy / workbuddy2api
换成了**进程内的小浣熊账号池**。单进程、单端口，不需要再部署任何上游服务。

> ⚠️ 仅用于管理你本人的账号。上游协议、额度与风控随时可能变化，使用风险自负。

---

## 架构

```
下游客户端（OpenAI SDK / Claude Code / Codex …）
        │  Authorization: Bearer wbk_xxx
        ▼
┌────────────────────────────────────────────────┐
│ XHX Manager                              :7864 │
│  网关 /v1  /v2  /v1/messages  /v1/responses    │
│   密钥鉴权 → IP 管控 → 模型映射 → 记账 / 抓包    │
│        │ 默认上游 = http://xhx.internal（进程内）│
│        ▼                                       │
│  小浣熊适配层：选号 · 换号重试 · v1 合成流 / v2 原生流 │
│  账号池：OAuth / 验证码 / 令牌 · 每日签到 · 积分账单 │
│  管理面 /api/*  +  Next.js 静态前端             │
└───────────────┬────────────────────────────────┘
                ▼
       xiaohuanxiong.com（llm/v1 · llm/v2 · points）
```

- **默认上游是进程内地址** `http://xhx.internal`：网关的 httpx 客户端在这个地址上挂了自定义 transport，
  请求不出进程、不占端口，流式也是真流式（客户端断开会一路传到适配层）。
- 仍然可以在「设置 → 小浣熊」里再接其它 OpenAI 兼容上游，把某些密钥绑过去。

## 功能

| 模块 | 说明 |
|---|---|
| 账号池 | OAuth 授权 / 微信扫码 / 手机验证码 / 粘贴令牌 / 批量导入旧项目的 `tokens.json` / 从本机桌面端导入；令牌只在服务端，接口从不回传 |
| 选号 | 只挑「启用 + 正常 + 未冷却 + 未过期」的号；在途少的优先，再按最久未用（LRU）摊开 |
| 失败处置 | 凭证失效 → 标记失效；429 / 200108 → 冷却 10 分钟；积分不足 → 冷却到次日；账号自身问题自动换号重试；某号无权用某模型 → 这个号 1 小时内不再接这个模型（其它模型照用），全部号都不行时直接回 404 |
| 模型 | 小浣熊模型目录（自动刷新）+ `Office-Raccoon-Default`（走 office/v3，自动转成标准 OpenAI 流 / 非流式）；图片输入与工具调用（function calling）原样透传 |
| 流式 | `v1`（默认）：调 llm/v1 非流式再在本地切成标准 SSE（等待期间发心跳帧）；`auto`：先试 v2 原生流，失败降级；`v2`：只用原生流 |
| 定时任务 | 每 30 分钟巡检：到了设定的签到时刻（默认 00:05，可改）给未签到的号触发每日积分发放；刷新余额与新手任务、增量同步积分账单；可选自动续期（默认关，同一账号续期加锁） |
| 积分统计 | 仪表盘与统计页的「积分收支」直接来自小浣熊积分账单（入账 / 对话扣费） |
| 网关 | OpenAI Chat Completions、Responses、Anthropic Messages；多密钥、额度、IP / 模型白名单、模型别名 |
| 审计 | 每次调用记录密钥、来源 IP、模型、状态、延迟、Token、**实际使用的账号**；可选抓包回放 |

## 快速开始

### Docker（推荐）

```bash
cp .env.example .env          # 可选
docker compose up -d --build
docker logs xhx-manager 2>&1 | grep -A3 初始管理员   # 首次启动打印的随机密码
```

浏览器打开 `http://127.0.0.1:7864`。端口默认只绑本机；公网访问请在前面加反向代理（HTTPS）。
国内构建慢可以在 `.env` 里设 `NPM_REGISTRY=https://registry.npmmirror.com`、
`PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。

### 本机运行

```bash
./run.sh                      # Linux / macOS
powershell -ExecutionPolicy Bypass -File .\run.ps1    # Windows
```

需要 Python ≥ 3.11；前端产物 `web/out` 不存在时还需要 Node ≥ 20（脚本会自动构建）。

### systemd

```bash
sudo bash deploy/install.sh   # 装到 /opt/xhx-manager，以 xhx 用户运行
```

### Windows 开机自启

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows-autostart.ps1          # 开启（登录后后台运行 run.ps1）
powershell -ExecutionPolicy Bypass -File deploy\windows-autostart.ps1 -Remove  # 关闭
```

### 服务器在海外时

小浣熊在国内，海外服务器往国内**上传**很慢（实测美西约 60–100 KB/s），而 Codex / Claude Code 每轮都要
上传几百 KB 的上下文，这部分时间全算在「首字延迟」里。出字速度本身（约 55–75 tok/s）由模型决定，与部署位置无关。

- 给容器打开 BBR、关闭「空闲后重置拥塞窗口」（只作用于本容器）：见 `docker-compose.yml` 里注释掉的 `sysctls`，
  实测上传 350KB 从 5–10 秒降到稳定的 4.2–5 秒；
- 最有效的还是部署在香港 / 国内，或在「设置 → 出口代理」里填一台离国内近的代理；
- 客户端侧：关掉用不到的 MCP / 工具（工具定义常常占掉一大半上下文）。

### 反向代理
`deploy/nginx.conf.example` 是 nginx 示例：流式接口必须 `proxy_buffering off`，读超时给足（思考型模型一次回复可能要几分钟）。

## 添加账号

账号页 →「添加账号」，几种方式任选：

1. **授权登录（推荐）**：生成授权链接，在已登录小浣熊的浏览器里打开并「确认授权」。
   小浣熊要求回调地址必须是 `http://127.0.0.1:<端口>/auth/callback`：
   - 面板就在本机且用 `127.0.0.1` 访问时，授权完自动入库；
   - 面板在远程服务器时，浏览器会跳到一个打不开的 127.0.0.1 地址——把地址栏里的完整网址粘回弹窗即可。
2. **令牌 / 导入**：粘贴 access token（JWT），或把旧「小浣熊反代」项目的 `data/tokens.json` 整个粘进来批量导入。
3. **微信扫码**：点「生成二维码」，用微信扫码并在手机上确认，面板自动入库（二维码约 2 分钟过期，可重新生成）。
4. **验证码**：先在小浣熊网页或 App 里点「发送验证码」（发送接口有人机验证，面板无法代发），再把验证码填进来。
5. **从本机桌面端导入**：面板和小浣熊桌面客户端装在同一台电脑上时，在「令牌 / 导入」页点「从本机桌面端导入」，
   读取 `~/.box-agent/config/auth.json` 里的令牌（位置不同可用 `XHX_DESKTOP_AUTH` 指定）。

## 接入客户端

在「密钥」页创建一把密钥，然后：

```ini
base_url = http://127.0.0.1:7864/v1
api_key  = wbk_xxxxxxxx
model    = sn-glm-5-3-flash      # 以「模型」页列出的为准；Office-Raccoon-Default 也可用
```

Anthropic 协议客户端（Claude Code 等）用 `http://127.0.0.1:7864` 作为 base URL，同一把密钥即可。

## 接口说明

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| `POST` | `/v1/chat/completions` | 网关密钥 | OpenAI 兼容对话（流式 / 非流式） |
| `POST` | `/v1/responses` | 网关密钥 | OpenAI Responses API 兼容 |
| `POST` | `/v1/messages` | 网关密钥 | Anthropic Messages API 兼容 |
| `GET` | `/v1/models` | 网关密钥 | 模型列表（来自小浣熊模型目录） |
| `GET` | `/v1/usage` | 网关密钥 | 密钥自查：已用 / 剩余额度 |
| `GET` | `/healthz` | 无 | 存活探测（`WB_HEALTHZ_DETAIL=1` 时附带账号数 / 可用数 / 流式策略） |
| `GET` | `/api/accounts` | 会话 | 账号列表（不含令牌）与汇总 |
| `POST` | `/api/accounts/login/oauth/start` | 会话管理员 | 发起 OAuth 授权 |
| `GET` | `/auth/callback` | 无（只认本服务签发的 state） | OAuth 回调 |
| `POST` | `/api/accounts/login/token` `/login/sms` `/import` | 会话管理员 | 令牌 / 验证码登录、批量导入 |
| `POST` / `GET` | `/api/accounts/login/qr/start` / `/login/qr/poll?code=` | 会话管理员 | 微信扫码：申请二维码 / 查询进度（确认后自动入库） |
| `POST` | `/api/accounts/login/desktop` | 会话管理员 | 从本机桌面端凭据文件导入 |
| `POST` | `/api/accounts/{id}/claim-first-login` | 管理员 | 一键领取（每日 + 首登）并返回积分汇总 |
| `POST` | `/api/accounts/{id}/checkin` `/refresh` `/test` | 管理员 | 签到 / 刷新积分 / 测活 |
| `PUT` | `/api/accounts/settings` | 管理员 | 流式策略、定时任务开关、签到时刻（`checkin_time`，HH:MM） |

把凭据写进账号池、删除账号、续期令牌只接受**会话**管理员（API Token 即使是 admin scope 也不行）。

## 常用环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `WB_MANAGER_HOST` / `WB_MANAGER_PORT` | `127.0.0.1` / `7864` | 监听地址 |
| `WB_ADMIN_PASSWORD` | 随机 | 首次启动的管理员密码 |
| `XHX_STREAM_MODE` | `v1` | 流式策略默认值（面板可改） |
| `XHX_CHAT_TIMEOUT` | `600` | 对话读超时（秒） |
| `XHX_MAX_IN_FLIGHT` | `0` | 单账号在途上限（0 = 不限） |
| `XHX_MAX_ATTEMPTS` | `3` | 换号重试次数上限 |
| `XHX_KEEPALIVE` | `60` | 出站连接空闲保持秒数（两轮之间复用热连接） |
| `WB_HTTP_PROXY` | 空 | 访问小浣熊用的出口代理（面板也可改） |
| `WB_HEALTHZ_DETAIL` | `0` | `/healthz` 是否附带号池规模（默认不暴露） |
| `XHX_DESKTOP_AUTH` | 自动查找 | 桌面端凭据文件路径（「从本机桌面端导入」用） |

完整列表见 `.env.example`。

## 开发与测试

```bash
pip install -r server/requirements.txt
cd web && npm ci && cd ..
PYTHONUTF8=1 python -m unittest discover -s server/tests -t .   # 后端 + 前端逻辑测试
cd web && npx tsc --noEmit -p . && npm run build:export
```

后端：FastAPI · httpx · SQLite；前端：Next.js 15 · React 19 · shadcn/ui · Tailwind v4。
小浣熊相关代码集中在 `server/services/xhx*.py`、`server/routers/accounts.py`、
`web/app/(main)/accounts`、`web/components/common/accounts`。

## 关于首登奖励

账号页「更多操作 → 一键领取（每日 + 首登）」会先触发每日发放，再以桌面端 / 移动端的客户端平台身份各调用一次首登奖励接口，
最后刷新并弹出该号的积分汇总（可用 / 奖励 / 每日积分、新手任务是否全部完成）。
这依赖伪装客户端平台，属于平台规则的灰色地带，奖励可能被收回或触发风控；它**不在**定时任务里，
只能手动触发，请自行判断是否使用。

## 致谢与许可

- [ithtelab/workbuddy-manager](https://github.com/ithtelab/workbuddy-manager)（MIT）—— 管理面板与网关的原始实现
- [linux-do/cdk](https://github.com/linux-do/cdk)（MIT）—— 界面设计令牌与浮动底栏组件

本项目沿用 [MIT](LICENSE) 许可，与商汤、小浣熊官方无任何隶属或合作关系。
