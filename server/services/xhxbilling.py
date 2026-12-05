"""小浣熊积分账单 ↔ 网关请求日志的配对：把每次调用实际扣的积分回填到请求日志。

小浣熊的对话接口不在响应里返回扣费，只在积分账单（/points/v1/bills）里记一笔
「桌面端 LLM 对话消耗」。实测账单时间就是这次调用**结束**的时刻（与网关写日志的
时刻相差 0–3 秒），所以按「同一账号 + 结束时刻最接近」配对：

  · 候选：账单时间前 BEFORE 秒到后 AFTER 秒内、还没对上账单的日志；
  · 全局按时间差从小到大贪心配对（而不是按账单顺序）——同一账号连着几次调用时，
    逐笔就近会把前一笔账单错配给后一次请求；
  · 对上后：request_logs.credit = 扣的积分（正数），并补记到 usage_daily /
    usage_hourly 与密钥的已用积分（密钥的「积分额度」就靠它）；
  · 账单同步过、且请求结束已超过 SETTLE_GRACE 秒仍没有对应账单的成功请求，记 0
    （实测 llm/v1 非流式调用不产生扣费账单）。之后若有迟到的账单，仍会覆盖这个 0。

不是网关发起的调用（账号页「测活」、官方客户端在同一账号上的对话）没有日志可配，
账单留在 xhx_bills 里，照常计入积分收支统计。
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import threading
import time

from .. import db
from . import xhxaccounts

logger = logging.getLogger(__name__)

BEFORE = 5            # 账单比日志早几秒以内算同一次（流式尾帧比上游结算晚到）
AFTER = 20            # 账单比日志晚几秒以内算同一次
SETTLE_GRACE = 120    # 请求结束多久后还没账单，就当作没扣积分
LOOKBACK = 3 * 86400  # 只处理最近 3 天，避免全表扫描
SETTLE_DELAY = 15     # 请求结束后多久去拉账单（让上游结算、网关写完日志）
MIN_INTERVAL = 30     # 同一账号两次拉账单的最小间隔

_synced_at: dict[str, int] = {}     # uid → 最近一次成功同步账单时「上游已结算到」的时刻
_tasks: dict[int, asyncio.Task] = {}
_dirty: set[int] = set()
_last_pull: dict[int, float] = {}
_settle_lock = threading.Lock()


def note_synced(uid: str, ts: int | None = None) -> None:
    _synced_at[str(uid)] = int(ts if ts is not None else time.time())


def _is_chat_bill(event: str | None) -> bool:
    # 「任务消耗 · xxx」是官方客户端任务模式的消耗，不可能来自网关
    return not str(event or '').startswith('任务消耗')


def _bill_windows(bills: list, since: int) -> list[tuple[int, int]]:
    """把未配对账单的时间戳合并成若干个窄区间 [lo, hi]，走 idx_logs_ts 范围检索。"""
    times = sorted(int(b['ts']) for b in bills)
    windows: list[tuple[int, int]] = []
    for t in times:
        lo = max(since, t - BEFORE)
        hi = t + AFTER
        if hi < lo:
            continue
        if windows and lo <= windows[-1][1] + 60:
            windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
        else:
            windows.append((lo, hi))
    return windows


def settle(now: float | None = None) -> int:
    """配对还没对上的账单与日志，返回新对上的条数。纯本地计算，不访问上游。"""
    with _settle_lock:
        now = int(time.time() if now is None else now)
        since = now - LOOKBACK
        labels: dict[str, str] = {}
        for a in xhxaccounts.all_raw():
            lab = xhxaccounts.label(a)
            if lab:
                labels[lab] = str(a['uid'])
        if not labels:
            return 0
        synced_snap = dict(_synced_at)
        marks = ','.join('?' * len(labels))
        label_keys = tuple(labels.keys())

        bills = [b for b in db.query(
            'SELECT uid, bill_id, ts, points, event FROM xhx_bills '
            'WHERE log_id IS NULL AND points < 0 AND ts >= ?', (since - AFTER,))
            if _is_chat_bill(b['event'])]

        matched = 0
        used_logs: set[int] = set()
        if bills:
            windows = _bill_windows(bills, since)
            cand_logs: list = []
            for i in range(0, len(windows), 40):
                chunk = windows[i:i + 40]
                cond = ' OR '.join('(ts BETWEEN ? AND ?)' for _ in chunk)
                w_args: list[int] = []
                for lo, hi in chunk:
                    w_args.extend((lo, hi))
                cand_logs.extend(db.query(
                    f'SELECT id, ts, key_id, model, realm, account, status FROM request_logs '
                    f'WHERE ({cond}) AND (credit IS NULL OR credit = 0) AND account IN ({marks})',
                    (*w_args, *label_keys)))
            if cand_logs:
                by_uid: dict[str, list] = {}
                for lg in cand_logs:
                    by_uid.setdefault(labels[lg['account']], []).append(lg)
                ts_by_uid: dict[str, list[int]] = {}
                for uid, lst in by_uid.items():
                    lst.sort(key=lambda r: int(r['ts']))
                    ts_by_uid[uid] = [int(r['ts']) for r in lst]

                pairs = []
                for b in bills:
                    uid = str(b['uid'])
                    lst = by_uid.get(uid)
                    if not lst:
                        continue
                    bts = int(b['ts'])
                    ts_arr = ts_by_uid[uid]
                    idx = bisect.bisect_left(ts_arr, bts - BEFORE)
                    while idx < len(ts_arr) and ts_arr[idx] <= bts + AFTER:
                        lg = lst[idx]
                        delta = ts_arr[idx] - bts
                        pairs.append((abs(delta), bts, b, lg))
                        idx += 1

                pairs.sort(key=lambda p: (p[0], p[1]))
                used_bills: set[tuple[str, str]] = set()
                for _d, _t, b, lg in pairs:
                    bk = (str(b['uid']), str(b['bill_id']))
                    if bk in used_bills or lg['id'] in used_logs:
                        continue
                    used_bills.add(bk)
                    used_logs.add(lg['id'])
                    pts = -float(b['points'])
                    db.execute('UPDATE request_logs SET credit = ? WHERE id = ?', (pts, lg['id']))
                    db.execute('UPDATE xhx_bills SET log_id = ? WHERE uid = ? AND bill_id = ?',
                               (lg['id'], bk[0], bk[1]))
                    if lg['key_id']:
                        db.execute('UPDATE api_keys SET used_credit = used_credit + ? WHERE id = ?',
                                   (pts, lg['key_id']))
                        db.add_credit(lg['key_id'], lg['model'] or '', lg['realm'], lg['ts'], pts)
                    matched += 1

        # 账单已同步到请求结束之后足够久、仍然没对上的成功请求 → 没扣积分（记 0）
        # 只查 credit IS NULL 的未结算行（走局部索引 idx_logs_unsettled），并按批单次提交
        if synced_snap:
            unsettled = db.query(
                f'SELECT id, ts, account FROM request_logs '
                f'WHERE ts >= ? AND status = 200 AND credit IS NULL AND account IN ({marks})',
                (since, *label_keys))
            zero_ids = [
                int(lg['id']) for lg in unsettled
                if lg['id'] not in used_logs
                and int(lg['ts']) + SETTLE_GRACE <= synced_snap.get(labels[lg['account']], 0)
            ]
            for i in range(0, len(zero_ids), 500):
                batch = zero_ids[i:i + 500]
                ph = ','.join('?' * len(batch))
                db.execute(
                    f'UPDATE request_logs SET credit = 0 WHERE credit IS NULL AND id IN ({ph})',
                    batch)
        return matched


async def settle_account(account_id: int) -> int:
    """拉一次该账号的新账单（增量）再配对。"""
    from . import xhxtasks
    acct = xhxaccounts.get(account_id)
    if not acct:
        return 0
    await xhxtasks.sync_bills(acct)
    return await asyncio.to_thread(settle)


async def _settle_later(account_id: int) -> None:
    try:
        while True:
            _dirty.discard(account_id)
            wait = max(SETTLE_DELAY,
                       _last_pull.get(account_id, 0) + MIN_INTERVAL - time.time())
            await asyncio.sleep(wait)
            _last_pull[account_id] = time.time()
            try:
                await settle_account(account_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 旁路统计，失败只记日志
                logger.info('回填积分失败（账号 %s）：%s', account_id, exc)
            # 再等一个宽限期补一次：把「没有账单 → 记 0」落下来
            if account_id not in _dirty:
                await asyncio.sleep(SETTLE_GRACE + 5)
                _last_pull[account_id] = time.time()
                try:
                    await settle_account(account_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.info('回填积分失败（账号 %s）：%s', account_id, exc)
            if account_id not in _dirty:
                return
    finally:
        _tasks.pop(account_id, None)


def schedule(account_id: int) -> None:
    """一次调用结束（账号归还）后调用：稍后拉账单并回填积分。同一账号合并成一个任务。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _dirty.add(account_id)
    task = _tasks.get(account_id)
    if task is None or task.done():
        _tasks[account_id] = loop.create_task(_settle_later(account_id))


def stop() -> None:
    for t in list(_tasks.values()):
        if not t.done():
            t.cancel()
    _tasks.clear()
    _dirty.clear()
