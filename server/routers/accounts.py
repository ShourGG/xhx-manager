"""小浣熊账号管理：列表、添加（OAuth / 验证码 / 令牌）、签到、刷新、启停、删除。

令牌只进不出：所有接口返回的账号视图都不含 token（见 xhxaccounts.public）。

OAuth 授权的回调约束（小浣熊实测）：redirect 必须是
`http://127.0.0.1:<端口>/auth/callback`。因此：
  · 面板就在本机、并且用 127.0.0.1 访问时，浏览器授权后直接回到本服务的
    `/auth/callback`，自动完成入库；
  · 面板在远程服务器上时，浏览器会跳到一个打不开的 127.0.0.1 地址——把地址栏里
    的完整 URL 复制回面板（「粘贴回调地址」）即可完成。
`/auth/callback` 无需登录，但只接受本服务签发过、且未过期的 state（64 位随机
十六进制），陌生 state 一律拒绝。

权限：把凭据写进账号池（各种登录 / 导入）、删除账号、轮换令牌都**只对会话管理员
开放**（API Token 即便是 admin scope 也不行），与「清空日志」「改安全策略」同级；
签到 / 刷新 / 启停这类日常动作 admin 令牌可调。
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .. import config, db, security
from ..iputil import client_ip
from ..services import modelcatalog, xhx, xhxaccounts, xhxtasks, xhxupstream
from ..services.errtext import err_text

router = APIRouter(prefix='/api', tags=['accounts'])
callback_router = APIRouter(tags=['accounts'])

OAUTH_TTL = 10 * 60
_oauth: dict[str, dict] = {}
QR_TTL = 6 * 60
_qr: dict[str, dict] = {}


def _prune_oauth() -> None:
    now = time.time()
    for k in [k for k, v in _oauth.items() if now - v['created'] > OAUTH_TTL * 2]:
        _oauth.pop(k, None)
    for k in [k for k, v in _qr.items() if now - v['created'] > QR_TTL * 2]:
        _qr.pop(k, None)


def _acct_or_404(account_id: int) -> dict:
    acct = xhxaccounts.get(account_id)
    if not acct:
        raise HTTPException(status_code=404, detail='账号不存在')
    return acct


async def _finish_login(access_token: str, source: str, name: str = '') -> dict:
    access_token = str(access_token or '').strip()
    if access_token.lower().startswith('bearer '):
        access_token = access_token[7:].strip()
    if not access_token or access_token.count('.') != 2:
        raise HTTPException(status_code=400, detail='令牌格式不对（应为 JWT：xxx.yyy.zzz）')
    business = await xhx.confirm_session(access_token)
    try:
        me = await xhx.user_info(business)
    except xhx.XhxError as exc:
        if xhx.classify_failure(exc.status, exc.payload) == 'auth':
            raise HTTPException(status_code=400, detail=f'令牌无效或已过期：{exc}') from exc
        me = {}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f'无法连接小浣熊：{err_text(exc)}') from exc
    try:
        acct = xhxaccounts.upsert_login(
            token=business, access_token=access_token, source=source,
            name=name or str(me.get('name') or ''), phone=xhx.mask_phone(me.get('phone')))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await xhxtasks.refresh_account(acct)
    modelcatalog.invalidate()
    return xhxaccounts.public(xhxaccounts.get(acct['id']) or acct)


# ── 列表 / 设置 ──────────────────────────────────────────────────────

@router.get('/accounts')
def list_accounts(user: dict = Depends(security.current_user)) -> dict:
    return {
        'items': xhxaccounts.list_public(),
        'summary': xhxaccounts.summary(),
        'last_run': xhxtasks.last_run(),
    }


@router.get('/accounts/summary')
def accounts_summary(user: dict = Depends(security.current_user)) -> dict:
    return xhxaccounts.summary()


class SettingsBody(BaseModel):
    auto_checkin: bool | None = None
    auto_refresh: bool | None = None
    auto_renew: bool | None = None
    checkin_time: str | None = Field(default=None, max_length=5)
    stream_mode: str | None = Field(default=None, max_length=8)


@router.get('/accounts/settings')
def get_settings(user: dict = Depends(security.current_user)) -> dict:
    return {**xhxtasks.settings(), 'stream_mode': xhxupstream.stream_mode(),
            'stream_modes': list(xhxupstream.MODES)}


@router.put('/accounts/settings')
def put_settings(body: SettingsBody, request: Request,
                 user: dict = Depends(security.require_admin)) -> dict:
    patch = body.model_dump(exclude_none=True)
    mode = patch.pop('stream_mode', None)
    if mode is not None:
        mode = mode.strip().lower()
        if mode not in xhxupstream.MODES:
            raise HTTPException(status_code=400, detail=f'流式策略只能是 {"/".join(xhxupstream.MODES)}')
        db.set_setting('xhx_stream_mode', mode)
    try:
        saved = xhxtasks.save_settings(patch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'account.settings', '', json.dumps({**saved, 'stream_mode': mode},
                                                            ensure_ascii=False), client_ip(request))
    return get_settings(user)


@router.post('/accounts/run-tasks')
async def run_tasks(user: dict = Depends(security.require_admin)) -> dict:
    return await xhxtasks.run_once()


# ── 添加账号 ─────────────────────────────────────────────────────────

class OAuthStartBody(BaseModel):
    # 授权页对回调端口的约束（实测）：1024 – 65535
    port: int | None = Field(default=None, ge=1024, le=65535)


@router.post('/accounts/login/oauth/start')
def oauth_start(request: Request, body: OAuthStartBody = Body(default_factory=OAuthStartBody),
                user: dict = Depends(security.require_session_admin)) -> dict:
    _prune_oauth()
    state = secrets.token_hex(32)
    port = body.port or config.PORT
    if not 1024 <= port <= 65535:
        raise HTTPException(status_code=400, detail=f'回调端口 {port} 不在 1024–65535 之间（授权页不接受），请改用其它端口')
    redirect = f'http://127.0.0.1:{port}/auth/callback'
    _oauth[state] = {'created': time.time(), 'status': 'pending', 'owner': user.get('username'),
                     'result': None, 'error': ''}
    return {'state': state, 'url': xhx.authorize_url(state, redirect), 'redirect': redirect,
            'expires_in': OAUTH_TTL}


async def _complete_oauth(state: str, code: str) -> dict:
    entry = _oauth.get(state)
    if not entry or time.time() - entry['created'] > OAUTH_TTL:
        raise HTTPException(status_code=400, detail='授权会话不存在或已过期，请重新发起')
    if entry['status'] == 'done' and entry.get('result'):
        return entry['result']
    try:
        access = await xhx.exchange_code(code, state)
    except xhx.XhxError as exc:
        entry.update(status='error', error=str(exc))
        raise HTTPException(status_code=400, detail=f'授权码兑换失败：{exc}') from exc
    try:
        result = await _finish_login(access, 'oauth')
    except HTTPException as exc:
        entry.update(status='error', error=str(exc.detail))
        raise
    entry.update(status='done', result=result)
    return result


class OAuthCompleteBody(BaseModel):
    callback_url: str = Field(default='', max_length=4000)
    code: str = Field(default='', max_length=512)
    state: str = Field(default='', max_length=128)


@router.post('/accounts/login/oauth/complete')
async def oauth_complete(body: OAuthCompleteBody, request: Request,
                         user: dict = Depends(security.require_session_admin)) -> dict:
    code, state = body.code.strip(), body.state.strip()
    if body.callback_url.strip():
        qs = parse_qs(urlsplit(body.callback_url.strip()).query)
        code = code or (qs.get('code') or [''])[0]
        state = state or (qs.get('state') or [''])[0]
    if not code or not state:
        raise HTTPException(status_code=400, detail='回调地址里没有 code / state')
    result = await _complete_oauth(state, code)
    security.audit(user, 'account.add', result.get('name') or result.get('uid'), 'oauth',
                   client_ip(request))
    return result


@router.get('/accounts/login/oauth/poll')
def oauth_poll(state: str, user: dict = Depends(security.require_session_admin)) -> dict:
    entry = _oauth.get(state)
    if not entry:
        return {'status': 'unknown'}
    if entry['status'] == 'pending' and time.time() - entry['created'] > OAUTH_TTL:
        return {'status': 'expired'}
    return {'status': entry['status'], 'error': entry.get('error') or '',
            'account': entry.get('result')}


@callback_router.get('/auth/callback', include_in_schema=False)
async def oauth_callback(code: str = '', state: str = '') -> HTMLResponse:
    """浏览器授权后回跳到这里（仅接受本服务签发的 state）。"""
    def page(title: str, text: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(
            f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
            f'<body style="font-family:sans-serif;padding:40px"><h3>{title}</h3><p>{text}</p></body>',
            status_code=status)

    if not code or not state or state not in _oauth:
        return page('授权未完成', '没有找到对应的授权会话。请回到管理面板重新发起添加账号。', 400)
    try:
        result = await _complete_oauth(state, code)
    except HTTPException as exc:
        return page('授权失败', str(exc.detail), 400)
    name = result.get('name') or result.get('phone') or result.get('uid')
    security.audit({'username': _oauth[state].get('owner') or 'oauth'}, 'account.add', name, 'oauth')
    return page('授权成功', f'账号「{name}」已加入账号池，可以关闭此页面回到管理面板。')


@router.post('/accounts/login/qr/start')
async def qr_start(request: Request, user: dict = Depends(security.require_session_admin)) -> dict:
    """申请微信扫码会话：前端把 `content` 画成二维码，用微信扫码并在手机上确认。"""
    _prune_oauth()
    try:
        session = await xhx.qr_create()
    except xhx.XhxError as exc:
        raise HTTPException(status_code=502, detail=f'创建二维码失败：{exc}') from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f'无法连接小浣熊：{err_text(exc)}') from exc
    _qr[session['code']] = {'created': time.time(), 'owner': user.get('username'),
                            'status': 'pending', 'result': None, 'error': '',
                            'expires_in': session['expires_in']}
    return session


@router.get('/accounts/login/qr/poll')
async def qr_poll(code: str, request: Request,
                  user: dict = Depends(security.require_session_admin)) -> dict:
    """查询扫码进度；扫码确认后在这里完成入库（只处理本服务签发过的会话）。"""
    entry = _qr.get(code)
    if not entry:
        return {'status': 'unknown'}
    if entry['status'] in ('done', 'error', 'canceled', 'expired'):
        return {'status': entry['status'], 'error': entry.get('error') or '', 'account': entry.get('result')}
    if time.time() - entry['created'] > entry.get('expires_in', QR_TTL):
        entry['status'] = 'expired'
        return {'status': 'expired'}
    try:
        r = await xhx.qr_poll(code)
    except Exception as exc:  # noqa: BLE001 —— 网络抖动：当作还在等，下一轮再问
        return {'status': 'pending', 'error': err_text(exc)}
    status = r['status']
    if status == 'success' and r['access_token']:
        try:
            result = await _finish_login(r['access_token'], 'qr')
        except HTTPException as exc:
            entry.update(status='error', error=str(exc.detail))
            return {'status': 'error', 'error': str(exc.detail)}
        entry.update(status='done', result=result)
        security.audit(user, 'account.add', result.get('name') or result.get('uid'), 'qr',
                       client_ip(request))
        return {'status': 'done', 'account': result}
    if status in ('canceled', 'expired'):
        entry['status'] = status
    return {'status': status}


def _desktop_auth_candidates() -> list[Path]:
    """小浣熊桌面端写凭据的位置（可用 XHX_DESKTOP_AUTH 指定，多个用系统路径分隔符隔开）。"""
    env = os.environ.get('XHX_DESKTOP_AUTH', '').strip()
    if env:
        return [Path(p) for p in env.split(os.pathsep) if p.strip()]
    home = Path.home()
    out = [home / '.box-agent' / 'config' / 'auth.json']
    for base in (os.environ.get('APPDATA'), os.environ.get('LOCALAPPDATA')):
        if base:
            out.append(Path(base) / 'box-agent' / 'config' / 'auth.json')
    out.append(home / 'Library' / 'Application Support' / 'box-agent' / 'config' / 'auth.json')
    return out


def _collect_jwts(node: object, out: list[str]) -> list[str]:
    if isinstance(node, dict):
        for v in node.values():
            _collect_jwts(v, out)
    elif isinstance(node, list):
        for v in node:
            _collect_jwts(v, out)
    elif isinstance(node, str) and node.count('.') == 2 and len(node) > 80 and node not in out:
        out.append(node)
    return out


@router.post('/accounts/login/desktop')
async def login_desktop(request: Request,
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """读取**本机**小浣熊桌面端的凭据文件（~/.box-agent/config/auth.json）并导入。

    只在面板与桌面端装在同一台机器上时有意义；文件里所有 JWT 形态的字段逐个校验，
    能通过 user_info 的才入库。
    """
    files = [p for p in _desktop_auth_candidates() if p.is_file()]
    if not files:
        raise HTTPException(status_code=404, detail='本机没有找到小浣熊桌面端的凭据文件'
                            '（~/.box-agent/config/auth.json）；请先在桌面端登录一次')
    tokens: list[str] = []
    for f in files:
        try:
            _collect_jwts(json.loads(f.read_text(encoding='utf-8')), tokens)
        except (OSError, ValueError):
            continue
    if not tokens:
        raise HTTPException(status_code=400, detail='凭据文件里没有可识别的令牌（可能已加密或格式变了）')
    results = []
    for tok in tokens[:20]:
        try:
            acct = await _finish_login(tok, 'desktop')
            results.append({'ok': True, 'name': acct.get('name') or acct.get('uid')})
        except HTTPException as exc:
            results.append({'ok': False, 'message': str(exc.detail)})
    ok = sum(1 for r in results if r['ok'])
    security.audit(user, 'account.import', f'desktop {ok}/{len(results)}', '', client_ip(request))
    return {'ok': ok, 'failed': len(results) - ok, 'results': results}


class SmsBody(BaseModel):
    phone: str = Field(min_length=4, max_length=32)
    code: str = Field(min_length=4, max_length=12)
    nation: str = Field(default='86', max_length=6)


@router.post('/accounts/login/sms')
async def login_sms(body: SmsBody, request: Request,
                    user: dict = Depends(security.require_session_admin)) -> dict:
    try:
        access = await xhx.sms_login(body.phone.strip(), body.code.strip(), body.nation.strip())
    except xhx.XhxError as exc:
        raise HTTPException(status_code=400, detail=f'验证码登录失败：{exc}') from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f'无法连接小浣熊：{err_text(exc)}') from exc
    result = await _finish_login(access, 'sms')
    security.audit(user, 'account.add', result.get('name') or result.get('uid'), 'sms',
                   client_ip(request))
    return result


class TokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=8000)
    name: str = Field(default='', max_length=64)


@router.post('/accounts/login/token')
async def login_token(body: TokenBody, request: Request,
                      user: dict = Depends(security.require_session_admin)) -> dict:
    result = await _finish_login(body.token, 'token', body.name.strip())
    security.audit(user, 'account.add', result.get('name') or result.get('uid'), 'token',
                   client_ip(request))
    return result


class ImportBody(BaseModel):
    content: str = Field(min_length=2, max_length=2_000_000)


@router.post('/accounts/import')
async def import_tokens(body: ImportBody, request: Request,
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """导入「小浣熊反代」的 data/tokens.json（数组 / {accounts:[...]} / 单个对象 / 每行一个令牌）。"""
    text = body.content.strip()
    entries: list[dict] = []
    try:
        raw = json.loads(text)
        if isinstance(raw, dict):
            raw = raw.get('accounts') if isinstance(raw.get('accounts'), list) else [raw]
        for it in raw if isinstance(raw, list) else []:
            if isinstance(it, str):
                entries.append({'token': it})
            elif isinstance(it, dict):
                tok = it.get('access_token') or it.get('token')
                if tok:
                    entries.append({'token': tok, 'name': str(it.get('name') or '')})
    except ValueError:
        entries = [{'token': line.strip()} for line in text.splitlines() if line.strip()]
    if not entries:
        raise HTTPException(status_code=400, detail='没有识别到令牌')
    results = []
    for e in entries[:200]:
        try:
            acct = await _finish_login(e['token'], 'import', e.get('name') or '')
            results.append({'ok': True, 'name': acct.get('name') or acct.get('uid')})
        except HTTPException as exc:
            results.append({'ok': False, 'message': str(exc.detail)})
    ok = sum(1 for r in results if r['ok'])
    security.audit(user, 'account.import', f'{ok}/{len(results)}', '', client_ip(request))
    return {'ok': ok, 'failed': len(results) - ok, 'results': results}


# ── 单账号动作 ───────────────────────────────────────────────────────

class PatchBody(BaseModel):
    enabled: bool | None = None
    note: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=64)


@router.patch('/accounts/{account_id}')
def patch_account(account_id: int, body: PatchBody, request: Request,
                  user: dict = Depends(security.require_admin)) -> dict:
    acct = _acct_or_404(account_id)
    fields = {}
    if body.enabled is not None:
        fields['enabled'] = 1 if body.enabled else 0
    if body.note is not None:
        fields['note'] = body.note.strip()
    if body.name is not None:
        fields['name'] = body.name.strip()
    xhxaccounts.update_fields(account_id, **fields)
    security.audit(user, 'account.update', xhxaccounts.label(acct),
                   json.dumps(body.model_dump(exclude_none=True), ensure_ascii=False),
                   client_ip(request))
    return xhxaccounts.public(_acct_or_404(account_id))


@router.delete('/accounts/{account_id}')
def delete_account(account_id: int, request: Request,
                   user: dict = Depends(security.require_session_admin)) -> dict:
    acct = _acct_or_404(account_id)
    xhxaccounts.delete(account_id)
    modelcatalog.invalidate()
    security.audit(user, 'account.delete', xhxaccounts.label(acct), '', client_ip(request))
    return {'ok': True}


@router.post('/accounts/{account_id}/reset')
def reset_account(account_id: int, request: Request,
                  user: dict = Depends(security.require_admin)) -> dict:
    acct = _acct_or_404(account_id)
    xhxaccounts.reset_state(account_id)
    security.audit(user, 'account.reset', xhxaccounts.label(acct), '', client_ip(request))
    return xhxaccounts.public(_acct_or_404(account_id))


@router.post('/accounts/{account_id}/refresh')
async def refresh_account(account_id: int, user: dict = Depends(security.require_admin)) -> dict:
    res = await xhxtasks.refresh_account(_acct_or_404(account_id))
    return {**res, 'account': xhxaccounts.public(_acct_or_404(account_id))}


@router.post('/accounts/{account_id}/checkin')
async def checkin_account(account_id: int, user: dict = Depends(security.require_admin)) -> dict:
    res = await xhxtasks.checkin_account(_acct_or_404(account_id), source='manual')
    return {**res, 'account': xhxaccounts.public(_acct_or_404(account_id))}


@router.post('/accounts/{account_id}/claim-first-login')
async def claim_first_login(account_id: int, request: Request,
                            user: dict = Depends(security.require_admin)) -> dict:
    acct = _acct_or_404(account_id)
    res = await xhxtasks.claim_first_login(acct)
    security.audit(user, 'account.claim', xhxaccounts.label(acct),
                   f'granted={res.get("granted_points")}', client_ip(request))
    return {**res, 'account': xhxaccounts.public(_acct_or_404(account_id))}


@router.post('/accounts/{account_id}/renew')
async def renew_account(account_id: int, request: Request,
                        user: dict = Depends(security.require_session_admin)) -> dict:
    acct = _acct_or_404(account_id)
    res = await xhxtasks.renew_account(acct)
    security.audit(user, 'account.renew', xhxaccounts.label(acct),
                   'ok' if res.get('ok') else str(res.get('message') or ''), client_ip(request))
    return {**res, 'account': xhxaccounts.public(_acct_or_404(account_id))}


@router.post('/accounts/{account_id}/test')
async def test_account(account_id: int, user: dict = Depends(security.require_admin)) -> dict:
    """测活：查一次用户信息（不消耗积分）。凭证失效会顺带把账号标成失效。"""
    acct = _acct_or_404(account_id)
    started = time.time()
    try:
        await xhx.user_info(acct['token'])
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, xhx.XhxError) and xhx.classify_failure(exc.status, exc.payload) == 'auth':
            xhxaccounts.mark_failure(account_id, 'auth', str(exc))
        return {'ok': False, 'message': err_text(exc),
                'account': xhxaccounts.public(_acct_or_404(account_id))}
    if acct.get('status') == 'invalid':
        xhxaccounts.reset_state(account_id)
    return {'ok': True, 'latency_ms': int((time.time() - started) * 1000),
            'account': xhxaccounts.public(_acct_or_404(account_id))}


# ── 批量 ─────────────────────────────────────────────────────────────

def _usable() -> list[dict]:
    now = int(time.time())
    return [a for a in xhxaccounts.all_raw() if xhxaccounts.health(a, now) in ('ok', 'cooling')]


@router.post('/accounts/checkin-all')
async def checkin_all(user: dict = Depends(security.require_admin)) -> dict:
    results = await xhxtasks.run_batch(xhxtasks.checkin_account, _usable(), source='manual')
    return {'ok': sum(1 for r in results if r.get('ok')), 'total': len(results),
            'results': results}


@router.post('/accounts/refresh-all')
async def refresh_all(user: dict = Depends(security.require_admin)) -> dict:
    results = await xhxtasks.run_batch(xhxtasks.refresh_account, _usable())
    return {'ok': sum(1 for r in results if r.get('ok')), 'total': len(results),
            'results': [{k: v for k, v in r.items() if k != 'balance'} for r in results]}


# ── 模型 / 状态（供密钥页、仪表盘）──────────────────────────────────────

@router.get('/models')
async def models(realm: str | None = None, user: dict = Depends(security.current_user)) -> dict:
    cat = await modelcatalog.catalog()
    items = [{'id': m['id'], 'object': 'model', 'owned_by': 'xiaohuanxiong',
              'name': m.get('name') or m['id'], 'context_length': m.get('context_length'),
              'max_output_tokens': m.get('max_output_tokens')}
             for m in cat.get('models') or []]
    return {'models': items, 'source': 'dynamic' if cat.get('source') == modelcatalog.SOURCE else 'none',
            'count': len(items)}


@router.get('/upstream/status')
def upstream_status(upstream_id: int | None = None,
                    user: dict = Depends(security.current_user)) -> dict:
    return xhxaccounts.pool_status()


# ── 签到记录 ─────────────────────────────────────────────────────────

@router.get('/checkin-logs')
def checkin_logs(limit: int = 200, uid: str | None = None, offset: int = 0,
                 days: int | None = None, realm: str | None = None,
                 user: dict = Depends(security.current_user)) -> dict:
    size = min(500, max(1, int(limit)))
    items = db.list_checkin_logs(limit=size, uid=uid, offset=max(0, int(offset)), days=days)
    total = db.count_checkin_logs(uid=uid, days=days)
    return {'items': [{**r, 'auto': r.get('source') == 'auto'} for r in items],
            'total': total, 'local_total': total, 'auto_total': 0, 'unfiltered_total': total}


@router.post('/checkin-logs/clear')
def clear_checkin_logs(user: dict = Depends(security.require_session_admin)) -> dict:
    db.clear_checkin_logs()
    return {'ok': True}
