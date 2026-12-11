"""小浣熊账号池：存储（SQLite `xhx_accounts`）、选号、失败处置、状态快照。

选号规则（简单、可解释）：
  1. 只在「启用 + 状态正常 + 不在冷却 + 令牌未过期」的账号里挑；
  2. 在途请求少的优先（`XHX_MAX_IN_FLIGHT` > 0 时，满载的号直接跳过）；
  3. 同样空闲时，最久没用过的优先（LRU）——让流量自然摊到每个号上。

失败处置（由 xhx.classify_failure 归类）：
  auth  → 标记 invalid，不再参与选号，直到重新登录 / 手动恢复；
  rate  → 冷却 RATE_COOLDOWN 秒；
  quota → 冷却到本地次日 0 点；
  其它  → 只记错误，不影响选号。

令牌永远不出这个模块的「公开视图」：`public()` 返回的字典里没有 token。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

from .. import config, db
from . import xhx

logger = logging.getLogger(__name__)

RATE_COOLDOWN = 10 * 60
# 某账号对某模型回了「模型不存在」：这段时间内该模型不再派给它（其它模型照常）
MODEL_BLOCK_TTL = 60 * 60
# 某账号在 llm/v2 通道触发 200108/200109：这段时间内 v2 选号自动绕开它，不污染账号全局健康态
V2_BLOCK_TTL = 2 * 3600
# 多轮长会话粘性 TTL（秒）：同一会话续轮优先复用首轮成功的健康账号，提升上游 KV 缓存命中率
STICKY_TTL = 30 * 60
STICKY_MAX = 4096

_lock = threading.RLock()
_in_flight: dict[int, int] = {}
_model_block: dict[tuple[int, str], float] = {}
_v2_block: dict[str, float] = {}
_sticky_conv: dict[str, tuple[str, float]] = {}
_cache_db_path: str = ''
_cand_cache: list[dict] = []
_cand_cache_key: tuple[str, int, int] = ('', 0, -1)
_pending_usage: dict[int, tuple[int, int]] = {}
_flush_scheduled: bool = False
_flush_gen: int = 0


def _sync_cache_scope() -> None:
    global _cache_db_path, _cand_cache_key, _flush_scheduled, _flush_gen
    cur = str(config.DB_PATH)
    if cur != _cache_db_path:
        _cache_db_path = cur
        _model_block.clear()
        _v2_block.clear()
        _sticky_conv.clear()
        _cand_cache.clear()
        _cand_cache_key = ('', 0, -1)
        _pending_usage.clear()
        _flush_scheduled = False
        _flush_gen += 1


# ── 读写 ─────────────────────────────────────────────────────────────

def _loads(raw: Any) -> Any:
    if raw in (None, ''):
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def _row(row) -> dict:
    d = dict(row)
    for k in ('balance', 'tasks', 'invite'):
        d[k] = _loads(d.get(k))
    d['enabled'] = bool(d.get('enabled'))
    return d


def all_raw() -> list[dict]:
    if _pending_usage:
        flush_pending_usage()
    return [_row(r) for r in db.query('SELECT * FROM xhx_accounts ORDER BY id ASC')]


def get(account_id: int) -> dict | None:
    if _pending_usage:
        flush_pending_usage()
    row = db.query_one('SELECT * FROM xhx_accounts WHERE id = ?', (int(account_id),))
    return _row(row) if row else None


def get_by_uid(uid: str) -> dict | None:
    if _pending_usage:
        flush_pending_usage()
    row = db.query_one('SELECT * FROM xhx_accounts WHERE uid = ?', (str(uid),))
    return _row(row) if row else None


def today() -> str:
    return db.day_of()


def remain_seconds(acct: dict, now: int | None = None) -> int | None:
    exp = acct.get('exp')
    if not exp:
        return None
    return int(exp) - int(now or time.time())


def health(acct: dict, now: int | None = None) -> str:
    """账号此刻的状态：disabled / invalid / expired / cooling / ok。"""
    now = int(now or time.time())
    if not acct.get('enabled'):
        return 'disabled'
    if acct.get('status') == 'invalid':
        return 'invalid'
    remain = remain_seconds(acct, now)
    if remain is not None and remain <= 0:
        return 'expired'
    if int(acct.get('cooldown_until') or 0) > now:
        return 'cooling'
    return 'ok'


def invite_view(raw: object) -> dict | None:
    """积分任务接口里的 invite 段 → 面板用的邀请信息（含官方分享链接）。"""
    if not isinstance(raw, dict) or not raw.get('invite_code'):
        return None

    def num(key: str) -> int:
        try:
            return int(raw.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    code = str(raw['invite_code'])
    return {
        'code': code,
        'link': xhx.invite_link(code),
        'invited': num('registered_invitee_count'),        # 已注册的被邀请人
        'remaining': num('remaining_reward_invitees'),     # 还能拿奖励的名额
        'reward': num('register_reward_points'),           # 每邀请一人注册得多少积分
        'granted': num('granted_points'),                  # 邀请累计已到账积分
    }


def public(acct: dict, now: int | None = None) -> dict:
    """给前端的视图：不含任何令牌。"""
    now = int(now or time.time())
    bal = acct.get('balance') or {}
    tasks = acct.get('tasks') or []
    return {
        'id': acct['id'],
        'uid': acct['uid'],
        'name': acct.get('name') or '',
        'phone': acct.get('phone') or '',
        'note': acct.get('note') or '',
        'source': acct.get('source') or '',
        'enabled': bool(acct.get('enabled')),
        'state': health(acct, now),
        'status': acct.get('status') or 'ok',
        'exp': acct.get('exp'),
        'remain_seconds': remain_seconds(acct, now),
        'cooldown_until': int(acct.get('cooldown_until') or 0),
        'last_error': acct.get('last_error') or '',
        'last_error_at': acct.get('last_error_at'),
        'last_used_at': acct.get('last_used_at'),
        'requests': int(acct.get('requests') or 0),
        'failures': int(acct.get('failures') or 0),
        'in_flight': _in_flight.get(int(acct['id']), 0),
        'balance': {
            'available': bal.get('available_points'),
            'daily': bal.get('daily_points'),
            'reward': bal.get('reward_points'),
            'monthly': bal.get('monthly_points'),
            'topup': bal.get('topup_points'),
        } if bal else None,
        'balance_at': acct.get('balance_at'),
        'tasks': [{'key': t.get('key'), 'status': t.get('status')}
                  for t in tasks if isinstance(t, dict)],
        'invite': invite_view(acct.get('invite')),
        'checkin_day': acct.get('checkin_day') or '',
        'checked_in_today': (acct.get('checkin_day') or '') == today(),
        'checkin_at': acct.get('checkin_at'),
        'created_at': acct.get('created_at'),
    }


def list_public() -> list[dict]:
    now = int(time.time())
    return [public(a, now) for a in all_raw()]


def upsert_login(*, token: str, access_token: str, source: str,
                 name: str = '', phone: str = '', uid: str = '') -> dict:
    """登录成功后落库：同一 uid 只更新令牌与资料，并把失效状态复位。"""
    claims = xhx.jwt_claims(access_token or token)
    uid = str(uid or claims.get('sub') or '').strip()
    if not uid:
        raise ValueError('令牌里没有 sub（用户 ID），无法识别账号')
    exp = claims.get('exp')
    exp = int(exp) if isinstance(exp, (int, float)) else None
    now = int(time.time())
    existing = get_by_uid(uid)
    with _lock:
        _sync_cache_scope()
        _v2_block.pop(uid, None)
    if existing:
        db.execute(
            'UPDATE xhx_accounts SET token = ?, access_token = ?, exp = ?, source = ?, '
            "name = CASE WHEN ? != '' THEN ? ELSE name END, "
            "phone = CASE WHEN ? != '' THEN ? ELSE phone END, "
            "status = 'ok', cooldown_until = 0, last_error = '', updated_at = ? WHERE id = ?",
            (token, access_token or token, exp, source, name, name, phone, phone, now,
             existing['id']))
        return get(existing['id']) or existing
    new_id = db.execute(
        'INSERT INTO xhx_accounts(uid, name, phone, token, access_token, exp, source, '
        'created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (uid, name, phone, token, access_token or token, exp, source, now, now))
    return get(new_id) or {}


def update_fields(account_id: int, **fields: Any) -> None:
    if not fields:
        return
    for k in ('balance', 'tasks', 'invite'):
        if k in fields and not isinstance(fields[k], (str, type(None))):
            fields[k] = json.dumps(fields[k], ensure_ascii=False)
    fields['updated_at'] = int(time.time())
    cols = ', '.join(f'{k} = ?' for k in fields)
    db.execute(f'UPDATE xhx_accounts SET {cols} WHERE id = ?',
               (*fields.values(), int(account_id)))


def set_enabled(account_id: int, enabled: bool) -> None:
    update_fields(account_id, enabled=1 if enabled else 0)


def set_note(account_id: int, note: str) -> None:
    update_fields(account_id, note=str(note or '')[:200])


def reset_state(account_id: int) -> None:
    """手动恢复：清掉失效标记与冷却（例如误判、或在别处恢复了账号）。"""
    acct = get(account_id)
    update_fields(account_id, status='ok', cooldown_until=0, last_error='')
    if acct and acct.get('uid'):
        with _lock:
            _sync_cache_scope()
            _v2_block.pop(str(acct['uid']), None)


def delete(account_id: int) -> bool:
    if _pending_usage:
        flush_pending_usage()
    acct = get(account_id)
    if not acct:
        return False
    db.execute('DELETE FROM xhx_accounts WHERE id = ?', (int(account_id),))
    db.execute('DELETE FROM xhx_bills WHERE uid = ?', (acct['uid'],))
    with _lock:
        _sync_cache_scope()
        _in_flight.pop(int(account_id), None)
        _pending_usage.pop(int(account_id), None)
        _v2_block.pop(str(acct.get('uid') or ''), None)
    return True


# ── 选号与处置 ───────────────────────────────────────────────────────

_CANDIDATE_SQL = (
    'SELECT id, uid, name, phone, token, access_token, exp, source, '
    'enabled, status, cooldown_until, last_used_at '
    'FROM xhx_accounts ORDER BY id ASC'
)


def _candidate_row(row) -> dict:
    d = dict(row)
    d['enabled'] = bool(d.get('enabled'))
    return d


def _load_candidates_locked() -> list[dict]:
    global _cand_cache, _cand_cache_key
    key = (str(config.DB_PATH), id(db.connect()), db._accounts_write_seq)
    if key != _cand_cache_key:
        rows = [_candidate_row(r) for r in db.query(_CANDIDATE_SQL)]
        if _pending_usage:
            for a in rows:
                pend = _pending_usage.get(a['id'])
                if pend is not None:
                    a['last_used_at'] = max(int(a.get('last_used_at') or 0), pend[0])
        _cand_cache = rows
        _cand_cache_key = key
    return _cand_cache


def flush_pending_usage() -> int:
    """将内存累积的选号 last_used_at / requests 计数批量合并刷入 SQLite。"""
    global _cand_cache_key
    with _lock:
        _sync_cache_scope()
        if not _pending_usage:
            return 0
        batch = dict(_pending_usage)
        _pending_usage.clear()
        db_path = str(config.DB_PATH)

    seq_before = 0
    seq_after = 0
    try:
        with db.transaction():
            seq_before = db._accounts_write_seq
            for aid, (ts, cnt) in batch.items():
                db.execute(
                    'UPDATE xhx_accounts SET '
                    'last_used_at = MAX(COALESCE(last_used_at, 0), ?), '
                    'requests = requests + ? WHERE id = ?',
                    (ts, cnt, aid),
                )
            seq_after = db._accounts_write_seq
    except Exception:
        with _lock:
            if str(config.DB_PATH) == db_path:
                for aid, (ts, cnt) in batch.items():
                    prev_ts, prev_cnt = _pending_usage.get(aid, (0, 0))
                    _pending_usage[aid] = (max(prev_ts, ts), prev_cnt + cnt)
        logger.warning('刷新账号使用计数失败，已保留待重试批次（%d 个账号）', len(batch), exc_info=True)
        raise

    with _lock:
        if _cand_cache_key[0] == db_path and _cand_cache_key[2] == seq_before:
            _cand_cache_key = (db_path, _cand_cache_key[1], seq_after)
    return len(batch)


async def _deferred_flush(gen: int, target_db: str) -> None:
    global _flush_scheduled, _flush_gen
    cancelled = False
    try:
        await asyncio.sleep(2.0)
        with _lock:
            if _cache_db_path != target_db:
                return
        await asyncio.to_thread(flush_pending_usage)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception:  # noqa: BLE001
        logger.warning('账号使用计数延迟刷盘失败', exc_info=True)
    finally:
        reschedule: tuple[int, str] | None = None
        with _lock:
            if _flush_gen == gen and _cache_db_path == target_db:
                if not cancelled and _pending_usage:
                    _flush_gen += 1
                    reschedule = (_flush_gen, target_db)
                else:
                    _flush_scheduled = False
        if reschedule is not None:
            try:
                asyncio.get_running_loop()
                config.spawn_detached_task(_deferred_flush(*reschedule))
            except Exception:  # noqa: BLE001
                with _lock:
                    if _flush_gen == reschedule[0]:
                        _flush_scheduled = False


def candidates(now: int | None = None) -> list[dict]:
    now = int(now or time.time())
    with _lock:
        _sync_cache_scope()
        rows = _load_candidates_locked()
        return [dict(a) for a in rows if health(a, now) == 'ok']


def _uid_of(uid_or_acct: Any) -> str:
    if isinstance(uid_or_acct, dict):
        return str(uid_or_acct.get('uid') or '').strip()
    return str(uid_or_acct or '').strip()


def _v2_blocked_unlocked(uid_or_acct: Any, now: float) -> bool:
    uid = _uid_of(uid_or_acct)
    if not uid:
        return False
    until = _v2_block.get(uid)
    if until is None:
        return False
    if until <= now:
        _v2_block.pop(uid, None)
        return False
    return True


def block_v2(uid_or_acct: Any, ttl: float = V2_BLOCK_TTL) -> None:
    """记录某账号在 llm/v2 通道触发限制（200108/200109），TTL 内 v2 选号绕开它。"""
    uid = _uid_of(uid_or_acct)
    if not uid:
        return
    now = time.time()
    with _lock:
        _sync_cache_scope()
        _v2_block[uid] = now + max(1.0, float(ttl))
        if len(_v2_block) > 2048:
            for k in [k for k, until in _v2_block.items() if until <= now]:
                _v2_block.pop(k, None)


def v2_blocked(uid_or_acct: Any) -> bool:
    now = time.time()
    with _lock:
        _sync_cache_scope()
        return _v2_blocked_unlocked(uid_or_acct, now)


def sticky_count(now: float | None = None) -> int:
    t = time.time() if now is None else float(now)
    with _lock:
        _sync_cache_scope()
        return sum(1 for _u, until in _sticky_conv.values() if until > t)


def _model_key(model: str | None) -> str:
    return str(model or '').strip().lower()


def block_model(account_id: int, model: str | None) -> None:
    """记下「这个号用不了这个模型」（例如付费档才有的模型），一小时内选号时绕开它。"""
    key = _model_key(model)
    if key:
        with _lock:
            _sync_cache_scope()
            _model_block[(int(account_id), key)] = time.time() + MODEL_BLOCK_TTL
            if len(_model_block) > 5000:
                now = time.time()
                for k in [k for k, until in _model_block.items() if until <= now]:
                    _model_block.pop(k, None)


def model_blocked(account_id: int, model: str | None) -> bool:
    key = _model_key(model)
    if not key:
        return False
    with _lock:
        _sync_cache_scope()
        until = _model_block.get((int(account_id), key))
        if until is None:
            return False
        if until <= time.time():
            _model_block.pop((int(account_id), key), None)
            return False
        return True


def model_unavailable_everywhere(model: str | None) -> bool:
    """所有可用账号都对这个模型回过「不存在」——那就是模型本身不存在，不是没号可用。"""
    key = _model_key(model)
    if not key:
        return False
    now = time.time()
    with _lock:
        _sync_cache_scope()
        if not any(m == key and until > now for (_aid, m), until in _model_block.items()):
            return False
    pool = candidates(int(now))
    return bool(pool) and all(model_blocked(a['id'], model) for a in pool)


def pick(exclude: set[int] | None = None, model: str | None = None, *,
         skip_v2_blocked: bool = False, sticky_key: str | None = None,
         prefer_sticky: bool = False, max_in_flight: int | None = None) -> dict | None:
    global _flush_scheduled, _flush_gen
    exclude = exclude or set()
    limit = config.XHX_MAX_IN_FLIGHT
    if max_in_flight is not None and max_in_flight > 0:
        limit = min(limit, max_in_flight) if limit > 0 else max_in_flight
    now_f = time.time()
    now = int(now_f)
    has_loop = False
    try:
        asyncio.get_running_loop()
        has_loop = True
    except RuntimeError:
        has_loop = False

    schedule_info: tuple[int, str] | None = None
    with _lock:
        _sync_cache_scope()
        rows = _load_candidates_locked()
        pool = [a for a in rows
                if health(a, now) == 'ok' and a['id'] not in exclude
                and not model_blocked(a['id'], model)]
        if skip_v2_blocked:
            pool = [a for a in pool if not _v2_blocked_unlocked(a.get('uid'), now_f)]
        if limit > 0:
            pool = [a for a in pool if _in_flight.get(a['id'], 0) < limit]
        if not pool:
            return None
        pool.sort(key=lambda a: (_in_flight.get(a['id'], 0), int(a.get('last_used_at') or 0), a['id']))
        chosen = pool[0]
        if sticky_key and prefer_sticky:
            entry = _sticky_conv.get(sticky_key)
            if entry is not None:
                s_uid, s_until = entry
                if s_until <= now_f:
                    _sticky_conv.pop(sticky_key, None)
                else:
                    min_if = _in_flight.get(chosen['id'], 0)
                    for a in pool:
                        if a.get('uid') == s_uid and _in_flight.get(a['id'], 0) <= min_if + 1:
                            chosen = a
                            break
        if sticky_key:
            _sticky_conv[sticky_key] = (str(chosen.get('uid') or ''), now_f + STICKY_TTL)
            if len(_sticky_conv) > STICKY_MAX:
                for k in [k for k, (_u, until) in _sticky_conv.items() if until <= now_f]:
                    _sticky_conv.pop(k, None)
                while len(_sticky_conv) > STICKY_MAX:
                    _sticky_conv.pop(next(iter(_sticky_conv)), None)
        chosen['last_used_at'] = now
        prev_ts, prev_cnt = _pending_usage.get(chosen['id'], (0, 0))
        _pending_usage[chosen['id']] = (max(prev_ts, now), prev_cnt + 1)
        _in_flight[chosen['id']] = _in_flight.get(chosen['id'], 0) + 1
        result = dict(chosen)
        if has_loop and not _flush_scheduled:
            _flush_scheduled = True
            _flush_gen += 1
            schedule_info = (_flush_gen, _cache_db_path)

    if not has_loop:
        flush_pending_usage()
    elif schedule_info is not None:
        try:
            config.spawn_detached_task(_deferred_flush(*schedule_info))
        except Exception:  # noqa: BLE001
            with _lock:
                if _flush_gen == schedule_info[0]:
                    _flush_scheduled = False
            flush_pending_usage()
    return result


# 一次调用结束（账号归还）时的回调：服务启动后由 xhxtasks 挂上 xhxbilling.schedule，
# 用来稍后拉积分账单、把这次实际扣的积分回填进请求日志。测试 / CLI 场景为 None。
on_release = None


def release(account_id: int) -> None:
    with _lock:
        n = _in_flight.get(account_id, 0) - 1
        if n > 0:
            _in_flight[account_id] = n
        else:
            _in_flight.pop(account_id, None)
    hook = on_release
    if hook is not None:
        try:
            hook(account_id)
        except Exception:  # noqa: BLE001 —— 旁路统计不能影响请求
            pass


def _next_midnight() -> int:
    return db.day_start_ts() + 86400


def mark_failure(account_id: int, kind: str, message: str) -> None:
    now = int(time.time())
    fields: dict[str, Any] = {'last_error': str(message or '')[:300], 'last_error_at': now}
    if kind == 'auth':
        fields['status'] = 'invalid'
    elif kind == 'rate':
        fields['cooldown_until'] = now + RATE_COOLDOWN
    elif kind == 'quota':
        fields['cooldown_until'] = _next_midnight()
    update_fields(account_id, **fields)
    db.execute('UPDATE xhx_accounts SET failures = failures + 1 WHERE id = ?', (int(account_id),))


def label(acct: dict | None) -> str:
    """请求日志里的账号标识：`名称(uid前8位)`。"""
    if not acct:
        return ''
    uid = str(acct.get('uid') or '')
    name = str(acct.get('name') or acct.get('phone') or '').strip()
    short = uid[-8:] if len(uid) > 8 else uid
    return f'{name}({short})' if name else short


# ── 汇总 ─────────────────────────────────────────────────────────────

def summary() -> dict:
    now = int(time.time())
    accts = all_raw()
    states: dict[str, int] = {}
    points = 0.0
    daily = 0.0
    invited = 0
    invite_points = 0
    for a in accts:
        st = health(a, now)
        states[st] = states.get(st, 0) + 1
        inv = invite_view(a.get('invite'))
        if inv:
            invited += inv['invited']
            invite_points += inv['granted']
        bal = a.get('balance') or {}
        try:
            points += float(bal.get('available_points') or 0)
            daily += float(bal.get('daily_points') or 0)
        except (TypeError, ValueError):
            pass
    soon = sum(1 for a in accts
               if (remain_seconds(a, now) or 10 ** 9) < 3 * 86400 and health(a, now) == 'ok')
    return {
        'total': len(accts),
        'healthy': states.get('ok', 0),
        'states': states,
        'points_available': points,
        'points_daily': daily,
        'checked_in_today': sum(1 for a in accts if (a.get('checkin_day') or '') == today()),
        'expiring_soon': soon,
        'in_flight': sum(_in_flight.values()),
        'invited': invited,
        'invite_points': invite_points,
    }


def pool_status() -> dict:
    """实时指标用的池快照（与原上游 /status 同形：accounts[].in_flight）。"""
    now = int(time.time())
    accts = all_raw()
    return {
        'connected': True,
        'accounts': [{'uid': a['uid'], 'nickname': a.get('name') or '', 'realm': 'cn',
                      'in_flight': _in_flight.get(a['id'], 0),
                      'healthy': health(a, now) == 'ok'} for a in accts],
        'healthy': sum(1 for a in accts if health(a, now) == 'ok'),
        'total': len(accts),
        'in_flight_full': 0,
        'sticky_sessions': sticky_count(now),
    }
