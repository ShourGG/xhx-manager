"""v1.2.12 回归测试：事件循环去阻塞、SQLite 事务合并、热路径缓存与合成流分批收敛。"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, keysvc  # noqa: E402
from server.routers import gateway  # noqa: E402
from server.services import tap as tap_svc, xhxaccounts, xhxupstream  # noqa: E402


def _jwt(sub: str = 'pu-u1', exp: int | None = None) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or int(time.time()) + 30 * 86400})}.sig"


class _CountingConnProxy:
    """透明代理 sqlite3.Connection，用于精确统计 SQL 与 commit 次数。"""

    def __init__(self, real_conn) -> None:  # noqa: ANN001
        self._real = real_conn
        self.sqls: list[str] = []
        self.commits: int = 0
        self.rollbacks: int = 0

    def execute(self, sql: str, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        self.sqls.append(sql)
        return self._real.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        self.sqls.append(sql)
        return self._real.executemany(sql, *args, **kwargs)

    def commit(self) -> None:
        self.commits += 1
        self._real.commit()

    def rollback(self) -> None:
        self.rollbacks += 1
        self._real.rollback()

    def __getattr__(self, name: str):  # noqa: ANN201
        return getattr(self._real, name)


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'v1212.db'
        db._conn = None
        db.connect()
        with xhxaccounts._lock:
            xhxaccounts._in_flight.clear()
            xhxaccounts._pending_usage.clear()
            xhxaccounts._cand_cache.clear()
            xhxaccounts._cand_cache_key = ('', 0, -1)
            xhxaccounts._flush_scheduled = False
            xhxaccounts._model_block.clear()
            xhxaccounts._v2_block.clear()
            xhxaccounts._sticky_conv.clear()

    def tearDown(self) -> None:
        with xhxaccounts._lock:
            xhxaccounts._in_flight.clear()
            xhxaccounts._pending_usage.clear()
            xhxaccounts._cand_cache.clear()
            xhxaccounts._cand_cache_key = ('', 0, -1)
            xhxaccounts._flush_scheduled = False
            xhxaccounts._model_block.clear()
            xhxaccounts._v2_block.clear()
            xhxaccounts._sticky_conv.clear()
        try:
            if db._conn is not None:
                raw = getattr(db._conn, '_real', db._conn)
                raw.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig_db
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _add_account(self, sub: str, name: str = '') -> dict:
        acct = xhxaccounts.upsert_login(
            token='biz-' + sub,
            access_token=_jwt(sub),
            source='test',
            name=name,
        )
        return xhxaccounts.get(acct['id']) or acct


class ConfigAndPacingTest(_TempDbCase):
    def test_v1212_config_defaults_and_busy_timeout(self) -> None:
        self.assertEqual(config.APP_VERSION, '1.2.12')
        self.assertEqual(config.XHX_SYNTH_PACE_MS, 2)
        self.assertEqual(config.XHX_SYNTH_MAX_BATCHES, 3)
        self.assertEqual(config.XHX_KEEPALIVE, 45)
        self.assertEqual(config.XHX_POOL_MAX_CONNECTIONS, 520)
        self.assertEqual(config.XHX_POOL_MAX_KEEPALIVE, 64)
        row = db.query_one('PRAGMA busy_timeout')
        self.assertIsNotNone(row)
        self.assertEqual(int(row[0]), 10000)

    def test_paced_iter_bounds_sleep_batches_and_preserves_all_frames(self) -> None:
        frames = [f'data: {{"i": {i}}}\n\n'.encode() for i in range(45)]
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        async def run_default() -> list[bytes]:
            with mock.patch.object(config, 'XHX_SYNTH_PACE_MS', 2), \
                    mock.patch.object(config, 'XHX_SYNTH_MAX_BATCHES', 3), \
                    mock.patch.object(asyncio, 'sleep', side_effect=fake_sleep):
                return [f async for f in xhxupstream._paced_iter(frames)]

        out = asyncio.run(run_default())
        self.assertEqual(out, frames)
        self.assertGreaterEqual(len(sleeps), 1, '默认配置必须保持多批分包下发')
        self.assertLessEqual(len(sleeps), 3, '中间帧异步 sleep 批数不得超过 XHX_SYNTH_MAX_BATCHES=3')
        self.assertTrue(all(abs(d - 0.002) < 1e-9 for d in sleeps))

        # pace_ms=0 或帧数 <= 2 不 sleep，仍保序输出
        sleeps.clear()

        async def run_zero() -> tuple[list[bytes], list[bytes]]:
            with mock.patch.object(asyncio, 'sleep', side_effect=fake_sleep):
                with mock.patch.object(config, 'XHX_SYNTH_PACE_MS', 0):
                    o1 = [f async for f in xhxupstream._paced_iter(frames)]
                with mock.patch.object(config, 'XHX_SYNTH_PACE_MS', 2):
                    o2 = [f async for f in xhxupstream._paced_iter(frames[:2])]
            return o1, o2

        o1, o2 = asyncio.run(run_zero())
        self.assertEqual(o1, frames)
        self.assertEqual(o2, frames[:2])
        self.assertEqual(sleeps, [])


class SettingsCacheTest(_TempDbCase):
    def test_get_setting_cache_hit_isolation_and_invalidation(self) -> None:
        db.set_setting('cfg', {'nested': [1, 2]})

        real_conn = db.connect()
        proxy = _CountingConnProxy(real_conn)
        db._conn = proxy  # type: ignore[assignment]
        try:
            # 首次读触发 1 次 SQL
            v1 = db.get_setting('cfg')
            self.assertEqual(v1, {'nested': [1, 2]})
            select_count_1 = sum('from settings' in s.lower() for s in proxy.sqls)
            self.assertEqual(select_count_1, 1)

            # 原地修改返回对象绝不能污染缓存
            v1['nested'].append(99)
            v1['extra'] = True

            # 二次读命中内存缓存（0 次额外 SQL）且拿到未污染副本
            v2 = db.get_setting('cfg')
            self.assertEqual(v2, {'nested': [1, 2]})
            select_count_2 = sum('from settings' in s.lower() for s in proxy.sqls)
            self.assertEqual(select_count_2, 1)

            # 缺失键同样缓存，不重复查 SQLite
            self.assertEqual(db.get_setting('absent_key', 'd1'), 'd1')
            self.assertEqual(db.get_setting('absent_key', 'd2'), 'd2')
            select_count_3 = sum('from settings' in s.lower() for s in proxy.sqls)
            self.assertEqual(select_count_3, 2)

            # db.set_setting 立即失效
            db.set_setting('cfg', {'nested': [3]})
            self.assertEqual(db.get_setting('cfg'), {'nested': [3]})

            # 原生 UPDATE / INSERT / DELETE settings SQL 立即失效
            db.execute("UPDATE settings SET value = ? WHERE key = 'cfg'", (json.dumps({'raw': 1}),))
            self.assertEqual(db.get_setting('cfg'), {'raw': 1})

            db.execute("INSERT INTO settings(key, value) VALUES('raw_k', ?)", (json.dumps('ok'),))
            self.assertEqual(db.get_setting('raw_k'), 'ok')

            db.execute("DELETE FROM settings WHERE key = 'raw_k'")
            self.assertEqual(db.get_setting('raw_k', 'gone'), 'gone')
        finally:
            db._conn = real_conn

        # 切换 DB_PATH 后立即隔离旧库缓存
        other_path = Path(self._tmp.name) / 'other.db'
        real_conn.close()
        db._conn = None
        config.DB_PATH = other_path
        db.connect()
        self.assertIsNone(db.get_setting('cfg'))


class AccountsCacheAndBatchFlushTest(_TempDbCase):
    def test_model_unavailable_zero_sql_shortcut_and_candidate_cache(self) -> None:
        a1 = self._add_account('u-1', '一号')
        a2 = self._add_account('u-2', '二号')

        real_conn = db.connect()
        proxy = _CountingConnProxy(real_conn)
        db._conn = proxy  # type: ignore[assignment]
        try:
            # 1) 无任何封禁时 model_unavailable_everywhere 0 次 SQL 短路
            self.assertFalse(xhxaccounts.model_unavailable_everywhere('sn-kimi-k3-1-pro'))
            self.assertEqual(len(proxy.sqls), 0)

            # 2) candidates() 首次加载 1 次 SQL，后续多次调用 0 次 SQL
            c1 = xhxaccounts.candidates()
            self.assertEqual(len(c1), 2)
            cand_queries_1 = sum('from xhx_accounts' in s.lower() for s in proxy.sqls)
            self.assertEqual(cand_queries_1, 1)

            # 修改返回 dict 不污染内部缓存
            c1[0]['name'] = 'mutated'
            c2 = xhxaccounts.candidates()
            self.assertEqual(c2[0]['name'], '一号')
            cand_queries_2 = sum('from xhx_accounts' in s.lower() for s in proxy.sqls)
            self.assertEqual(cand_queries_2, 1)

            # 仅封禁 1 个账号 -> False；全部封禁 -> True
            xhxaccounts.block_model(a1['id'], 'sn-secret')
            self.assertFalse(xhxaccounts.model_unavailable_everywhere('sn-secret'))
            xhxaccounts.block_model(a2['id'], 'sn-secret')
            self.assertTrue(xhxaccounts.model_unavailable_everywhere('sn-secret'))

            # 3) 同步模式下 pick() 遵循 LRU 与 in_flight，且立即刷盘
            p1 = xhxaccounts.pick()
            self.assertEqual(p1['id'], a1['id'])
            self.assertEqual(xhxaccounts._in_flight.get(a1['id']), 1)
            p2 = xhxaccounts.pick()
            self.assertEqual(p2['id'], a2['id'])
            xhxaccounts.release(a1['id'])
            xhxaccounts.release(a2['id'])
            self.assertEqual(xhxaccounts.get(a1['id'])['requests'], 1)
            self.assertEqual(xhxaccounts.get(a2['id'])['requests'], 1)

            # 4) 原生 INSERT INTO xhx_accounts 立即刷新候选缓存
            now = int(time.time())
            db.execute(
                'INSERT INTO xhx_accounts(uid, name, phone, token, access_token, exp, source, '
                'created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('u-3', '三号', '', 'biz-u3', _jwt('u-3'), now + 3600, 'raw', now, now),
            )
            c3 = xhxaccounts.candidates()
            self.assertEqual({a['uid'] for a in c3}, {'u-1', 'u-2', 'u-3'})
        finally:
            db._conn = real_conn

    def test_async_pick_batches_usage_and_flushes_on_explicit_or_read(self) -> None:
        a1 = self._add_account('u-async-1', '异步一号')
        a2 = self._add_account('u-async-2', '异步二号')

        # 预热缓存
        self.assertEqual(len(xhxaccounts.candidates()), 2)

        real_conn = db.connect()
        proxy = _CountingConnProxy(real_conn)
        db._conn = proxy  # type: ignore[assignment]
        try:
            async def run_async_picks() -> None:
                # 连续 5 次选号（每次选完立刻 release，靠 last_used_at 内存中更新交替轮转）
                picked_ids: list[int] = []
                for step in range(5):
                    with mock.patch.object(time, 'time', return_value=float(1_700_000_000 + step)):
                        chosen = xhxaccounts.pick()
                    self.assertIsNotNone(chosen)
                    picked_ids.append(chosen['id'])
                    xhxaccounts.release(chosen['id'])

                # 异步模式下未到 2s 刷盘窗口：DB 中 requests 尚未更新，但内存中已有 pending
                self.assertEqual(picked_ids, [a1['id'], a2['id'], a1['id'], a2['id'], a1['id']])
                r1_before = real_conn.execute(
                    'SELECT requests FROM xhx_accounts WHERE id = ?', (a1['id'],)).fetchone()
                self.assertEqual(r1_before['requests'], 0)

                # 显式 flush_pending_usage() 精确落库，且不触发候选缓存重载
                proxy.sqls.clear()
                flushed = xhxaccounts.flush_pending_usage()
                self.assertEqual(flushed, 2)
                r1_after = real_conn.execute(
                    'SELECT requests, last_used_at FROM xhx_accounts WHERE id = ?', (a1['id'],)).fetchone()
                r2_after = real_conn.execute(
                    'SELECT requests, last_used_at FROM xhx_accounts WHERE id = ?', (a2['id'],)).fetchone()
                self.assertEqual(r1_after['requests'], 3)
                self.assertEqual(r2_after['requests'], 2)
                self.assertEqual(r1_after['last_used_at'], 1_700_000_004)
                self.assertEqual(r2_after['last_used_at'], 1_700_000_003)

                # flush 后立刻调 candidates() 命中推进后的 _cand_cache_key，0 次 SELECT 重载
                proxy.sqls.clear()
                _ = xhxaccounts.candidates()
                self.assertEqual(sum('select' in s.lower() for s in proxy.sqls), 0)

                # 再 pick 两次，直接调 get() / all_raw() 必须自动排空并看到最新计数
                c_next = xhxaccounts.pick()
                xhxaccounts.release(c_next['id'])
                got = xhxaccounts.get(c_next['id'])
                self.assertEqual(got['requests'], 3 if c_next['id'] == a2['id'] else 4)

                c_next2 = xhxaccounts.pick()
                xhxaccounts.release(c_next2['id'])
                all_rows = {a['id']: a['requests'] for a in xhxaccounts.all_raw()}
                self.assertEqual(sum(all_rows.values()), 7)

            asyncio.run(run_async_picks())
        finally:
            db._conn = real_conn


class RecordTransactionAndCaptureFastPathTest(_TempDbCase):
    def test_record_single_commit_merged_touch_and_savepoint_isolation(self) -> None:
        created = keysvc.create_key('v1212-key')
        key = keysvc.resolve(created['key'])
        self.assertIsNotNone(key)

        real_conn = db.connect()
        proxy = _CountingConnProxy(real_conn)
        db._conn = proxy  # type: ignore[assignment]
        try:
            proxy.sqls.clear()
            proxy.commits = 0
            gateway._record(
                key, '10.0.0.1', 'sn-kimi-k3-1-pro', '', 200,
                100, 50, 123, 'pytest-ua', None, True,
                credit=0.25,
                usage={'prompt_tokens': 100, 'completion_tokens': 50, 'credit': 0.25},
                account='test(u1)',
            )
            self.assertEqual(proxy.commits, 1, '单次 _record 必须合并为恰好 1 次 conn.commit()')
            api_key_updates = [s for s in proxy.sqls if s.lstrip().upper().startswith('UPDATE API_KEYS')]
            self.assertEqual(len(api_key_updates), 1, 'keysvc.touch 必须把多次 UPDATE api_keys 合并为 1 条 SQL')

            refreshed = keysvc.resolve(created['key'])
            self.assertEqual(refreshed['used_tokens'], 150)
            self.assertEqual(refreshed['daily_used_tokens'], 150)
            self.assertAlmostEqual(refreshed['used_credit'], 0.25)
            log_cnt = db.query_one('SELECT COUNT(*) AS n FROM request_logs')['n']
            self.assertEqual(log_cnt, 1)

            # savepoint 隔离：bump_usage 抛异常时，request_logs 必须依然成功提交，且 api_keys 增量回滚
            proxy.commits = 0
            with mock.patch.object(db, 'bump_usage', side_effect=RuntimeError('simulated usage failure')):
                gateway._record(
                    key, '10.0.0.2', 'sn-kimi-k3-1-pro', '', 200,
                    200, 100, 88, 'pytest-ua', None, False,
                    credit=0.5,
                    usage={'prompt_tokens': 200, 'completion_tokens': 100, 'credit': 0.5},
                )
            self.assertEqual(proxy.commits, 1)
            log_cnt_after = db.query_one('SELECT COUNT(*) AS n FROM request_logs')['n']
            self.assertEqual(log_cnt_after, 2, 'bump_usage 失败不得回滚第一段已写入的 request_logs')
            refreshed2 = keysvc.resolve(created['key'])
            self.assertEqual(refreshed2['used_tokens'], 150, '第二段 savepoint 失败时应回滚 keysvc.touch 变更')

            # post_commit 推迟清理：事务内触发 _REQUEST_LOG_CHECK_EVERY 时，在事务提交后执行（_in_tx() 为 False）
            prune_states: list[bool] = []

            def spy_prune() -> int:
                prune_states.append(db._in_tx())
                return 0

            with mock.patch.object(db, '_REQUEST_LOG_CHECK_EVERY', 1), \
                    mock.patch.object(db, '_request_log_writes', 0), \
                    mock.patch.object(db, '_prune_request_logs', side_effect=spy_prune):
                gateway._record(
                    None, '10.0.0.3', 'sn-kimi-k3-1-pro', '', 200,
                    0, 0, 10, 'pytest-ua', None, False,
                )
            self.assertEqual(prune_states, [False], '_prune_request_logs 应在事务提交后、_in_tx()==False 时运行')
        finally:
            db._conn = real_conn

    def test_arecord_runs_off_event_loop_thread(self) -> None:
        recorded_tids: list[int] = []
        orig_record = gateway._record

        def spy_record(*args, **kwargs):  # noqa: ANN002, ANN003
            recorded_tids.append(threading.get_ident())
            return orig_record(*args, **kwargs)

        async def run() -> int:
            loop_tid = threading.get_ident()
            with mock.patch.object(gateway, '_record', side_effect=spy_record):
                await gateway._arecord(
                    None, '127.0.0.1', 'sn-kimi-k3-1-pro', '', 200,
                    1, 1, 5, 'ua', None, False,
                )
            return loop_tid

        loop_tid = asyncio.run(run())
        self.assertEqual(len(recorded_tids), 1)
        self.assertNotEqual(recorded_tids[0], loop_tid, '_arecord 必须在后台工作线程执行')

    def test_acapture_fast_path_skips_thread_when_disabled_and_honors_enable_or_patch(self) -> None:
        self.assertFalse(tap_svc.enabled())
        self.assertFalse(gateway._should_capture())

        # 1) 默认关闭且未打桩 -> 不调用 asyncio.to_thread
        async def run_disabled() -> None:
            with mock.patch.object(asyncio, 'to_thread', side_effect=AssertionError('不应派发后台线程')):
                await gateway._acapture(
                    body={}, headers=[], key=None, ua='ua',
                    path='/v1/chat/completions', protocol='chat', status=200,
                )

        asyncio.run(run_disabled())

        # 2) 未开启 tap，但单测 monkeypatch tap_svc.capture -> 正常触发
        patched_calls: list[dict] = []

        def fake_capture(**kwargs):  # noqa: ANN003
            patched_calls.append(kwargs)
            return 1

        async def run_patched() -> None:
            with mock.patch.object(tap_svc, 'capture', side_effect=fake_capture):
                self.assertTrue(gateway._should_capture())
                await gateway._acapture(
                    body={'k': 1}, headers=[], key=None, ua='ua',
                    path='/v1/chat/completions', protocol='chat', status=200,
                )

        asyncio.run(run_patched())
        self.assertEqual(len(patched_calls), 1)
        self.assertEqual(patched_calls[0]['status'], 200)

        # 3) 开启 tap 配置 -> 正常通过 asyncio.to_thread 捕获
        tap_svc.save_settings({'enabled': True})
        self.assertTrue(gateway._should_capture())
        to_thread_calls: list[object] = []
        orig_to_thread = asyncio.to_thread

        async def spy_to_thread(fn, /, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            to_thread_calls.append(fn)
            return await orig_to_thread(fn, *args, **kwargs)

        async def run_enabled() -> None:
            with mock.patch.object(asyncio, 'to_thread', side_effect=spy_to_thread):
                await gateway._acapture(
                    body={'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]},
                    headers=[('user-agent', 'pytest')],
                    key=None, ua='pytest',
                    path='/v1/chat/completions', protocol='chat', status=200,
                    payload={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]},
                )

        asyncio.run(run_enabled())
        self.assertEqual(len(to_thread_calls), 1)
        self.assertIs(to_thread_calls[0], tap_svc.capture)
        turns = db.query_one('SELECT COUNT(*) AS n FROM tap_turns')['n']
        self.assertEqual(turns, 1)


if __name__ == '__main__':
    unittest.main()
