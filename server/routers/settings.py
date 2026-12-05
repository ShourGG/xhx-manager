"""全局设置：出口代理、模型映射、价目、网关 CORS 与管理端用户。"""
from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config, db, security
from ..services import pricing
from ..iputil import client_ip
from ..services import gatewaycors, modelmap

router = APIRouter(prefix='/api', tags=['settings'])

_MASK = '***'


def _masked(url: str) -> str:
    """代理地址打码：密码换成 ***（用户名保留，便于认出是哪条）。"""
    if not url:
        return ''
    try:
        parts = urlsplit(url)
    except ValueError:
        return _MASK
    if parts.password is None:
        return url
    user = parts.username or ''
    host = parts.hostname or ''
    port = f':{parts.port}' if parts.port else ''
    return urlunsplit((parts.scheme, f'{user}:{_MASK}@{host}{port}', parts.path, parts.query, ''))


def _normalize_proxy(raw: str) -> str:
    try:
        parts = urlsplit(raw)
        ok = parts.scheme in ('http', 'https', 'socks5', 'socks5h') and bool(parts.hostname)
        _ = parts.port
    except ValueError:
        ok = False
    if not ok:
        raise ValueError('需要 http:// https:// socks5:// 或 socks5h:// 形式的代理地址')
    return raw.rstrip('/')


# ── 出口代理（访问小浣熊用）────────────────────────────────────────
@router.get('/settings/proxy')
def get_proxy_settings(user: dict = Depends(security.require_session_admin)) -> dict:
    """当前出口代理配置（脱敏）+ 生效来源。"""
    stored = config.stored_http_proxy()
    enabled = db.get_setting('global_proxy_enabled', True) is not False
    effective = config.effective_http_proxy()
    source = ('off' if not enabled else
              'panel' if stored else 'env' if config.HTTP_PROXY else 'none')
    return {
        'global_proxy_enabled': bool(enabled),
        'http_proxy': _masked(stored),
        'http_configured': bool(stored),
        'env_http_proxy': _masked(config.HTTP_PROXY),
        'effective': _masked(effective),
        'source': source,
        'probe_url': config.XHX_ORIGIN,
    }


@router.put('/settings/proxy')
def save_proxy_settings(request: Request, body: dict = Body(...),
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """保存出口代理。地址里的密码若是 `***`（界面回显值）则沿用已存的；空串 = 清除。"""
    changed: list[str] = []
    if 'global_proxy_enabled' in body:
        db.set_setting('global_proxy_enabled', bool(body.get('global_proxy_enabled')))
        changed.append(f"global_proxy_enabled={bool(body.get('global_proxy_enabled'))}")
    if 'http_proxy' in body:
        raw = str(body.get('http_proxy') or '').strip()
        if not raw:
            db.set_setting('http_proxy', '')
            changed.append('http_proxy=清除')
        else:
            stored = config.stored_http_proxy()
            if _MASK in raw:
                if not stored:
                    raise HTTPException(status_code=400, detail='地址里还有 ***，请粘贴完整地址')
                try:
                    old = urlsplit(stored)
                    raw = raw.replace(_MASK, old.password or '')
                except ValueError:
                    raise HTTPException(status_code=400, detail='已存地址无法解析，请粘贴完整地址') from None
            try:
                value = _normalize_proxy(raw)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            db.set_setting('http_proxy', value)
            changed.append(f'http_proxy={_masked(value)}')
    if changed:
        security.audit(user, 'update_proxy_settings', '',
                       f'{"；".join(changed)}；来源 {client_ip(request)}')
    return get_proxy_settings(user)


@router.post('/settings/proxy/probe')
async def probe_proxy(user: dict = Depends(security.require_session_admin)) -> dict:
    """用当前出口配置访问一次小浣熊首页，回报连通性与耗时。"""
    started = time.time()
    try:
        async with config.http_client(15, connect=8) as client:
            resp = await client.get(config.XHX_ORIGIN + '/')
        ms = int((time.time() - started) * 1000)
        return {'ok': resp.status_code < 500, 'status': resp.status_code, 'ms': ms,
                'via': _masked(config.effective_http_proxy()) or '直连'}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': str(exc) or type(exc).__name__,
                'ms': int((time.time() - started) * 1000),
                'via': _masked(config.effective_http_proxy()) or '直连'}


# ── 模型别名映射 ─────────────────────────────────────────
@router.get('/settings/model-map')
def get_model_map(user: dict = Depends(security.current_user)) -> dict:
    return db.get_setting('model_map', {}) or {}


@router.post('/settings/model-map')
def save_model_map(body: dict[str, str], user: dict = Depends(security.require_admin)) -> dict:
    """保存映射表。键既可以是真实别名，也可以是兜底的 `*`（issue #173）。

    校验集中在 `services/modelmap.validate`：这里只拒「落库后一定会坏」的那一类
    —— 目前只有「目标写成 `*`」（查表会把 `*` 当模型名发给上游，而界面上显示着
    "已设置兜底"，用户从报错里反推不出原因）。

    ValueError 要**转成 400**：服务端校验按 4xx 送达，浏览器里才能把 detail 那句
    原因显示出来；漏了这一步它就是 500，用户只看到「服务器错误」而拿不到该改什么
    （浏览器验收里真踩到过：直接调接口写 `{"*": "*"}` 得到的是 500 空 body）。
    """
    try:
        clean = modelmap.validate(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.set_setting('model_map', clean)
    return clean

# ── 计费价目（issue #380）────────────────────────────────
#
# 价目表默认随版本分发（server/services/pricing.json）。管理员可以在这里覆盖：
# 官方调价后不必等上游发版，改完立刻生效。**只影响之后的调用** —— 已经落库的
# 费用按当时的价目算好并存着，不会被改写（历史账不跟着变，见 pricing 模块说明）。
@router.get('/settings/pricing')
def get_pricing(user: dict = Depends(security.current_user)) -> dict:
    """价目表 + 当前生效档 + 是否用了覆盖 + 节假日表缺哪些年份。"""
    return pricing.describe()


def _validate_pricing(body: Any) -> dict | None:
    """校验覆盖价目：结构不对就 400，别把坏数据落库。

    只拦「落库后一定算错」的形态：版本列表里每一条都得有可解析的
    `effective_from` 和至少一个模型；单价必须是数字。宁可拒绝，也不要存进去
    之后让整张费用表变成「—」——那种故障没有报错，只有沉默。
    """
    if body in (None, {}, []):
        return None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail='价目表必须是 JSON 对象')
    versions = body.get('versions')
    if versions is None:
        return None
    if not isinstance(versions, list):
        raise HTTPException(status_code=400, detail='versions 必须是数组')
    clean_versions: list[dict] = []
    for idx, item in enumerate(versions):
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail=f'第 {idx + 1} 条价目不是对象')
        start = str(item.get('effective_from') or '').strip()
        try:
            time.strptime(start, '%Y-%m-%d')
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f'第 {idx + 1} 条价目的 effective_from 不是 YYYY-MM-DD：{start!r}',
            ) from None
        models = item.get('models')
        if not isinstance(models, dict) or not models:
            raise HTTPException(status_code=400,
                                detail=f'第 {idx + 1} 条价目没有 models')
        for name, table in models.items():
            if not isinstance(table, dict):
                raise HTTPException(status_code=400,
                                    detail=f'{name} 的价目不是对象')
            for field in ('cache_hit', 'cache_miss', 'output'):
                band = table.get(field)
                if band is None:
                    continue
                if not isinstance(band, dict):
                    raise HTTPException(status_code=400,
                                        detail=f'{name}.{field} 必须是 {{peak, off_peak}}')
                for key, val in band.items():
                    if key not in ('peak', 'off_peak'):
                        raise HTTPException(status_code=400,
                                            detail=f'{name}.{field} 只能有 peak / off_peak')
                    if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 0:
                        raise HTTPException(status_code=400,
                                            detail=f'{name}.{field}.{key} 必须是非负数字')
            if 'cache_miss' not in table or 'output' not in table:
                raise HTTPException(status_code=400,
                                    detail=f'{name} 至少要给 cache_miss 与 output 两档价')
        clean_versions.append(item)
    out = {'versions': clean_versions}
    if isinstance(body.get('model_aliases'), dict):
        out['model_aliases'] = body['model_aliases']
    if body.get('currency'):
        out['currency'] = str(body['currency'])
    return out


@router.put('/settings/pricing')
def save_pricing(body: Any = Body(None),
                 user: dict = Depends(security.require_admin)) -> dict:
    """保存（或清除）覆盖价目。传 null / 空对象 = 恢复成随版本分发的那份。

    `Body(None)` 而不是 `Body(...)`：清除覆盖最自然的请求就是 body 为 `null`，
    而 `...` 会把 null 判成「字段缺失」回 422 —— 界面上就变成「恢复默认」按钮
    报错，还看不出是为什么。
    """
    clean = _validate_pricing(body)
    pricing.set_override(clean)
    pricing.invalidate()
    return pricing.describe()


# ── 网关 CORS（issue #445）────────────────────────────────────
#
# 与 `WB_CORS_ORIGINS`（管理面 / Cookie）是两套：这里管 `/v1`、`/v2` 数据面，
# 鉴权走 Bearer，所以可以允许 `*`。详见 services/gatewaycors.py 的模块说明。
@router.get('/settings/gateway-cors')
def get_gateway_cors(user: dict = Depends(security.require_admin)) -> dict:
    return {
        **gatewaycors.settings(),
        # 管理面的来源白名单不在面板上改（改错等于把控制台交出去），
        # 但要让用户看得见「为什么 /api 还是跨域失败」。
        'admin_origins': list(config.CORS_ORIGINS),
        'max_origins': gatewaycors.MAX_ORIGINS,
        'prefixes': list(gatewaycors.DATA_API_PREFIXES),
    }


@router.put('/settings/gateway-cors')
def save_gateway_cors(body: dict, request: Request,
                      user: dict = Depends(security.require_admin)) -> dict:
    """保存网关 CORS。改完即时生效（中间件每请求现读设置，不需要重启）。"""
    try:
        result = gatewaycors.save_settings(body or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_gateway_cors', '',
                   f"开关={'开' if result['enabled'] else '关'}；"
                   f"来源={','.join(result['origins']) or '（空）'}；"
                   f"缓存={result['max_age']}s；来源 {client_ip(request)}",
                   ip=client_ip(request))
    return {**result, 'max_origins': gatewaycors.MAX_ORIGINS,
            'prefixes': list(gatewaycors.DATA_API_PREFIXES),
            'admin_origins': list(config.CORS_ORIGINS)}


# ── 管理端用户 ───────────────────────────────────────────
class UserIn(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1)
    role: str = Field(pattern='^(admin|viewer)$')


class UserPatch(BaseModel):
    password: str | None = None
    role: str | None = Field(default=None, pattern='^(admin|viewer)$')


def _public(cfg: dict) -> list[dict]:
    return [{'username': u['username'], 'role': u.get('role', 'viewer')} for u in cfg.get('users', [])]


@router.get('/users')
def list_users(user: dict = Depends(security.current_user)) -> list[dict]:
    return _public(security.load_users())


@router.post('/users')
def add_user(body: UserIn, request: Request,
             user: dict = Depends(security.require_session_admin)) -> dict:
    """新建管理用户。

    审计是必须的：上次入侵里攻击者正是「先建自己的账号、再正常登录」，
    而这一步当时没有任何记录。新建用户写随机 sv，避免同名重建后旧 cookie 复活。
    """
    pw = str(body.password)
    problem = security.password_problem(pw, body.username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    cfg = security.load_users()
    if any(u.get('username') == body.username for u in cfg.get('users', [])):
        raise HTTPException(status_code=409, detail='用户名已存在')
    cfg.setdefault('users', []).append({
        'username': body.username,
        'role': body.role,
        'pwd_hash': security.make_hash(pw),
        # 随机初始 sv：删除同名用户再重建时，不会让旧会话「复活」
        'sv': secrets.randbelow(1 << 30),
    })
    security.save_users(cfg)
    ip = client_ip(request)
    security.audit(user, 'add_user', body.username,
                   f'角色={body.role}；来源 {ip}', ip=ip)
    return {'username': body.username, 'role': body.role}


@router.patch('/users/{username}')
def update_user(username: str, body: UserPatch, request: Request,
                user: dict = Depends(security.require_session_admin)) -> dict:
    """改密码 / 改角色。

    两种改动都必须**吊销该用户既有会话**：
      - 改密码：否则被盗会话在改密码后仍能用到过期（7 天）——本次事故里攻击者
        改掉 admin 密码后，真正管理员手里的旧会话不该还能管理后台
      - 改角色：权限必须立即生效，不能等 cookie 过期（载荷里的 role 只是快照）

    吊销按用户进行（递增其 sv），不影响其他已登录用户。
    """
    cfg = security.load_users()
    target = next((u for u in cfg.get('users', []) if u.get('username') == username), None)
    if not target:
        raise HTTPException(status_code=404, detail='用户不存在')

    changed_pwd = changed_role = False
    if body.password:
        pw = str(body.password)
        # 管理端是公网入口：弱口令等于没有防护，统一走与启动时相同的策略。
        problem = security.password_problem(pw, username)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        target['pwd_hash'] = security.make_hash(pw)
        changed_pwd = True
    if body.role and body.role != target.get('role'):
        admins = [u for u in cfg.get('users', []) if u.get('role') == 'admin']
        if target.get('role') == 'admin' and len(admins) <= 1:
            raise HTTPException(status_code=400, detail='至少保留一个管理员')
        target['role'] = body.role
        changed_role = True

    if changed_pwd or changed_role:
        try:
            target['sv'] = int(target.get('sv') or 0) + 1
        except (TypeError, ValueError):
            target['sv'] = 1

    security.save_users(cfg)
    if changed_pwd and username == 'admin':
        # 改掉初始密码后，把 issue #179 留的那份明文副本抹掉 ——
        # 这里只存了初始 admin 密码，改其他用户的密码不应让它失效。
        security.clear_initial_password_file()
    if changed_pwd or changed_role:
        parts = []
        if changed_pwd:
            parts.append('改密码')
        if changed_role:
            parts.append('改角色')
        ip = client_ip(request)
        security.audit(user, 'update_user', username,
                       '、'.join(parts) + f'；来源 {ip}', ip=ip)
    # 把自己的密码改了，当前会话也会失效——前端据此提示重新登录
    self_revoked = bool(changed_pwd and username == user.get('username'))
    return {
        'username': target['username'],
        'role': target.get('role', 'viewer'),
        'sessions_revoked': changed_pwd or changed_role,
        'relogin_required': self_revoked,
    }


@router.delete('/users/{username}')
def delete_user(username: str, request: Request,
                user: dict = Depends(security.require_session_admin)) -> dict:
    cfg = security.load_users()
    users = cfg.get('users', [])
    target = next((u for u in users if u.get('username') == username), None)
    if not target:
        raise HTTPException(status_code=404, detail='用户不存在')
    admins = [u for u in users if u.get('role') == 'admin']
    if target.get('role') == 'admin' and len(admins) <= 1:
        raise HTTPException(status_code=400, detail='至少保留一个管理员')
    if target.get('username') == user.get('username'):
        raise HTTPException(status_code=400, detail='不能删除当前登录用户')
    cfg['users'] = [u for u in users if u.get('username') != username]
    security.save_users(cfg)
    if target.get('username') == 'admin':
        # 被删掉的就是初始账号，那份明文初始密码也随之失效。
        security.clear_initial_password_file()
    security.audit(user, 'delete_user', username, f'来源 {client_ip(request)}')
    return {'ok': True}


@router.get('/audit-logs')
def audit_logs(
    limit: int = 200,
    offset: int = 0,
    user: dict = Depends(security.require_admin),
) -> dict:
    """管理端审计日志（登录、改密码、增删用户、改安全配置等）。

    仅管理员可读：里面含用户名与来源 IP，属于敏感信息。
    """
    return {
        'items': db.list_audit_logs(limit=limit, offset=offset),
        'total': db.count_audit_logs(),
    }
