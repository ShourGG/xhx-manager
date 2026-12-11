"""运行期配置：全部通过环境变量覆盖，默认值适配 1Panel 单机部署。"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ipaddress
import json
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent  # 仓库根目录


def _env(name: str, default: str) -> str:
    v = os.environ.get(name, '').strip()
    return v or default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, '').strip() or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, '').strip() or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    """布尔开关。空值取默认；其余按 1/true/yes/on 判真（与既有 `== '1'` 写法兼容）。"""
    v = os.environ.get(name, '').strip().lower()
    if not v:
        return default
    return v in ('1', 'true', 'yes', 'on')


APP_VERSION = '1.2.12'
GITHUB_REPO = _env('XHX_GITHUB_REPO', 'ShourGG/xhx-manager')
GITHUB_API_BASE = _env('XHX_GITHUB_API_BASE', 'https://api.github.com')
GIT_SHA = _env('XHX_GIT_SHA', '')

PORT = _env_int('WB_MANAGER_PORT', 7864)
HOST = _env('WB_MANAGER_HOST', '0.0.0.0')

# ── 小浣熊（xiaohuanxiong.com）上游 ─────────────────────────────────
#
# 本项目不再依赖任何外部上游进程：小浣熊账号池与 OpenAI 兼容适配层都在本进程内
# （见 services/xhx*.py）。网关仍按「上游 Base URL + /v1/chat/completions」转发，
# 默认上游的 Base URL 是下面这个**进程内地址**——它由 `_build_client` 挂载的
# 自定义 transport 直接接住，不走网络、不占端口（见 services/xhxupstream.py）。
XHX_ORIGIN = _env('XHX_ORIGIN', 'https://xiaohuanxiong.com').rstrip('/')
XHX_INTERNAL_MOUNT = 'http://xhx.internal'
XHX_INTERNAL_BASE = XHX_INTERNAL_MOUNT
# 出站 User-Agent（默认与标准桌面浏览器一致，避免非官方 UA 特征触发上游风控；可按需覆盖）。
XHX_USER_AGENT = _env(
    'XHX_USER_AGENT',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
)
XHX_LANGUAGE = _env('XHX_LANGUAGE', 'zh-CN')
# OAuth 授权页上显示的应用名（与官方桌面端授权流程一致的参数）
XHX_APP_NAME = _env('XHX_APP_NAME', '商汤小浣熊客户端')
# 流式策略的**默认值**（面板「设置 → 上游」可改，存 settings 表）：
#   v1   —— 走 llm/v1 非流式，本地合成 SSE（默认：v1 没有 v2 的 200108 风控记录）
#   auto —— 先试 llm/v2 原生流，失败再降级 v1 合成
#   v2   —— 强制 llm/v2 原生流
XHX_STREAM_MODE = _env('XHX_STREAM_MODE', 'v1').lower()
# 全局流式策略为 v1 时，按逗号分隔的模型名匹配子串（不区分大小写）自动切为 auto（优先走 llm/v2 原生流，受限时无感降级 v1）。
# 默认空串以保持既有行为不变；例如配置 XHX_AUTO_STREAM_MODELS=kimi-k3。
XHX_AUTO_STREAM_MODELS = _env('XHX_AUTO_STREAM_MODELS', '')
# v1 合成流在提前发送 HTTP 200 + 心跳保活帧之前等待上游返回的秒数：
# 高于常见慢失败窗口（默认 45s，支持环境变量调整），以便 4xx/5xx 能按真实状态码返回，
# 让下游负载均衡/重试池可正常换路重试，而不是收到 200 空流。
XHX_SYNTH_COMMIT_AFTER = max(5, _env_int('XHX_SYNTH_COMMIT_AFTER', 45))
# v1 合成流分批异步 flush 间隔（毫秒，0 = 不等待）：让 Uvicorn/反代分多个独立 TCP 包渐进下发，消除单包突发特征。
XHX_SYNTH_PACE_MS = max(0, _env_int('XHX_SYNTH_PACE_MS', 2))
# v1 合成流中间帧最大分批异步 sleep 次数（默认 3 批）：保持多 TCP 包流式下发，同时大幅减少高并发下的主循环重排队开销。
XHX_SYNTH_MAX_BATCHES = max(1, _env_int('XHX_SYNTH_MAX_BATCHES', 3))
# 对话请求的读超时（秒）。思考型模型在 v1 非流式下要等整段生成完才返回，给足余量。
XHX_CHAT_TIMEOUT = max(30, _env_int('XHX_CHAT_TIMEOUT', 600))
# llm/v2 原生 SSE 流的单帧读超时（秒）：收到任意字节都会刷新，避免跨境死连接白挂 600 秒。
XHX_V2_READ_TIMEOUT = max(30, _env_int('XHX_V2_READ_TIMEOUT', 150))
# 出站连接池等待空闲连接槽位的最大排队秒数（默认 15s < XHX_SYNTH_COMMIT_AFTER=45s，杜绝隐式继承 600s 读超时）。
XHX_POOL_TIMEOUT = max(1, _env_int('XHX_POOL_TIMEOUT', 15))
# 单账号同时在途的对话请求上限（0 = 不限）。
XHX_MAX_IN_FLIGHT = max(0, _env_int('XHX_MAX_IN_FLIGHT', 0))
# llm/v2 单账号在途并发上限（防止少量刚解封 v2 账号被瞬间涌入的几百并发再次打进 200108/200109，超出部分自动溢出走 v1）。
XHX_V2_MAX_IN_FLIGHT = max(0, _env_int('XHX_V2_MAX_IN_FLIGHT', 1))
# llm/v1 模型级在途并发舱壁上限（逗号分隔的「模型子串:最大在途并发数」，不区分大小写，如 kimi-k3:65；默认空串 = 不限制）。
XHX_MODEL_CONCURRENCY = _env('XHX_MODEL_CONCURRENCY', '')
# 等待模型级 v1 并发舱壁槽位的最大排队秒数（默认 35s < XHX_SYNTH_COMMIT_AFTER=45s，超时在合成流提交 200 头前直接回 429）。
XHX_MODEL_QUEUE_TIMEOUT = max(1, _env_int('XHX_MODEL_QUEUE_TIMEOUT', 35))
# 等待上游响应头 / 流式静默期间轮询「客户端是否已断连」的间隔（秒，默认 5.0，下限 0.1）。
# 流式阶段 Starlette 自带的 listen_for_disconnect 会在断连时直接取消生成器，这里只是
# 静默期兜底；调小可更快止损，但每条在途流每秒都要多付一次 receive 开销（v1.2.10 降耗）。
XHX_DISCONNECT_POLL_INTERVAL = max(0.1, _env_float('XHX_DISCONNECT_POLL_INTERVAL', 5.0))
# 是否在模型目录与 /v1/models 中透出小浣熊官方标记为 visible=false 的隐藏模型（默认开启，实测可直接调用；设 0/off 恢复隐藏）。
XHX_INCLUDE_HIDDEN_MODELS = _env_bool('XHX_INCLUDE_HIDDEN_MODELS', True)
# 这些模型的 reasoning 会先吃掉预算：max_tokens 给小了正文就是空字符串。
# 客户端显式传了小于该值的 max_tokens 时自动抬到该值（0 = 不干预）。
XHX_MIN_MAX_TOKENS = max(0, _env_int('XHX_MIN_MAX_TOKENS', 128))
# 一次请求最多换几个账号重试（只对「账号自身的问题」重试：凭证失效 / 限流 / 积分不足）。
XHX_MAX_ATTEMPTS = max(1, _env_int('XHX_MAX_ATTEMPTS', 3))
# llm/v2 原生流换号尝试上限：部分账号触发 200108/200109 时优先切到池内健康 v2 账号，避免过早降级 v1。
XHX_V2_MAX_ATTEMPTS = max(1, _env_int('XHX_V2_MAX_ATTEMPTS', 8))

# 本管理端数据
DATA_DIR = Path(_env('WB_DATA_DIR', str(ROOT / 'data')))
DB_PATH = Path(_env('WB_DB', str(DATA_DIR / 'manager.db')))
USERS_FILE = Path(_env('WB_USERS_FILE', str(DATA_DIR / 'users.json')))
STATIC_DIR = Path(_env('WB_STATIC_DIR', str(ROOT / 'web' / 'out')))

# 子路径部署时的 URL 前缀，留空 = 根路径部署（默认）。
#
# 反向代理把 `/workbuddy-manager/...` 剥掉前缀再转发给本服务，所以路由本身不需要
# 感知前缀；但**服务端主动发出的绝对地址**会漏掉它——目前只有 RSC 兜底重定向
# （`main._rsc_page_for`）会发出 `Location: /dashboard` 这种根路径，浏览器跟过去就
# 落到域名根上（通常是另一个站点，404）。该值须与前端构建时的
# `NEXT_PUBLIC_BASE_PATH` 保持一致。
_BASE_PATH_RAW = _env('WB_BASE_PATH', '').strip('/')
BASE_PATH = f'/{_BASE_PATH_RAW}' if _BASE_PATH_RAW else ''

# 网络
UPSTREAM_TIMEOUT = _env_int('WB_UPSTREAM_TIMEOUT', 120)
# 流式转发的「内容空闲」上限（秒），0 = 关闭。issue #485：
#   `UPSTREAM_TIMEOUT` 是 httpx 的 read timeout，**每收到一个字节就重置**；
#   而上游开着 keepalive 时，保活帧会不断把它刷新 —— 于是一条「连接还在、
#   正文早就不产出了」的请求可以挂到十几分钟（实测 999 秒），而客户端早在
#   600 秒就弃连了。这里按「距上一个数据帧」计时（`data:` 才算，含工具调用
#   增量与空 delta；纯 `: keepalive` 注释不续命）。
STREAM_IDLE_TIMEOUT = _env_int('WB_STREAM_IDLE_TIMEOUT', 120)
# 面板对小浣熊的短请求（登录 / 积分 / 签到 / 模型目录）超时（秒）
XHX_TIMEOUT = _env_int('XHX_TIMEOUT', 15)
# 批量动作（全部签到 / 全部刷新积分）的并发上限
XHX_BATCH_CONCURRENCY = max(1, _env_int('XHX_BATCH_CONCURRENCY', 4))
# 出站连接空闲多久后关闭（秒）。httpx 默认 5 秒：Codex 这类客户端两轮之间常隔十几秒
# （跑工具、等人输入），连接一断下一轮就要重新握手、拥塞窗口从头涨——跨境线路上
# 每轮多花约 0.5 秒。留久一点让下一轮直接复用热连接。
XHX_KEEPALIVE = max(5, _env_int('XHX_KEEPALIVE', 45))
XHX_POOL_MAX_CONNECTIONS = max(100, _env_int('XHX_POOL_MAX_CONNECTIONS', 520))
XHX_POOL_MAX_KEEPALIVE = max(20, _env_int('XHX_POOL_MAX_KEEPALIVE', 64))
TRUST_PROXY = _env('WB_TRUST_PROXY', '1') == '1'
# 可信反向代理跳数：用于从 X-Forwarded-For 右侧取真实客户端 IP。
# 前面直接是 1Panel/OpenResty 时保持 1；若还挂了 CDN 则设为 CDN+反代的层数。
TRUSTED_PROXY_HOPS = _env_int('WB_TRUSTED_PROXY_HOPS', 1)
# 可信代理的**来源网段**（逗号分隔，支持 CIDR）。
#
# 为什么需要它：仅凭「配置里开了 TRUST_PROXY」就无条件采信 X-Real-IP 是错的——
# 服务直接暴露（systemd 默认 0.0.0.0）时，X-Real-IP 只是普通客户端头，
# 任何人加一个 `X-Real-IP: 9.9.9.9` 就能冒充任意来源 IP，从而绕过
# 全局 IP 白/黑名单、密钥 IP 白名单与 max_ips、以及登录失败按 IP 锁定。
# 现在只在**TCP 对端确实来自这些网段**时才采信转发头，否则一律用对端地址。
#
# 默认**只信回环**（反代与面板同机，最常见也最安全）。
#
# 以前默认包含全部 RFC1918：同一局域网 / 同一 Docker 网络里的任意主机都能
# 伪造 `X-Real-IP`，绕过登录失败锁定、密钥 IP 白名单与红包限领。反代在另一台
# 机器（或 CDN 回源）时，把那台的网段**显式**加进 WB_TRUSTED_PROXY_CIDRS。
TRUSTED_PROXY_CIDRS = [
    c.strip() for c in _env(
        'WB_TRUSTED_PROXY_CIDRS',
        '127.0.0.0/8,::1/128',
    ).split(',') if c.strip()
]
# 是否暴露 /docs、/openapi.json、/redoc。生产环境建议关闭（默认关闭）。
ENABLE_DOCS = _env('WB_ENABLE_DOCS', '0') == '1'

# 静态前端产物（JS/CSS）未压缩时首屏可达 2 MB 量级，公网带宽有限（轻量服务器
# 常见 3~6 Mbps）时表现为「页面很卡」。开启后文本类资源通常压到 25%~35%，
# 实测首屏 1.98 MB -> 0.65 MB。
#
# 安全前提：Starlette 的 GZipMiddleware **内置跳过** `text/event-stream`，
# 因此 /v1 的 SSE 流式响应不会被缓冲或改写（已实测验证：24 个 data 帧完整、
# 含 [DONE]、无 content-encoding）。CPU 开销可忽略（压缩发生在静态资源首次
# 命中，且 Etag 命中时浏览器直接续用缓存）。
#
# 需要关掉时设 WB_GZIP_ENABLED=0。
GZIP_ENABLED = _env_bool('WB_GZIP_ENABLED', True)
# 小于这个字节数的响应不压（避免给极小的 JSON / 错误体反而增大体积）。
GZIP_MIN_SIZE = max(512, _env_int('WB_GZIP_MIN_SIZE', 1024))
# 入站访问日志（安全页的「IP 访问日志」）是否记录**放行**的请求。
#
# 默认关闭：那张表的用途是安全审计（谁在扫我、谁被挡了），记全量会把信号淹没。
# 实测线上 7877 行里只有 17 行是拦截记录（0.2%），而表有 2 万行滚动上限，
# 被正常流量占满后保留窗口从数月压到约 17 天——真出事时记录可能已被挤掉。
# 放行的明细在「请求日志」页有完整记录，这里不重复记不丢信息。
#
# 需要核对「某个 IP 到底来过什么」时临时设 1 恢复全量记录。
AUDIT_ALL_ACCESS = _env('WB_AUDIT_ALL_ACCESS', '0') == '1'
# uvicorn 的逐请求 access log（容器 stdout 里 `INFO: 1.2.3.4 - "GET /..." 200`）。
#
# 默认关闭：容器日志会被健康检查（30s 一次）、前端轮询和静态资源请求刷屏，
# 而真正要排查的访问信息在 DB 的两张结构化表里 —— request_logs（计量：谁、
# 何时、用了什么账号 / 多少 token）与 ip_access_logs（安全审计：谁被拦、为什么），
# 可在界面「请求日志 / IP 访问日志」页按条件过滤，比 stdout 逐行文本好用得多。
# 需要临时抓包式看请求时设 WB_ACCESS_LOG=1（uvicorn.access 恢复 INFO）。
ACCESS_LOG = _env_bool('WB_ACCESS_LOG', False)
# 启动失败时额外打印精简的项目栈帧（默认开）。
# 关掉只留一行异常摘要 + 修法说明，适合日志空间极紧的环境；排障时保持默认。
STARTUP_FAILURE_STACK = _env_bool('WB_STARTUP_FAILURE_STACK', True)
# 显式出口代理（可选，如 http://127.0.0.1:7890）。
# 留空时所有请求都不使用任何代理：httpx 默认 trust_env=True 会读取系统/环境代理，
# 会把内网请求（如 127.0.0.1:7863）也交给系统代理，导致连接被劫持或长时间超时。
HTTP_PROXY = _env('WB_HTTP_PROXY', '')

# 本机一键导入：允许把新密钥直接写进**本机的** cc-switch / ZCode 配置。
#
# 默认关闭。理由：这是本面板唯一会写用户桌面应用数据的动作，写坏的代价是
# 客户端里原本可用的供应商一起受影响。而且它只在「面板与客户端同一台机器」
# 时才有意义，所以端点还会再校验**来源必须是回环地址**
# （见 routers/keys.py 的 `_require_local_caller`），仅靠开关不足以开启。
#
# 路径可用 WB_CCSWITCH_DIR / WB_ZCODE_DIR 覆盖（非默认安装位置），
# 见 services/keyimport.py。
LOCAL_IMPORT_ENABLED = _env_bool('WB_LOCAL_IMPORT', False)

# ── 调用抓包（Trace Tap，见 services/tap.py）──────────────────────────────
#
# **默认关闭**：打开后会把每一次调用的请求体（system prompt、全部历史消息、
# 工具定义）与模型回复写进本地库。这是排障时最想要的东西，也是最该由用户
# 自己决定开不开的东西 —— 面板不替用户做这个决定。面板里可随时开关（状态
# 存在 settings 表），这里的值只作为**默认值**。
TAP_ENABLED = _env_bool('WB_TAP_ENABLED', False)
# 单条请求/响应的存储上限（字节）。超出部分截断并标记，界面按原文展示。
# 下限 4 KiB：再小连一个 system prompt 都存不下，抓了也没有意义。
TAP_MAX_BODY = max(4096, _env_int('WB_TAP_MAX_BODY', 512 * 1024))
# 保留天数：抓包是排障证据，过期就该消失，否则库会无声地涨到几十 GB。
TAP_RETENTION_DAYS = max(1, _env_int('WB_TAP_RETENTION_DAYS', 7))
# 会话数上限：按天清理之外再加一道「条数」闸门 —— 一个高频客户端能在一天
# 里刷出上千个会话，只按时间清理挡不住它。
TAP_MAX_SESSIONS = max(10, _env_int('WB_TAP_MAX_SESSIONS', 300))

# ── 数据库维护与保留期（issue #492）─────────────────────────────────
#
# 独立维护任务在启动时跑一次、之后每 6 小时跑一次（见 services/dbmaintenance.py）：
#   · tap_turns / tap_sessions 按抓包自己的保留期清理（与抓包开关无关）；
#   · request_logs / checkin_logs 按下面的保留期清理；
#   · 清理后做一次 WAL TRUNCATE checkpoint，让 `-wal` 不再占着空间。
#
# **0 = 永久保留**（只跳过时间清理；条数上限、checkpoint 等其它维护照常）。
# 各表可单独覆盖，未设置时跟随 WB_RETENTION_DAYS。
DB_RETENTION_DAYS = 90
RETENTION_DAYS = max(0, _env_int('WB_RETENTION_DAYS', DB_RETENTION_DAYS))
REQUEST_LOG_RETENTION_DAYS = max(
    0, _env_int('WB_REQUEST_LOG_RETENTION_DAYS', RETENTION_DAYS))
CHECKIN_LOG_RETENTION_DAYS = max(
    0, _env_int('WB_CHECKIN_LOG_RETENTION_DAYS', RETENTION_DAYS))
# 维护间隔（小时）：默认 6，改小只影响清理频率，不改变保留期。
DB_MAINTENANCE_INTERVAL_HOURS = max(1, _env_int('WB_DB_MAINTENANCE_INTERVAL_HOURS', 6))
# WAL 文件大小上限（字节）：超过后 SQLite 会在 checkpoint 时截断 `-wal`。
# 默认 256 MiB；0 = 不限制。**不启用 auto_vacuum**：它需要一次全量 VACUUM
# 才生效，那属于第二步（压缩/重建）的范围。
JOURNAL_SIZE_LIMIT = max(0, _env_int('WB_JOURNAL_SIZE_LIMIT', 256 * 1024 * 1024))

# 会话**总时长**上限（天）：登录后最多维持这么久，到点必须重新登录。
#
# 下限钳到 1 天：0（或负数）会让 cookie 的 exp 等于签发时刻，即「登录成功但
# 立刻过期」——用户被锁在门外，而报错只会说「未登录」，看不出是配置写错了。
# 想「几乎不过期」就把值调大（如 30），而不是写 0。
SESSION_DAYS = max(1, _env_int('WB_SESSION_DAYS', 1))
# 会话**空闲**上限（小时）：距上次活动超过它就失效（滑动续期的窗口）。
# **0 = 关闭空闲判定**，只按总时长失效（`security.idle_expired` 显式处理）。
#
# 为什么要有这个、而不只是把总时长调短：只减总时长会惩罚**天天用**的人
# （每天都要重登一次），却对「登录一次就再也不碰」的会话没有额外约束。
# 滑动续期把两件事分开——常用的人不断续、不被打扰；放着不用的会话自己过期。
SESSION_IDLE_HOURS = _env_int('WB_SESSION_IDLE_HOURS', 12)
COOKIE_NAME = 'wb_session'
SECURE_COOKIE = _env('WB_SECURE_COOKIE', 'auto')  # auto | true | false

# 是否允许创建**自定义形态**的密钥（issue #447）：默认关闭。
#
# 关闭时只有 `wbk_` + 随机串（猜不到）；打开后可以填 `sk-xxx` 这类从别的网关
# 迁过来的存量形态，代价是安全性取决于用户填的那串东西。默认关闭是为了让
# 「没有任何人手动打开」的部署保持原有安全预期 —— 这是显式选择加入的能力。
KEY_CUSTOM_ENABLED = _env_bool('WB_KEY_CUSTOM_ENABLED', False)

# 允许的 CORS 来源（同源部署时留空即可）
CORS_ORIGINS = [o for o in _env('WB_CORS_ORIGINS', '').split(',') if o]


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)


def global_http_proxy() -> str:
    """全局出口代理：面板设置里配了且开启时生效，否则回落环境变量 WB_HTTP_PROXY。

    访问小浣熊需要走代理（例如服务器在境外）时在这里配置；留空 = 直连。
    """
    try:
        from . import db
        if db.get_setting('global_proxy_enabled', True) is False:
            return ''
        stored = str(db.get_setting('http_proxy', '') or '').strip()
    except Exception:            # noqa: BLE001
        stored = ''
    return stored or HTTP_PROXY


def new_secret() -> str:
    return secrets.token_urlsafe(48)


_pool_logger = logging.getLogger('workbuddy.pool')


def shield_cancel():
    """在 Starlette/anyio 已取消的 CancelScope 内屏蔽二次取消中断，确保 aclose/task 回收完整执行。"""
    try:
        import anyio
        return anyio.CancelScope(shield=True)
    except Exception:  # noqa: BLE001
        return contextlib.nullcontext()


def spawn_detached_task(coro):  # noqa: ANN001, ANN201
    """创建不继承外层 Starlette/anyio CancelScope 上下文变量的独立异步任务，
    防止子任务内 httpcore 的 anyio.Lock 被父级已取消作用域误杀导致连接池 ACTIVE 泄漏。"""
    ctx = contextvars.Context()
    try:
        return asyncio.create_task(coro, context=ctx)
    except TypeError:  # pragma: no cover
        return ctx.run(asyncio.create_task, coro)


def _iter_httpcore_pools(client) -> list:  # noqa: ANN001
    raw = getattr(client, '_client', client)
    transport = getattr(raw, '_transport', None)
    if transport is None:
        return []
    pools = []
    for tr in (transport, getattr(transport, '_proxied', None), getattr(transport, '_direct', None)):
        pool = getattr(tr, '_pool', None)
        if pool is not None and hasattr(pool, '_connections') and hasattr(pool, '_requests'):
            pools.append(pool)
    return pools


async def reap_orphan_pool_connections(client=None) -> int:  # noqa: ANN001
    """自愈保险丝（Defense-in-Depth）：回收连接池中已无任何在途 PoolRequest 引用却卡在非 IDLE/CLOSED 态的孤儿连接。"""
    if client is not None:
        targets = [client]
    else:
        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            return 0
        targets = [entry[1] for entry in list(_CLIENTS.values())
                   if entry[0] is cur_loop and not entry[1].is_closed]

    reaped = 0
    for target in targets:
        for pool in _iter_httpcore_pools(target):
            orphans = []
            closing = []
            lock = getattr(pool, '_optional_thread_lock', None)
            with (lock if lock is not None else contextlib.nullcontext()):
                bound = {getattr(req, 'connection', None) for req in pool._requests}
                bound.discard(None)
                for conn in list(pool._connections):
                    try:
                        idle = conn.is_idle()
                        closed = conn.is_closed()
                    except Exception:  # noqa: BLE001
                        continue
                    if closed:
                        pool._connections.remove(conn)
                    elif not idle and conn not in bound:
                        pool._connections.remove(conn)
                        orphans.append(conn)
                if orphans:
                    assign_fn = getattr(pool, '_assign_requests_to_connections', None)
                    if callable(assign_fn):
                        closing = list(assign_fn() or ())
            if orphans or closing:
                reaped += len(orphans)
                with shield_cancel():
                    for conn in (*closing, *orphans):
                        try:
                            await conn.aclose()
                        except Exception:  # noqa: BLE001
                            continue
    if reaped:
        _pool_logger.warning('连接池自愈保险丝已回收 %d 条孤儿 ACTIVE 连接', reaped)
    return reaped


# ── 出站客户端池（issue #144）────────────────────────────────
#
# 为什么不再每次新建：Windows 上构造 httpx.AsyncClient 会去加载系统证书库建 SSL
# 上下文，实测 **~1 秒**（Linux 上没这么夸张，所以这个问题只在原生 Windows 部署
# 上暴露）。面板的每个页面切换都要问上游几次（账号/状态/模型），于是「每次出站
# 新建客户端」直接表现成「切页面慢 1~3 秒」。共享之后同一套配置只建一次。
#
# 键里带**事件循环**：httpx 的客户端（连接池）绑在创建它的那个循环上，跨循环
# 复用会炸（同步路由里 `asyncio.run` 另起循环那条路就是例子，见
# `modelcatalog.fetch_ids_blocking`）。不同循环各建一个，互不干扰。
_CLIENTS: dict[tuple, tuple] = {}
_CLIENTS_MAX = 24


class _BorrowedClient:
    """借出去用的客户端：退出 `async with` 时**不关闭**（归还给池）。

    调用点大多是 `async with config.http_client(...) as client:` 的写法，所以这里
    只把「上下文管理」这层语义接过来，避免改十几个调用点。关闭由
    `close_clients()`（应用退出）或池满淘汰时统一做。

    另外**代理属性访问**（`__getattr__`）并让 `aclose()` 变成「归还」而不是真关：
    有几处调用点是不用 `async with`、自己 `client = http_client(...)` 然后
    `finally: await client.aclose()` 的写法（网关、Anthropic 兼容、测试台、Responses
    各一处）。共享之后，那些 `aclose()` 一旦真关，就会把别人正在用的连接池一起关掉
    ——并发下表现为「偶发请求失败」。所以借来的客户端只支持「还」，真关只发生在池
    淘汰与退出清理里。
    """

    __slots__ = ('_client',)

    def __init__(self, client) -> None:  # noqa: ANN001
        self._client = client

    def __getattr__(self, name: str):  # noqa: ANN201
        # 借用包装要能当客户端用（post/stream/headers/... 一律转发）
        return getattr(self._client, name)

    async def __aenter__(self):  # noqa: ANN201
        return self._client

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def aclose(self) -> None:
        """借用语义：只归还，不真关（共享客户端由池统一管理）。"""
        return None


def _timeout_key(tmo) -> tuple:  # noqa: ANN001
    return (tmo.connect, tmo.read, tmo.write, tmo.pool)


_INTERNAL_SUFFIXES = ('.local', '.internal', '.lan', '.docker', '.localhost')


def _is_internal_host(host: str | None) -> bool:
    """这个目标算不算「内网 / 本机」——算的话不该交给外部代理。

    覆盖三类：回环与常见内网别名、私有 / 链路本地 / 保留网段的 IP、**单标签主机名**
    （容器服务名 `workbuddy2api` 这类；公网域名一定带点）。
    """
    h = (host or '').strip().lower().rstrip('.')
    if not h:
        return False
    if h in ('localhost', 'host.docker.internal', 'host.containers.internal'):
        return True
    if h.endswith(_INTERNAL_SUFFIXES) or '.' not in h:
        # 单标签 = 内网 DNS（容器服务名、`myhost` 之类）。公网目标必然带点。
        return True
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_unspecified)


def _proxy_transport(proxy: str):  # noqa: ANN202
    """「内网/本机直连、其余走代理」的 httpx transport。

    用自定义 transport 而不是 `mounts=`：mounts 只能按主机名模式匹配，表达不了
    「私有网段」「单标签主机名」这两类，而它们恰恰是容器部署的常态（`workbuddy2api`、
    `host.docker.internal`、`10.x`…）。

    类建在这里而不是模块顶层，是因为 httpx 在本模块是**按需导入**的（保持冷启动
    不加载它）；每个 (循环, 超时, 代理) 组合只建一次客户端，这点构造开销可忽略。
    """
    import httpx

    class _DirectForInternalTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self._proxied = httpx.AsyncHTTPTransport(proxy=proxy)
            self._direct = httpx.AsyncHTTPTransport()

        async def handle_async_request(self, request):  # noqa: ANN001, ANN201
            transport = (self._direct if _is_internal_host(request.url.host)
                         else self._proxied)
            return await transport.handle_async_request(request)

        async def aclose(self) -> None:
            await self._proxied.aclose()
            await self._direct.aclose()

    return _DirectForInternalTransport()


def _build_client(tmo, proxy: str | None):  # noqa: ANN001, ANN202
    import httpx

    kwargs: dict = {'timeout': tmo, 'trust_env': False,
                    'limits': httpx.Limits(max_connections=XHX_POOL_MAX_CONNECTIONS,
                                           max_keepalive_connections=XHX_POOL_MAX_KEEPALIVE,
                                           keepalive_expiry=XHX_KEEPALIVE)}
    if proxy:
        kwargs['transport'] = _proxy_transport(proxy)
    # 进程内上游：发往 XHX_INTERNAL_BASE 的请求由小浣熊适配层直接处理（不走网络）。
    # 网关 / Anthropic / Responses / 测试台都按「上游 Base URL」转发，挂在这里就
    # 无需改动它们的转发代码。按需导入，避免 config 在启动早期就拉起业务模块。
    from .services.xhxupstream import XhxTransport
    kwargs['mounts'] = {XHX_INTERNAL_MOUNT: XhxTransport()}
    return httpx.AsyncClient(**kwargs)


async def close_clients() -> None:
    """关掉池里所有客户端（应用退出时调用；幂等）。"""
    clients = [entry[1] for entry in _CLIENTS.values()]
    _CLIENTS.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 —— 退出路径上的清理失败不该再抛
            continue


def _evict(loop) -> None:  # noqa: ANN001
    """池满了淘汰最早的一个（按插入顺序）。"""
    while len(_CLIENTS) > _CLIENTS_MAX:
        key = next(iter(_CLIENTS))
        entry = _CLIENTS.pop(key, None)
        if not entry or entry[1].is_closed:
            continue
        old_loop, client = entry
        try:
            if old_loop is loop:
                loop.create_task(client.aclose())      # 同一循环才能安全关闭
        except Exception:  # noqa: BLE001
            continue


def stored_http_proxy() -> str:
    """面板设置里存的出口代理；空串 = 没设过（回落到环境变量）。"""
    try:
        from . import db          # 延迟导入：config 被 db 反过来 import，顶层会成环
        value = db.get_setting('http_proxy', '')
    except Exception:             # noqa: BLE001 —— 读不到就当没设过，别让出站挂掉
        return ''
    return str(value or '').strip()


def effective_http_proxy() -> str:
    """当前生效的**全局**出口代理（面板设置优先、环境变量兜底，开关可关）。"""
    return global_http_proxy()


def http_client(timeout, *, connect: float | None = None, proxy: str | None = None,
                lane: str = ''):
    """统一的 httpx 客户端：默认忽略系统/环境代理，避免内网请求被代理劫持。

    需要走代理时显式设置 WB_HTTP_PROXY。

    timeout 可以传数字，也可以传已构造好的 httpx.Timeout。
    注意：httpx 不允许「Timeout 实例 + connect 关键字」同时传，
    因此传入实例时忽略 connect，避免 AssertionError。

    **返回的是借用语义的上下文管理器**（退出时不关客户端，见 `_BorrowedClient`）：
    同一事件循环 + 同一组超时/代理只建一次，连接池复用（issue #144：Windows 上
    每次新建要 ~1 秒，正好是页面切换的耗时）。

    `lane` 把客户端**按用途分池**（issue #161）：池是 httpx 的私有属性，缓存键
    一样就共用一个池，于是「批量刷积分的几十个请求」和「用户手点的单号测活」
    会互相排队——批量把池占满时，交互操作得等到 pool 超时才报 PoolTimeout，
    看起来像是「测活坏了」。给交互操作单独的 lane，两边各有各的连接预算。
    留空 = 默认车道（既有调用点全部不受影响）。
    """
    import httpx

    if isinstance(timeout, httpx.Timeout):
        tmo = timeout
    elif connect is not None:
        tmo = httpx.Timeout(timeout, connect=connect)
    else:
        tmo = httpx.Timeout(timeout)
    selected_proxy = effective_http_proxy() if proxy is None else proxy

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 事件循环外（同步夹具/脚本场景）：不缓存，按老样子建一个即用即弃的，
        # 免得把一个绑在未知循环上的客户端留在池里。
        return _build_client(tmo, selected_proxy)

    key = (*_timeout_key(tmo), selected_proxy or '', lane)
    entry = _CLIENTS.get(key)
    if entry is not None and entry[0] is loop and not entry[1].is_closed:
        return _BorrowedClient(entry[1])
    client = _build_client(tmo, selected_proxy)
    _CLIENTS[key] = (loop, client)
    _evict(loop)
    return _BorrowedClient(client)
