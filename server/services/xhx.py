"""小浣熊（xiaohuanxiong.com）上游协议：参数加密、登录、积分、模型目录、对话。

本模块只负责「怎么跟小浣熊说话」，不碰数据库、不做选号：
  · 账号存储与选号见 `xhxaccounts`；
  · OpenAI 兼容的进程内上游（网关转发的目标）见 `xhxupstream`；
  · 定时签到 / 积分同步见 `xhxtasks`。

协议要点（实测，来自原「小浣熊反代」项目）：
  · 手机号 / 验证码字段要先做 AES-128-CFB（key=senseraccoon2023，随机 16 字节 iv
    前置，整体 base64）——与网页前端同款；
  · llm/v1 非流式可用；v1 流式一律回 `invalid upstream stream response`；
  · llm/v2 有原生 SSE，但社区反馈对非官方客户端会触发 `429 / code 200108`，
    所以默认走 v1 + 本地合成流（见 xhxupstream）；
  · 业务接口的统一信封是 `{"code": 0, "data": ..., "message": ...}`，code 非 0 即失败。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import random
import time
from typing import Any

import httpx

from .. import config

logger = logging.getLogger(__name__)

AES_KEY = b'senseraccoon2023'

API_AUTH = '/api/web/auth/v1'
API_IAM = '/api/iam/v1'
API_POINTS = '/api/web/points/v1'
PATH_CATALOG = '/api/web/llm/v2/model_catalog'
PATH_CHAT_V1 = '/api/web/llm/v1/chat/completions'
PATH_CHAT_V2 = '/api/web/llm/v2/chat/completions'
PATH_DAILY = '/api/web/office/v3/setting_info'
PATH_DESKTOP_GRANT = '/api/web/desktop/v1/login/points/grant'
PATH_MOBILE_GRANT = '/api/web/mobile/v1/login/points/grant'
PATH_OFFICE = '/api/web/office/v3/chat-completions'

# 网页端办公模型：只走 office/v3（自带信封的原生流），不在 llm 模型目录里
OFFICE_MODEL = 'Office-Raccoon-Default'

# 业务信封里表示成功的 code：web 接口是 0，iam 接口是字符串 "OK"
OK_CODES = (None, 0, 'OK', 'ok')

# 积分任务按「客户端平台」归属：桌面端奖励与每日发放认 desktop-windows，
# 移动端奖励只认 app-android（app-ios / h5 都返回 granted:false）。
DESKTOP_HEADERS = {'x-client-platform': 'desktop-windows', 'x-client-version': 'v1.0.0'}
MOBILE_HEADERS = {'x-client-platform': 'app-android', 'x-client-version': '1.0.0'}


class XhxError(Exception):
    """小浣熊接口返回了明确的失败（带 HTTP 状态与业务码）。"""

    def __init__(self, message: str, status: int = 0, code: object = None,
                 payload: object = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload


# ── 工具 ─────────────────────────────────────────────────────────────

def encrypt_param(plain: str, iv: bytes | None = None) -> str:
    """前端同款参数加密：AES-128-CFB，iv 随机 16 字节前置，返回 base64(iv||ct)。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
    try:  # cryptography ≥ 47 把 CFB 挪到了 decrepit（旧位置 49 起删除）
        from cryptography.hazmat.decrepit.ciphers.modes import CFB
    except ImportError:  # pragma: no cover - 旧版本
        from cryptography.hazmat.primitives.ciphers.modes import CFB

    iv = iv if iv is not None else os.urandom(16)
    enc = Cipher(algorithms.AES(AES_KEY), CFB(iv)).encryptor()
    ct = enc.update(str(plain).encode('utf-8')) + enc.finalize()
    return base64.b64encode(iv + ct).decode('ascii')


def jwt_claims(token: str) -> dict:
    """不验签地读出 JWT 载荷（只用于取 sub / exp 这类展示字段）。"""
    try:
        part = str(token or '').split('.')[1]
        part += '=' * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part.encode('ascii')).decode('utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def mask_phone(phone: object) -> str:
    s = str(phone or '').strip()
    if len(s) <= 4:
        return '*' * len(s)
    keep = 3 if len(s) >= 8 else 2
    return s[:keep] + '*' * (len(s) - keep - 2) + s[-2:]


def headers(token: str | None = None, extra: dict | None = None,
            accept: str = 'application/json') -> dict:
    h = {
        'accept': accept,
        'content-type': 'application/json',
        'x-raccoon-language': config.XHX_LANGUAGE,
        'user-agent': config.XHX_USER_AGENT,
    }
    if extra:
        h.update(extra)
    if token:
        h['authorization'] = f'Bearer {token}'
    return h


def url(path: str) -> str:
    return f'{config.XHX_ORIGIN}{path}'


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return {'raw': resp.text[:400]}


def envelope(payload: Any) -> tuple[int | None, Any, str]:
    """拆业务信封：返回 (code, data, message)。不是信封形状时 code 为 None。"""
    if not isinstance(payload, dict):
        return None, payload, ''
    code = payload.get('code')
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        pass
    msg = str(payload.get('message') or payload.get('details') or '')
    return code, payload.get('data'), msg


def error_message(status: int, payload: Any) -> str:
    """把小浣熊的各种错误形状压成一行人话。"""
    if isinstance(payload, dict):
        err = payload.get('error')
        if isinstance(err, dict) and err.get('message'):
            return str(err.get('message'))
        if isinstance(err, str) and err:
            return err
        parts = [str(payload.get(k)) for k in ('message', 'details', 'biz_code') if payload.get(k)]
        if payload.get('code') not in OK_CODES:
            parts.append(f'code={payload.get("code")}')
        if isinstance(payload.get('status'), dict):
            st = payload['status']
            parts.append(f'{st.get("message") or ""} code={st.get("code")}')
        if payload.get('raw'):
            parts.append(str(payload.get('raw'))[:200])
        if parts:
            return ' / '.join(parts)
    return f'HTTP {status}'


def classify_failure(status: int, payload: Any) -> str:
    """把失败归类，决定账号池怎么处置这个号：

      auth  —— 凭证失效（401 / 200003 / AUTH_*）：标记失效，等待重新登录；
      rate  —— 限流 / 风控（429 / 200108）：冷却一段时间；
      quota —— 积分不足：冷却到次日；
      model —— 模型不存在：与账号无关，不换号；
      other —— 其它（5xx 等）：与账号关系不明，记一笔但不处置。
    """
    text = json.dumps(payload, ensure_ascii=False).lower() if payload is not None else ''
    code = payload.get('code') if isinstance(payload, dict) else None
    biz = str(payload.get('biz_code') or '') if isinstance(payload, dict) else ''
    if status == 401 or code in (200003, 200004) or biz.upper().startswith('AUTH'):
        return 'auth'
    if (status == 429 or code in (200108, 200109)
            or any(w in text for w in ('200108', '200109', 'rate limit', '非官方客户端', '临时限制使用'))):
        return 'rate'
    if any(w in text for w in ('积分不足', '余额不足', 'insufficient', 'not enough points',
                               'points not enough', 'quota')):
        return 'quota'
    if status == 404 and 'model' in text:
        return 'model'
    if status == 403:
        # 边缘层（nginx / WAF）的空 body 403 与凭证无关：实测服务器 IP 请求
        # /points/v1/balance 会被 x-tt-system-error 拦下，而同一 token 的 chat
        # 仍然 200。这种情况不能把账号标记为失效，否则整个池子会被误判。
        if text and any(w in text for w in ('auth', 'unauthorized', 'token', 'expired',
                                            '200003', '200004', '凭证', '登录')):
            return 'auth'
        return 'other'
    return 'other'


def v2_restriction_ttl(status: int, payload: Any) -> float:
    """返回 llm/v2 通道限制的建议静默秒数（0 表示非 v2 专属限制）：
      · 200109 / 非官方客户端 / 临时限制使用 → 7200~7800s（错峰重探，避免全池同秒唤醒）；
      · 200108（瞬时并发人数多 / 频率高）→ 45s（短暂退避即可恢复原生流，不应误封 2 小时）。
    """
    text = json.dumps(payload, ensure_ascii=False).lower() if payload is not None else ''
    code = payload.get('code') if isinstance(payload, dict) else None
    st_code = (payload.get('status') or {}).get('code') if isinstance(payload, dict) and isinstance(payload.get('status'), dict) else None
    err_code = (payload.get('error') or {}).get('code') if isinstance(payload, dict) and isinstance(payload.get('error'), dict) else None
    codes = {str(c) for c in (code, st_code, err_code) if c is not None}
    if '200109' in codes or any(w in text for w in ('200109', '非官方客户端', '临时限制使用')):
        return 7200.0 + random.uniform(0.0, 600.0)
    if '200108' in codes or '200108' in text:
        return 45.0
    return 0.0


def is_v2_restricted(status: int, payload: Any) -> bool:
    """是否为 llm/v2 通道级限制（200108 / 200109）：v2 选号绕开该号重试，不直接把账号打进全局冷却。"""
    return v2_restriction_ttl(status, payload) > 0


def _client(timeout: float | None = None):
    return config.http_client(timeout or config.XHX_TIMEOUT, connect=10, lane='xhx')


async def _request(method: str, path: str, *, token: str | None = None,
                   body: Any = None, extra: dict | None = None,
                   params: dict | None = None,
                   timeout: float | None = None) -> tuple[int, Any, httpx.Response]:
    async with _client(timeout) as client:
        resp = await client.request(
            method, url(path), headers=headers(token, extra),
            json=body if method != 'GET' else None, params=params)
    return resp.status_code, _json(resp), resp


async def _call(method: str, path: str, **kw) -> Any:
    """调一个业务信封接口，成功返回 data，失败抛 XhxError。"""
    status, payload, _resp = await _request(method, path, **kw)
    code, data, _msg = envelope(payload)
    if status != 200 or (code not in OK_CODES):
        raise XhxError(error_message(status, payload), status, code, payload)
    return data


# ── 账号 / 登录 ───────────────────────────────────────────────────────

async def user_info(token: str) -> dict:
    data = await _call('GET', f'{API_AUTH}/user_info', token=token)
    return data if isinstance(data, dict) else {}


async def confirm_session(token: str) -> str:
    """用 access_token 换业务会话（Set-Cookie: xhx_token）；换不到就沿用 access_token。"""
    try:
        status, _payload, resp = await _request('POST', f'{API_AUTH}/iam/confirm',
                                                token=token, body={})
    except Exception as exc:  # noqa: BLE001
        logger.info('iam/confirm 失败，沿用 access_token：%s', exc)
        return token
    if status != 200:
        return token
    from urllib.parse import unquote

    for cookie in resp.headers.get_list('set-cookie'):
        pair = cookie.split(';', 1)[0].strip()
        if pair.startswith('xhx_token='):
            value = unquote(pair.split('=', 1)[1].strip())
            if value:
                return value
    return token


def authorize_url(state: str, redirect: str) -> str:
    """官方授权页地址（桌面端 loopback 流程）。

    实测约束：redirect 必须形如 `http://127.0.0.1:<端口>/auth/callback`，
    state 必须是 64 位十六进制。
    """
    from urllib.parse import quote

    return (f'{config.XHX_ORIGIN}/authorize?lang=zh&login_source=desktop'
            f'&desktop_callback=loopback&appname={quote(config.XHX_APP_NAME)}'
            f'&state={state}&redirect={quote(redirect, safe="")}')


async def exchange_code(code: str, state: str) -> str:
    """授权码换 access_token（授权码一次性，code=200035 表示已失效）。"""
    last: XhxError | None = None
    for body in ({'authorization_code': code, 'state': state}, {'authorization_code': code}):
        status, payload, _resp = await _request(
            'POST', f'{API_AUTH}/login_with_authorization_code', body=body)
        biz_code, data, _msg = envelope(payload)
        token = (data or {}).get('access_token') if isinstance(data, dict) else None
        token = token or (payload.get('access_token') if isinstance(payload, dict) else None)
        if token:
            return str(token)
        last = XhxError(error_message(status, payload), status, biz_code, payload)
        if biz_code != 100004:          # 100004 = 参数不被接受，换另一种 body 再试
            break
    raise last or XhxError('授权码换取失败')


async def sms_login(phone: str, code: str, nation: str = '86') -> str:
    """手机验证码登录（验证码需先在官方页面/App 里发送）。返回 access_token。"""
    body = {
        'nation_code': str(nation or '86').lstrip('+'),
        'phone': encrypt_param(phone),
        'sms_code': encrypt_param(code),
        'utm_source': '',
        'inviter_user_id': '',
        'registration_attribution': {'registration_source': 'web'},
    }
    status, payload, _resp = await _request('POST', f'{API_AUTH}/login_with_sms', body=body)
    biz_code, data, _msg = envelope(payload)
    token = (data or {}).get('access_token') if isinstance(data, dict) else None
    if not token:
        raise XhxError(error_message(status, payload), status, biz_code, payload)
    return str(token)


async def refresh_token(refresh: str) -> tuple[str, str]:
    """滚动续期：`POST /auth/v1/refresh {refresh_token}`，返回 (access_token, refresh_token)。

    小浣熊的 access / refresh 通常是同一个 JWT；上游没轮换 refresh_token 时返回空串，
    调用方沿用旧值。注意：同一账号若在别处（官方客户端 / 其它工具）也在续期，
    会互相把对方顶掉。
    """
    status, payload, _resp = await _request(
        'POST', f'{API_AUTH}/refresh', body={'refresh_token': refresh})
    biz_code, data, _msg = envelope(payload)
    data = data if isinstance(data, dict) else {}
    new = str(data.get('access_token') or '')
    if status != 200 or biz_code not in OK_CODES or not new:
        raise XhxError(error_message(status, payload), status, biz_code, payload)
    return new, str(data.get('refresh_token') or '')


# ── 微信扫码登录 ─────────────────────────────────────────────────────

async def qr_create() -> dict:
    """申请扫码会话。返回 {code, content(二维码内容), expires_in, poll_interval}。"""
    from urllib.parse import urlencode

    data = await _call('POST', f'{API_IAM}/auth/mp/qrcode', body={})
    if not isinstance(data, dict) or not data.get('qrcode_code') or not data.get('scan_path'):
        raise XhxError('创建二维码失败：上游没有返回 qrcode_code / scan_path', 502, None, data)
    path = '/' + str(data['scan_path']).split('?', 1)[0].lstrip('/')
    query = urlencode({'code': data['qrcode_code'], 'appname': '商汤小浣熊', 'source': 'platform'})
    return {
        'code': str(data['qrcode_code']),
        'content': f'{config.XHX_ORIGIN}{path}?{query}',
        'expires_in': int(data.get('expires_in') or 300),
        'poll_interval': max(1, int(data.get('poll_interval') or 2)),
    }


def invite_link(code: str) -> str:
    """官方「邀请好友」弹窗里复制 / 画成二维码的链接（与网页前端同一规则）。"""
    from urllib.parse import quote
    return f'{config.XHX_ORIGIN}/events/refer?code={quote(str(code), safe="")}'


async def qr_poll(code: str) -> dict:
    """查询扫码状态：pending / logging（已扫码待确认）/ success / canceled / expired。"""
    data = await _call('POST', f'{API_IAM}/auth/mp/qrcode/login', body={'qrcode_code': code})
    data = data if isinstance(data, dict) else {}
    return {'status': str(data.get('status') or 'pending'),
            'access_token': str(data.get('access_token') or '')}


# ── 积分 ─────────────────────────────────────────────────────────────

async def balance(token: str) -> dict:
    data = await _call('GET', f'{API_POINTS}/balance', token=token)
    return data if isinstance(data, dict) else {}


async def tasks(token: str) -> dict:
    data = await _call('GET', f'{API_POINTS}/tasks', token=token)
    return data if isinstance(data, dict) else {}


async def bills(token: str, offset: int = 0, limit: int = 50) -> list[dict]:
    data = await _call('GET', f'{API_POINTS}/bills', token=token,
                       params={'offset': offset, 'limit': limit})
    items = (data or {}).get('items') if isinstance(data, dict) else None
    return [x for x in (items or []) if isinstance(x, dict)]


async def daily_grant(token: str) -> dict:
    """每日积分发放：访问 setting_info 即按天幂等触发，重复调用无害。"""
    data = await _call('GET', PATH_DAILY, token=token, extra=DESKTOP_HEADERS)
    return data if isinstance(data, dict) else {}


async def desktop_grant(token: str) -> dict:
    """桌面端首登奖励（一次性）。返回 {granted, points}。"""
    data = await _call('POST', PATH_DESKTOP_GRANT, token=token, body={}, extra=DESKTOP_HEADERS)
    return _grant_result(data)


async def mobile_grant(token: str) -> dict:
    """移动端首登奖励（一次性）。返回 {granted, points}。"""
    data = await _call('POST', PATH_MOBILE_GRANT, token=token, body={}, extra=MOBILE_HEADERS)
    return _grant_result(data)


def _grant_result(data: Any) -> dict:
    data = data if isinstance(data, dict) else {}
    popup = data.get('popup') if isinstance(data.get('popup'), dict) else {}
    return {'granted': data.get('granted') is True, 'points': popup.get('points') or 0,
            'name': popup.get('display_name') or ''}


# ── 模型 ─────────────────────────────────────────────────────────────

async def model_catalog(token: str, *, include_hidden: bool | None = None) -> list[dict]:
    """模型清单（原始字段；默认按 XHX_INCLUDE_HIDDEN_MODELS 决定是否保留 visible=false 隐藏模型）。"""
    include = config.XHX_INCLUDE_HIDDEN_MODELS if include_hidden is None else bool(include_hidden)
    data = await _call('GET', PATH_CATALOG, token=token)
    out: list[dict] = []
    for cat in ((data or {}).get('categories') or []) if isinstance(data, dict) else []:
        if not isinstance(cat, dict):
            continue
        defaults: set[str] = set()
        dm = cat.get('default_model')
        if isinstance(dm, str) and dm.strip():
            defaults.add(dm.strip())
        dms = cat.get('default_models')
        if isinstance(dms, dict):
            for v in dms.values():
                if isinstance(v, str) and v.strip():
                    defaults.add(v.strip())
        for m in cat.get('models') or []:
            if not (isinstance(m, dict) and m.get('model_name')):
                continue
            if not include and m.get('visible') is False:
                continue
            item = dict(m)
            if item['model_name'] in defaults:
                item['is_default'] = True
            out.append(item)
    return out


# ── 对话 ─────────────────────────────────────────────────────────────

_LAST_POOL_HEAL_AT = 0.0
_POOL_HEAL_INTERVAL = 30.0


async def _maybe_heal_pool(client, *, force: bool = False) -> None:  # noqa: ANN001
    global _LAST_POOL_HEAL_AT
    now_mono = time.monotonic()
    if not force and (now_mono - _LAST_POOL_HEAL_AT) < _POOL_HEAL_INTERVAL:
        return
    _LAST_POOL_HEAL_AT = now_mono
    await config.reap_orphan_pool_connections(client)


def _pool_timeout() -> float:
    raw = getattr(config, 'XHX_POOL_TIMEOUT', 15.0)
    return max(0.01, float(15.0 if raw is None else raw))


def _chat_timeout() -> httpx.Timeout:
    return httpx.Timeout(config.XHX_CHAT_TIMEOUT, connect=15.0, write=120.0, pool=_pool_timeout())


def _v2_timeout() -> httpx.Timeout:
    return httpx.Timeout(config.XHX_V2_READ_TIMEOUT, connect=10.0, write=120.0, pool=_pool_timeout())


async def chat_v1(token: str, payload: dict) -> tuple[int, Any]:
    """llm/v1 非流式。返回 (HTTP 状态, JSON)。"""
    body = dict(payload)
    body['stream'] = False
    body.pop('stream_options', None)
    async with config.http_client(_chat_timeout(), lane='xhx-chat') as client:
        await _maybe_heal_pool(client)
        try:
            resp = await client.post(url(PATH_CHAT_V1), headers=headers(token), json=body)
        except httpx.PoolTimeout:
            await _maybe_heal_pool(client, force=True)
            raise
    return resp.status_code, _json(resp)


async def chat_v2_open(token: str, payload: dict) -> httpx.Response:
    """打开 llm/v2 原生流。调用方负责 `aclose()` 返回的响应。"""
    body = dict(payload)
    body['stream'] = True
    client = config.http_client(_v2_timeout(), lane='xhx-chat')
    await _maybe_heal_pool(client)
    req = client.build_request('POST', url(PATH_CHAT_V2),
                               headers=headers(token, accept='text/event-stream'), json=body)
    try:
        return await client.send(req, stream=True)
    except httpx.PoolTimeout:
        await _maybe_heal_pool(client, force=True)
        raise


def _text_of(content: Any) -> str:
    """OpenAI content（字符串或 parts 数组）→ 纯文本（office/v3 只收文本）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(str(p.get('text') or '') for p in content
                       if isinstance(p, dict) and p.get('type') in ('text', 'input_text'))
    return ''


def office_body(payload: dict) -> dict:
    """OpenAI 请求体 → office/v3 请求体（实测形状，来自原「小浣熊反代」）。"""
    max_new = payload.get('max_tokens') or payload.get('max_completion_tokens') or 2000
    return {
        'model': OFFICE_MODEL,
        'stream': True,
        'verbose': True,
        'max_new_tokens': max_new,
        'messages': [{'role': str(m.get('role') or 'user'), 'type': 'text',
                      'content': _text_of(m.get('content'))}
                     for m in payload.get('messages') or [] if isinstance(m, dict)],
    }


async def office_open(token: str, payload: dict) -> httpx.Response:
    """打开 office/v3 原生流（自带 {data:{choices,usage},status} 信封）。调用方负责 aclose。"""
    client = config.http_client(_chat_timeout(), lane='xhx-chat')
    await _maybe_heal_pool(client)
    req = client.build_request('POST', url(PATH_OFFICE),
                               headers=headers(token, accept='text/event-stream'),
                               json=office_body(payload))
    try:
        return await client.send(req, stream=True)
    except httpx.PoolTimeout:
        await _maybe_heal_pool(client, force=True)
        raise


def now() -> int:
    return int(time.time())
