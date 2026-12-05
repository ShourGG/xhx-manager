"""小浣熊账号的周期任务：每日签到、积分 / 任务刷新、账单同步、令牌续期。

调度器每 30 分钟巡检一次（启动 1 分钟后先跑一轮）：
  · 当天还没签到成功的账号 → 访问 setting_info 触发每日发放（按天幂等，多打无害）；
  · 积分超过 1 小时没刷新的账号 → 刷新余额与新手任务状态；
  · 同步积分账单（统计页的「积分收支」来自这里）。

开关（面板设置 `xhx_tasks`）：auto_checkin / auto_refresh 默认开启，auto_renew 默认关闭
（同一账号在别处也续期时会互相顶掉）。`checkin_time`（HH:MM，默认 00:05）是每天
允许开始自动签到的时刻：调度器会在这个时刻准点醒来，之后每 30 分钟补一次没成功的号。

首登奖励（桌面端 / 移动端各一次）**不在**定时任务里，只能在账号页手动领取。
同一账号的续期有锁：手动续期与定时续期不会同时打到上游（同时续期会互相顶掉）。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from .. import config, db
from .errtext import err_text
from . import xhx, xhxaccounts, xhxbilling

logger = logging.getLogger(__name__)

INTERVAL = 30 * 60
FIRST_DELAY = 60
BALANCE_STALE = 3600
RENEW_BEFORE = 5 * 86400

DEFAULTS = {'auto_checkin': True, 'auto_refresh': True, 'auto_renew': False}
DEFAULT_CHECKIN_TIME = '00:05'
_TIME_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
_renew_locks: dict[int, asyncio.Lock] = {}

_task: asyncio.Task | None = None
_last_run: dict[str, Any] = {'at': None, 'result': None}


def settings() -> dict:
    stored = db.get_setting('xhx_tasks', {}) or {}
    if not isinstance(stored, dict):
        stored = {}
    out: dict[str, Any] = {k: bool(stored.get(k, v)) for k, v in DEFAULTS.items()}
    t = str(stored.get('checkin_time') or '')
    out['checkin_time'] = t if _TIME_RE.match(t) else DEFAULT_CHECKIN_TIME
    return out


def save_settings(patch: dict) -> dict:
    cur = settings()
    for k in DEFAULTS:
        if k in patch:
            cur[k] = bool(patch[k])
    if 'checkin_time' in patch:
        t = str(patch['checkin_time'] or '').strip()
        if not _TIME_RE.match(t):
            raise ValueError('签到时刻要写成 HH:MM（00:00 – 23:59）')
        cur['checkin_time'] = t
    db.set_setting('xhx_tasks', cur)
    return cur


def checkin_start_ts(day: str | None = None) -> int:
    """某天（本地时区）允许开始自动签到的时刻。"""
    hh, mm = settings()['checkin_time'].split(':')
    return db.day_start_ts(day) + int(hh) * 3600 + int(mm) * 60


def seconds_until_next_checkin(now: float | None = None) -> float:
    now = time.time() if now is None else now
    today = checkin_start_ts()
    target = today if now < today else checkin_start_ts(db.day_of(now + 86400))
    return max(0.0, target - now)


def _handle_error(acct: dict, exc: Exception) -> str:
    msg = err_text(exc)
    if isinstance(exc, xhx.XhxError):
        kind = xhx.classify_failure(exc.status, exc.payload)
        if kind == 'auth':
            xhxaccounts.mark_failure(acct['id'], 'auth', msg)
    return msg


# ── 单账号动作 ───────────────────────────────────────────────────────

async def refresh_account(acct: dict) -> dict:
    """刷新余额 + 新手任务 + 邀请信息，并同步账单。"""
    token = acct['token']
    # tasks 是账号可用性的主要判据（实测 403 只出现在 balance 上）
    try:
        tasks_data = await xhx.tasks(token)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'message': _handle_error(acct, exc)}
    # balance 单独容错：被边缘层拦截时保留上次余额，不牵连账号状态
    try:
        bal = await xhx.balance(token)
    except Exception as exc:  # noqa: BLE001
        logger.info('刷新余额失败 %s：%s（保留上次余额）',
                    xhxaccounts.label(acct), err_text(exc))
        bal = acct.get('balance') or {}
    xhxaccounts.update_fields(
        acct['id'], balance=bal, balance_at=int(time.time()),
        tasks=tasks_data.get('new_user_task_states') or [],
        invite=tasks_data.get('invite') or None)
    try:
        added = await sync_bills(acct)
        await asyncio.to_thread(xhxbilling.settle)
    except Exception as exc:  # noqa: BLE001
        added = 0
        logger.info('同步账单失败 %s：%s', xhxaccounts.label(acct), err_text(exc))
    return {'ok': True, 'balance': bal, 'bills_added': added}


async def checkin_account(acct: dict, source: str = 'manual') -> dict:
    """每日发放（签到）。成功后顺带刷新余额。"""
    label = xhxaccounts.label(acct)
    try:
        await xhx.daily_grant(acct['token'])
    except Exception as exc:  # noqa: BLE001
        msg = _handle_error(acct, exc)
        db.add_checkin_log(acct['uid'], label, source, False, None, msg[:300])
        return {'ok': False, 'message': msg}
    xhxaccounts.update_fields(acct['id'], checkin_day=xhxaccounts.today(),
                              checkin_at=int(time.time()))
    db.add_checkin_log(acct['uid'], label, source, True, 0, '每日发放已触发')
    refreshed = await refresh_account(acct)
    return {'ok': True, 'message': '每日发放已触发', 'balance': refreshed.get('balance')}


async def claim_first_login(acct: dict) -> dict:
    """一键领取：每日发放 + 桌面端 / 移动端首登奖励（各一次；已领过返回 granted=false），
    最后刷新余额并给出汇总（可用 / 奖励 / 每日积分、新手任务状态、邀请码）。"""
    daily = await checkin_account(acct, source='manual')
    out: dict[str, Any] = {'daily': {'ok': bool(daily.get('ok')), 'message': daily.get('message')}}
    for kind, fn in (('desktop', xhx.desktop_grant), ('mobile', xhx.mobile_grant)):
        try:
            out[kind] = await fn(acct['token'])
        except Exception as exc:  # noqa: BLE001
            out[kind] = {'granted': False, 'error': _handle_error(acct, exc)}
    granted = sum(int(v.get('points') or 0) for k, v in out.items() if k != 'daily' and v.get('granted'))
    db.add_checkin_log(acct['uid'], xhxaccounts.label(acct), 'manual', True, 0,
                       f'首登奖励：新增 {granted} 积分', kind='grant')
    await refresh_account(acct)
    fresh = xhxaccounts.get(acct['id']) or acct
    bal = fresh.get('balance') or {}
    tasks_state = [t for t in (fresh.get('tasks') or []) if isinstance(t, dict)]
    summary = {
        'available': bal.get('available_points'),
        'reward': bal.get('reward_points'),
        'daily': bal.get('daily_points'),
        'tasks': {t.get('key'): t.get('status') for t in tasks_state},
        'full_house': sum(1 for t in tasks_state if t.get('status') == 'completed') >= 3,
        'invite_code': (fresh.get('invite') or {}).get('invite_code') if isinstance(fresh.get('invite'), dict) else None,
    }
    ok = bool(daily.get('ok')) or any(not out[k].get('error') for k in ('desktop', 'mobile'))
    res = {'ok': ok, 'granted_points': granted, 'detail': out, 'summary': summary}
    if not ok:
        res['message'] = str(daily.get('message') or out['desktop'].get('error') or '领取失败')
    return res


async def renew_account(acct: dict) -> dict:
    """续期令牌。同一账号同时只允许一个续期在进行（两处同时续期会互相顶掉）。"""
    lock = _renew_locks.setdefault(int(acct['id']), asyncio.Lock())
    if lock.locked():
        return {'ok': False, 'message': '该账号正在续期，请稍后再试'}
    async with lock:
        current = xhxaccounts.get(acct['id']) or acct
        try:
            new, _rotated = await xhx.refresh_token(current.get('access_token') or current['token'])
            business = await xhx.confirm_session(new)
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'message': err_text(exc)}
        claims = xhx.jwt_claims(new)
        xhxaccounts.update_fields(acct['id'], token=business, access_token=new,
                                  exp=claims.get('exp'), status='ok', last_error='')
        return {'ok': True, 'exp': claims.get('exp')}


async def sync_bills(acct: dict, max_pages: int = 4) -> int:
    """把账单增量同步到 xhx_bills；遇到已存在的账单就停（接口按时间倒序）。"""
    started = int(time.time())
    added = 0
    for page in range(max_pages):
        items = await xhx.bills(acct['token'], offset=page * 50, limit=50)
        if not items:
            break
        rows = []
        for it in items:
            bid = str(it.get('bill_id') or it.get('biz_id') or '')
            if not bid:
                continue
            rows.append((acct['uid'], bid, _parse_ts(it.get('created_at')),
                         float(it.get('points') or 0), str(it.get('event_name') or ''),
                         str(it.get('biz_type') or ''), str(it.get('client_type') or '')))
        if not rows:
            break
        known = {r['bill_id'] for r in db.query(
            f'SELECT bill_id FROM xhx_bills WHERE uid = ? AND bill_id IN ({",".join("?" * len(rows))})',
            (acct['uid'], *[r[1] for r in rows]))}
        fresh = [r for r in rows if r[1] not in known]
        if fresh:
            db.executemany(
                'INSERT OR IGNORE INTO xhx_bills(uid, bill_id, ts, points, event, biz_type, '
                'client_type) VALUES(?, ?, ?, ?, ?, ?, ?)', fresh)
            added += len(fresh)
        if len(fresh) < len(rows) or len(items) < 50:
            break
    xhxbilling.note_synced(acct['uid'], started)
    return added


def _parse_ts(value: object) -> int:
    from datetime import datetime

    s = str(value or '').strip()
    if not s:
        return int(time.time())
    try:
        return int(datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp())
    except ValueError:
        return int(time.time())


# ── 批量与调度 ───────────────────────────────────────────────────────

async def run_batch(fn, accounts: list[dict], **kw) -> list[dict]:
    sem = asyncio.Semaphore(config.XHX_BATCH_CONCURRENCY)

    async def one(acct: dict) -> dict:
        async with sem:
            try:
                res = await fn(acct, **kw)
            except Exception as exc:  # noqa: BLE001
                res = {'ok': False, 'message': err_text(exc)}
            return {'id': acct['id'], 'name': xhxaccounts.label(acct), **res}

    return list(await asyncio.gather(*(one(a) for a in accounts)))


async def run_once() -> dict:
    cfg = settings()
    now = int(time.time())
    accts = [a for a in xhxaccounts.all_raw()
             if xhxaccounts.health(a, now) in ('ok', 'cooling')]
    result: dict[str, Any] = {'accounts': len(accts), 'checkin': 0, 'refreshed': 0, 'renewed': 0}
    if cfg['auto_checkin'] and now >= checkin_start_ts():
        todo = [a for a in accts if (a.get('checkin_day') or '') != xhxaccounts.today()]
        res = await run_batch(checkin_account, todo, source='auto')
        result['checkin'] = sum(1 for r in res if r.get('ok'))
    if cfg['auto_refresh']:
        fresh = {a['id']: a for a in xhxaccounts.all_raw()}
        todo = [fresh[a['id']] for a in accts if a['id'] in fresh
                and now - int(fresh[a['id']].get('balance_at') or 0) > BALANCE_STALE]
        res = await run_batch(refresh_account, todo)
        result['refreshed'] = sum(1 for r in res if r.get('ok'))
    if cfg['auto_renew']:
        todo = [a for a in accts
                if (xhxaccounts.remain_seconds(a, now) or 10 ** 9) < RENEW_BEFORE]
        res = await run_batch(renew_account, todo)
        result['renewed'] = sum(1 for r in res if r.get('ok'))
    try:
        await asyncio.to_thread(xhxbilling.settle)
    except Exception:  # noqa: BLE001
        logger.exception('回填请求积分失败')
    _last_run.update({'at': int(time.time()), 'result': result})
    return result


def last_run() -> dict:
    return dict(_last_run)


async def _loop() -> None:
    await asyncio.sleep(FIRST_DELAY)
    while True:
        try:
            res = await run_once()
            logger.info('小浣熊定时任务：%s', res)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception('小浣熊定时任务异常')
        # 平时每 30 分钟一轮；离签到时刻更近时准点醒来（+5 秒避开边界）
        try:
            wait = min(INTERVAL, seconds_until_next_checkin() + 5)
        except Exception:  # noqa: BLE001
            wait = INTERVAL
        await asyncio.sleep(max(30, wait))


def start_scheduler() -> bool:
    """启动周期任务（幂等）。无事件循环时返回 False（CLI / 测试场景）。"""
    global _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _task is None or _task.done():
        _task = loop.create_task(_loop())
    xhxaccounts.on_release = xhxbilling.schedule
    return True


def stop_scheduler() -> None:
    global _task
    xhxaccounts.on_release = None
    xhxbilling.stop()
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
