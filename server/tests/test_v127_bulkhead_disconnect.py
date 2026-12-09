"""v1.2.7 核心补丁回归测试：
1. 默认出站浏览器 UA 去特征化、APP_VERSION=1.2.7 与 XHX_V2_MAX_IN_FLIGHT=1 单号并发溢出；
2. llm/v1 模型级并发舱壁排队/超时/取消安全、v2 原生流不受 v1 舱壁阻塞、_GenStream 未消费直接 aclose 防泄漏；
3. /v1/responses 请求日志 account 归属补齐、客户端断连 <1.5s 秒级取消上游任务并记 499（非 0 token 假 200）；
4. 未知 POST /v1/embeddings 等路径在挂载 SPA 兜底路由时仍回 404 not_found，而 DELETE /v1/chat/completions 回 405。
"""
from __future__ import annotations

import asyncio
import base64
import json
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

from server import config, db, keysvc, main as server_main, security  # noqa: E402
from server.routers import gateway, responses  # noqa: E402
from server.services import tap as tap_svc, xhx, xhxaccounts, xhxupstream  # noqa: E402


def _jwt(sub: str = 'pu-u1', exp: int | None = None) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or int(time.time()) + 30 * 86400})}.sig"


COMPLETION_OK = {
    'id': 'cmpl-v127',
    'created': 1,
    'model': 'sn-kimi-k3-1-pro',
    'object': 'chat.completion',
    'choices': [{
        'index': 0,
        'finish_reason': 'stop',
        'message': {'role': 'assistant', 'content': 'hello from v127'},
    }],
    'usage': {'prompt_tokens': 11, 'completion_tokens': 5, 'total_tokens': 16},
}


class _TempEnvTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = Path(self._tmp.name) / 'v127.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'test-secret-key',
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('pw')}],
            'api_keys': [],
        })
        xhxaccounts._in_flight.clear()

    def tearDown(self) -> None:
        asyncio.run(config.close_clients())
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE = self._orig
        xhxaccounts._in_flight.clear()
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


class ConfigDefaultsAndV2InFlightTest(_TempEnvTest):
    def test_version_and_browser_user_agent_defaults(self) -> None:
        self.assertEqual(config.APP_VERSION, '1.2.10')
        self.assertEqual(
            config.XHX_USER_AGENT,
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        )
        self.assertNotIn('xhx-manager', config.XHX_USER_AGENT)
        self.assertEqual(xhx.headers('tok')['user-agent'], config.XHX_USER_AGENT)
        self.assertEqual(config.XHX_V2_MAX_IN_FLIGHT, 1)
        self.assertEqual(config.XHX_MODEL_CONCURRENCY, '')
        self.assertEqual(config.XHX_MODEL_QUEUE_TIMEOUT, 35)
        self.assertLess(config.XHX_MODEL_QUEUE_TIMEOUT, config.XHX_SYNTH_COMMIT_AFTER)

    def test_v2_single_account_concurrency_overflows_second_request_to_v1(self) -> None:
        self._add_account('u-only', '单号')
        v2_entered = asyncio.Event()
        release_v2 = asyncio.Event()
        v1_calls = 0

        async def fake_v2_open(_token: str, _body: dict) -> httpx.Response:
            v2_entered.set()

            async def raw_gen():
                await release_v2.wait()
                yield b'data: {"choices":[{"delta":{"content":"v2-ok"},"finish_reason":"stop"}]}\n\n'
                yield b'data: [DONE]\n\n'

            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=raw_gen())

        async def fake_v1(_token: str, _body: dict):
            nonlocal v1_calls
            v1_calls += 1
            return 200, COMPLETION_OK

        async def run_concurrent():
            body = {'model': 'sn-kimi-k3-1-pro', 'stream': True,
                    'messages': [{'role': 'user', 'content': 'hi'}]}
            r1 = await xhxupstream.chat(body)
            await v2_entered.wait()
            # 此时唯一账号已有 1 条 v2 流在途（XHX_V2_MAX_IN_FLIGHT=1），第 2 条 auto 请求必须平滑溢出走 v1
            r2 = await xhxupstream.chat(body)
            b2 = await r2.aread()
            await r2.aclose()
            release_v2.set()
            b1 = await r1.aread()
            await r1.aclose()
            return b1, b2

        with mock.patch.object(xhxupstream, 'stream_mode', return_value='auto'), \
                mock.patch.object(xhx, 'chat_v2_open', fake_v2_open), \
                mock.patch.object(xhx, 'chat_v1', fake_v1):
            b1, b2 = asyncio.run(run_concurrent())

        self.assertIn(b'v2-ok', b1)
        deltas_b2 = []
        for line in b2.decode('utf-8').splitlines():
            if line.startswith('data:') and line[5:].strip() != '[DONE]':
                obj = json.loads(line[5:].strip())
                if obj.get('choices'):
                    deltas_b2.append(obj['choices'][0].get('delta', {}).get('content') or '')
        self.assertEqual(''.join(deltas_b2), 'hello from v127')
        self.assertEqual(v1_calls, 1, '单号 v2 在途达 1 时，并发请求应平滑溢出走 v1')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)


class ModelBulkheadAndGenStreamLeakTest(_TempEnvTest):
    def setUp(self) -> None:
        super().setUp()
        self.a1 = self._add_account('u-1', '一号')
        self.a2 = self._add_account('u-2', '二号')

    def test_v1_model_bulkhead_queues_without_holding_account_and_times_out_with_429(self) -> None:
        active_kimi = 0
        max_active_kimi = 0
        in_flight_while_queued = -1
        first_entered = asyncio.Event()
        allow_first_exit = asyncio.Event()

        async def fake_v1(_token: str, body: dict):
            nonlocal active_kimi, max_active_kimi
            if 'kimi-k3' in str(body.get('model') or '').lower():
                active_kimi += 1
                max_active_kimi = max(max_active_kimi, active_kimi)
                first_entered.set()
                try:
                    await allow_first_exit.wait()
                finally:
                    active_kimi -= 1
            return 200, COMPLETION_OK

        async def scenario_queue_and_unmatched():
            nonlocal in_flight_while_queued
            t1 = asyncio.create_task(xhxupstream._v1_call({
                'model': 'SN-KIMI-K3-1-PRO',
                'messages': [{'role': 'user', 'content': '1'}],
            }))
            await first_entered.wait()
            t2 = asyncio.create_task(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': '2'}],
            }))
            await asyncio.sleep(0.03)
            # t2 正在舱壁队列等待，绝不能提前占用账号 _in_flight！
            in_flight_while_queued = xhxaccounts.summary()['in_flight']

            # 未匹配规则的其它模型不受 kimi-k3:1 阻塞
            st_other, _, _ = await xhxupstream._v1_call({
                'model': 'sn-deepseek-v4-1-flash-1017',
                'messages': [{'role': 'user', 'content': 'other'}],
            })
            self.assertEqual(st_other, 200)

            allow_first_exit.set()
            r1, r2 = await asyncio.gather(t1, t2)
            return r1, r2

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 2.0), \
                mock.patch.object(xhx, 'chat_v1', fake_v1):
            r1, r2 = asyncio.run(scenario_queue_and_unmatched())

        self.assertEqual((r1[0], r2[0]), (200, 200))
        self.assertEqual(max_active_kimi, 1, 'kimi-k3 在途 v1 并发数不得突破舱壁上限 1')
        self.assertEqual(in_flight_while_queued, 1, '排队等待舱壁槽位的请求在选号前不得占用账号 in_flight')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

        # 验证跨 asyncio.run 新事件循环 + 超时返回 429 + 取消不丢槽位
        hold = asyncio.Event()
        entered2 = asyncio.Event()

        async def blocking_v1(_token: str, _body: dict):
            entered2.set()
            await hold.wait()
            return 200, COMPLETION_OK

        async def scenario_timeout_and_cancel():
            holder = asyncio.create_task(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'hold'}],
            }))
            await entered2.wait()

            # 1) 超时拿不到槽位 -> 429 rate_limit_exceeded
            st_429, pl_429, _ = await xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'timeout'}],
            })
            self.assertEqual(st_429, 429)
            self.assertEqual(pl_429['error']['code'], 'rate_limit_exceeded')
            self.assertEqual(pl_429['error']['type'], 'rate_limit_error')
            self.assertIn('当前排队请求过多', pl_429['error']['message'])

            # 2) 排队中途被 CancelledError 取消，不能多 release 也不能漏 release
            waiter = asyncio.create_task(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'cancel-waiter'}],
            }))
            await asyncio.sleep(0.01)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter

            # 3) 执行中途被 CancelledError 取消，必须归还唯一槽位，后续请求能立即拿到
            holder.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await holder

            hold.set()
            st_after, _, _ = await xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'after-cancel'}],
            })
            self.assertEqual(st_after, 200)

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 0.05), \
                mock.patch.object(xhx, 'chat_v1', blocking_v1):
            asyncio.run(scenario_timeout_and_cancel())

        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_v2_native_stream_is_never_blocked_by_v1_model_bulkhead(self) -> None:
        v1_started = asyncio.Event()
        v1_release = asyncio.Event()

        async def slow_v1(_token: str, _body: dict):
            v1_started.set()
            await v1_release.wait()
            return 200, COMPLETION_OK

        async def fast_v2(_token: str, _body: dict) -> httpx.Response:
            async def gen():
                yield b'data: {"choices":[{"delta":{"content":"v2-unblocked"},"finish_reason":"stop"}]}\n\n'
                yield b'data: [DONE]\n\n'

            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=gen())

        async def run_both():
            t_v1 = asyncio.create_task(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'v1-occupy'}],
            }))
            await v1_started.wait()

            # v1 舱壁 (kimi-k3:1) 已满，但 v2 原生流绝不经过 v1 舱壁，应在另一健康账号上立即返回！
            t0 = time.monotonic()
            resp_v2 = await xhxupstream._v2_stream({
                'model': 'sn-kimi-k3-1-pro',
                'stream': True,
                'messages': [{'role': 'user', 'content': 'v2-fast'}],
            }, fallback=True)
            raw_v2 = await resp_v2.aread()
            await resp_v2.aclose()
            v2_elapsed = time.monotonic() - t0

            v1_release.set()
            await t_v1
            return raw_v2, v2_elapsed

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 5.0), \
                mock.patch.object(xhx, 'chat_v1', slow_v1), \
                mock.patch.object(xhx, 'chat_v2_open', fast_v2):
            raw_v2, v2_elapsed = asyncio.run(run_both())

        self.assertIn(b'v2-unblocked', raw_v2)
        self.assertLess(v2_elapsed, 0.5, 'v2 原生流不应被 v1 舱壁阻塞')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_genstream_unconsumed_aclose_releases_resources_across_v2_office_and_synth(self) -> None:
        # 1) _GenStream 幂等钩子：未迭代直接 aclose 两次，on_close 必须且只能执行 1 次
        hook_calls = 0

        async def never_iterated():
            yield b'never'

        async def check_hook():
            def on_close():
                nonlocal hook_calls
                hook_calls += 1

            gs = xhxupstream._GenStream(never_iterated(), on_close=on_close)
            await gs.aclose()
            await gs.aclose()

        asyncio.run(check_hook())
        self.assertEqual(hook_calls, 1)

        # 2) _wrap_v2_sse 未消费直接 aclose() -> 关闭底层 resp 并释放 account in_flight
        v2_closed = False

        class _DummyV2Resp:
            status_code = 200
            headers = {'content-type': 'text/event-stream'}

            async def aiter_raw(self):
                yield b'data: [DONE]\n\n'

            async def aclose(self) -> None:
                nonlocal v2_closed
                v2_closed = True

        async def check_v2_unconsumed():
            acct = xhxaccounts.pick(set(), 'sn-kimi-k3-1-pro')
            self.assertIsNotNone(acct)
            wrapped = xhxupstream._wrap_v2_sse(_DummyV2Resp(), acct['id'], xhxaccounts.label(acct))  # type: ignore[arg-type]
            self.assertEqual(xhxaccounts._in_flight.get(acct['id'], 0), 1)
            # 完全不调用 aiter_bytes()，直接 aclose()
            await wrapped.aclose()
            await wrapped.aclose()
            self.assertTrue(v2_closed, '未迭代直接 aclose 必须关闭底层 v2 响应')
            self.assertEqual(xhxaccounts._in_flight.get(acct['id'], 0), 0, '未迭代直接 aclose 必须释放账号 in_flight')

        asyncio.run(check_v2_unconsumed())

        # 3) _office 流式分支未消费直接 aclose() -> 关闭底层 resp 并释放 account in_flight
        office_closed = False

        class _DummyOfficeResp:
            status_code = 200
            headers = {'content-type': 'text/event-stream'}

            async def aiter_text(self):
                yield 'data: [DONE]\n\n'

            async def aclose(self) -> None:
                nonlocal office_closed
                office_closed = True

        async def check_office_unconsumed():
            with mock.patch.object(xhx, 'office_open', mock.AsyncMock(return_value=_DummyOfficeResp())):
                resp = await xhxupstream._office({
                    'model': xhx.OFFICE_MODEL,
                    'stream': True,
                    'messages': [{'role': 'user', 'content': 'hi'}],
                })
                self.assertEqual(xhxaccounts.summary()['in_flight'], 1)
                await resp.aclose()
                self.assertTrue(office_closed)
                self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

        asyncio.run(check_office_unconsumed())

        # 4) _synth_stream 慢路径未消费直接 aclose() -> 取消后台 _v1_call Task，释放账号与模型舱壁槽位
        v1_cancelled = False

        async def hanging_v1(_token: str, _body: dict):
            nonlocal v1_cancelled
            try:
                await asyncio.sleep(30.0)
                return 200, COMPLETION_OK
            except asyncio.CancelledError:
                v1_cancelled = True
                raise

        async def check_synth_unconsumed():
            with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                    mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02), \
                    mock.patch.object(xhx, 'chat_v1', hanging_v1):
                resp = await xhxupstream._synth_stream({
                    'model': 'sn-kimi-k3-1-pro',
                    'stream': True,
                    'messages': [{'role': 'user', 'content': 'hi'}],
                })
                self.assertEqual(xhxaccounts.summary()['in_flight'], 1)
                # 不消费流直接 aclose()
                await resp.aclose()
                self.assertTrue(v1_cancelled, '未消费关闭 _synth_stream 必须取消后台 _v1_call 任务')
                self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
                sem = xhxupstream._get_model_v1_semaphore('sn-kimi-k3-1-pro')
                self.assertIsNotNone(sem)
                self.assertFalse(sem.locked(), '取消后模型舱壁槽位必须立即归还')

        asyncio.run(check_synth_unconsumed())

    def test_v128_bulkhead_same_tick_cancel_and_timeout_100_concurrency_zero_leak(self) -> None:
        # 补足 4 个账号，确保 limit=4 的 4 个并发槽位可同时直达上游不撞单号争用
        self._add_account('u-3', '三号')
        self._add_account('u-4', '四号')

        active_v1 = 0
        max_active_v1 = 0

        async def stress_scenario() -> None:
            nonlocal active_v1, max_active_v1
            loop = asyncio.get_running_loop()
            bulkhead = xhxupstream._get_model_v1_bulkhead('sn-kimi-k3-1-pro')
            self.assertIsNotNone(bulkhead)
            assert bulkhead is not None
            self.assertEqual(bulkhead._limit, 4)

            # 阶段 1：精确构造「release() 原子移交槽位给 waiter fut 的同一事件循环 tick 内 task.cancel()」必现碰撞
            hold_gates = [asyncio.Event() for _ in range(4)]
            holders_entered = [asyncio.Event() for _ in range(4)]

            async def gated_v1(_token: str, body: dict):
                idx = int(body['messages'][0]['content'])
                if idx < 4:
                    holders_entered[idx].set()
                    await hold_gates[idx].wait()
                return 200, COMPLETION_OK

            with mock.patch.object(xhx, 'chat_v1', gated_v1), \
                    mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 5.0):
                holders = [
                    asyncio.create_task(xhxupstream._v1_call({
                        'model': 'sn-kimi-k3-1-pro',
                        'messages': [{'role': 'user', 'content': str(i)}],
                    }))
                    for i in range(4)
                ]
                for ev in holders_entered:
                    await ev.wait()
                self.assertEqual(bulkhead._active, 4)

                w1 = asyncio.create_task(xhxupstream._v1_call({
                    'model': 'sn-kimi-k3-1-pro',
                    'messages': [{'role': 'user', 'content': '101'}],
                }))
                w2 = asyncio.create_task(xhxupstream._v1_call({
                    'model': 'sn-kimi-k3-1-pro',
                    'messages': [{'role': 'user', 'content': '102'}],
                }))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertEqual(len(bulkhead._waiters), 2)
                w1_fut = bulkhead._waiters[0]
                self.assertFalse(w1_fut.done())

                # 让 holder[0] 退出并在 release() 执行的同一 tick（w1 恢复运行前）立刻取消 w1！
                orig_release = bulkhead.release
                cancelled_same_tick = False

                def release_then_same_tick_cancel() -> None:
                    nonlocal cancelled_same_tick
                    orig_release()
                    if not cancelled_same_tick and w1_fut.done() and not w1.done():
                        cancelled_same_tick = True
                        w1.cancel()

                with mock.patch.object(bulkhead, 'release', side_effect=release_then_same_tick_cancel):
                    hold_gates[0].set()
                    with self.assertRaises(asyncio.CancelledError):
                        await w1
                    self.assertTrue(cancelled_same_tick, '必须在 release() 唤醒 w1_fut 的同一 tick 内触发 w1.cancel()')
                    # w1 被同 tick 取消后，防漏守卫必须把槽位无缝转交给队列中的 w2！
                    r_w2 = await asyncio.wait_for(w2, timeout=1.0)
                    self.assertEqual(r_w2[0], 200)

                for g in hold_gates[1:]:
                    g.set()
                await asyncio.gather(*holders)
                self.assertEqual(bulkhead._active, 0)

            # 阶段 2：100 并发协程高强度风暴（随机 0.001s~0.005s 超时 + release 同 tick 随机 task.cancel()）
            rng = random.Random(20261209)
            storm_tasks: list[asyncio.Task] = []

            async def jitter_v1(_token: str, _body: dict):
                nonlocal active_v1, max_active_v1
                active_v1 += 1
                max_active_v1 = max(max_active_v1, active_v1)
                try:
                    mode = rng.randint(0, 2)
                    if mode == 0:
                        await asyncio.sleep(0)
                    elif mode == 1:
                        await asyncio.sleep(rng.uniform(0.0005, 0.004))
                    else:
                        fut_tick = loop.create_future()
                        loop.call_soon(lambda f=fut_tick: None if f.done() else f.set_result(None))
                        await fut_tick
                    return 200, COMPLETION_OK
                finally:
                    active_v1 -= 1

            orig_release_storm = bulkhead.release

            def storm_release_hook() -> None:
                orig_release_storm()
                # 在 release() 刚把槽位交给 waiter fut 的同一 tick 内，以高概率随机取消在途/刚唤醒的 task
                alive = [t for t in storm_tasks if not t.done()]
                if alive and rng.random() < 0.45:
                    rng.choice(alive).cancel()

            with mock.patch.object(xhx, 'chat_v1', jitter_v1), \
                    mock.patch.object(bulkhead, 'release', side_effect=storm_release_hook):
                for i in range(100):
                    config.XHX_MODEL_QUEUE_TIMEOUT = rng.uniform(0.001, 0.005)  # type: ignore[assignment]
                    t = asyncio.create_task(xhxupstream._v1_call({
                        'model': 'sn-kimi-k3-1-pro',
                        'messages': [{'role': 'user', 'content': f'storm-{i}'}],
                    }))
                    storm_tasks.append(t)
                    if i % 4 == 0:
                        await asyncio.sleep(0)
                    elif i % 7 == 0:
                        await asyncio.sleep(0.001)
                    if rng.random() < 0.25:
                        alive = [cand for cand in storm_tasks if not cand.done()]
                        if alive:
                            rng.choice(alive).cancel()

                results = await asyncio.gather(*storm_tasks, return_exceptions=True)

            self.assertEqual(len(results), 100)
            self.assertLessEqual(max_active_v1, 4, '任何时刻在途 v1 并发均不得超过 limit=4')
            self.assertEqual(active_v1, 0)
            self.assertEqual(bulkhead._active, 0, '100 并发同 tick 取消+超时风暴后 _active 必须精确归零，零槽位泄漏')
            self.assertFalse(bulkhead.locked())
            self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

            # 阶段 3：风暴结束后，连续并发发起 4 个正常请求，必须 100% 立即同时拿到全部 4 个槽位并返回 200
            all_four_in = asyncio.Event()
            release_four = asyncio.Event()
            concurrent_after = 0

            async def barrier_v1(_token: str, _body: dict):
                nonlocal concurrent_after
                concurrent_after += 1
                if concurrent_after == 4:
                    all_four_in.set()
                await release_four.wait()
                return 200, COMPLETION_OK

            with mock.patch.object(xhx, 'chat_v1', barrier_v1), \
                    mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 0.2):
                t0 = time.monotonic()
                normal_four = [
                    asyncio.create_task(xhxupstream._v1_call({
                        'model': 'sn-kimi-k3-1-pro',
                        'messages': [{'role': 'user', 'content': f'verify-{i}'}],
                    }))
                    for i in range(4)
                ]
                await asyncio.wait_for(all_four_in.wait(), timeout=0.5)
                acquire_elapsed = time.monotonic() - t0
                self.assertEqual(bulkhead._active, 4)
                release_four.set()
                normal_res = await asyncio.gather(*normal_four)

            self.assertLess(acquire_elapsed, 0.2, '4 个槽位无任何泄漏，4 个正常并发请求必须立即同时获锁')
            self.assertEqual([r[0] for r in normal_res], [200, 200, 200, 200])
            self.assertEqual(bulkhead._active, 0)
            self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:4'), \
                mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', config.XHX_MODEL_QUEUE_TIMEOUT):
            asyncio.run(stress_scenario())

    def test_v128_synth_stream_late_account_pick_and_retry_after_commit_backfills_header(self) -> None:
        # 1) _synth_stream 在 COMMIT_AFTER 提交响应头时尚未选上号（排队阻塞在舱壁中），后续选号后必须回填 x-upstream-account
        slot_entered = asyncio.Event()
        release_slot = asyncio.Event()

        async def controlled_v1(token: str, body: dict):
            tag = body['messages'][0]['content']
            if tag == 'occupy':
                slot_entered.set()
                await release_slot.wait()
                return 200, COMPLETION_OK
            if tag == 'retry-after-commit' and token == self.a1['token']:
                await asyncio.sleep(0.06)
                return 502, {'error': {'message': 'bad gateway'}}
            return 200, COMPLETION_OK

        def _joined_sse_content(raw: bytes) -> str:
            parts: list[str] = []
            for line in raw.decode('utf-8').splitlines():
                if line.startswith('data:') and line[5:].strip() != '[DONE]':
                    obj = json.loads(line[5:].strip())
                    if obj.get('choices'):
                        parts.append(obj['choices'][0].get('delta', {}).get('content') or '')
            return ''.join(parts)

        async def scenario_late_pick_and_retry() -> None:
            # 1a) 舱壁排队越过 COMMIT_AFTER 后才首次选号
            holder = asyncio.create_task(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'occupy'}],
            }))
            await slot_entered.wait()

            resp = await xhxupstream._synth_stream({
                'model': 'sn-kimi-k3-1-pro',
                'stream': True,
                'messages': [{'role': 'user', 'content': 'queued-stream'}],
            })
            # 此时 COMMIT_AFTER (0.02s) 已到，但唯一槽位仍被 holder 占着，_v1_call 尚未执行 pick()
            self.assertIsNone(resp.headers.get(xhxupstream.ACCOUNT_HEADER))

            release_slot.set()
            await holder
            body_bytes = await resp.aread()
            await resp.aclose()

            self.assertEqual(_joined_sse_content(body_bytes), 'hello from v127')
            picked_account = gateway.upstream_account(resp)
            self.assertIn(picked_account, {xhxaccounts.label(self.a1), xhxaccounts.label(self.a2)},
                          '超过 COMMIT_AFTER 后才选上号的合成流也必须把真实账号回填到 resp.headers')

            # 1b) COMMIT_AFTER 前先选了 a1，COMMIT_AFTER 后 a1 报 502 换到 a2 成功 -> 响应头必须同步刷新为最终成功的 a2
            orig_pick = xhxaccounts.pick
            pick_order = [self.a1, self.a2]

            def deterministic_pick(tried, *args, **kwargs):
                for cand in pick_order:
                    if cand['id'] not in tried:
                        xhxaccounts._in_flight[cand['id']] = xhxaccounts._in_flight.get(cand['id'], 0) + 1
                        return cand
                return orig_pick(tried, *args, **kwargs)

            with mock.patch.object(xhxaccounts, 'pick', side_effect=deterministic_pick):
                resp_retry = await xhxupstream._synth_stream({
                    'model': 'sn-kimi-k3-1-pro',
                    'stream': True,
                    'messages': [{'role': 'user', 'content': 'retry-after-commit'}],
                })
                # COMMIT_AFTER (0.02s) 时刚选在 a1 上（chat_v1 需 0.06s 才报 502）
                self.assertEqual(gateway.upstream_account(resp_retry), xhxaccounts.label(self.a1))
                raw_retry = await resp_retry.aread()
                await resp_retry.aclose()
                self.assertEqual(_joined_sse_content(raw_retry), 'hello from v127')
                self.assertEqual(gateway.upstream_account(resp_retry), xhxaccounts.label(self.a2),
                                 'COMMIT_AFTER 后换号重试成功时，x-upstream-account 必须同步更新为最终账号')

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(config, 'XHX_MODEL_QUEUE_TIMEOUT', 2.0), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.03), \
                mock.patch.object(xhx, 'chat_v1', controlled_v1):
            asyncio.run(scenario_late_pick_and_retry())

        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)


class ResponsesAccountAndFastDisconnectTest(_TempEnvTest):
    def setUp(self) -> None:
        super().setUp()
        self.acct = self._add_account('u-resp', '浣熊响应号')
        self.expected_label = xhxaccounts.label(self.acct)
        self.client = TestClient(server_main.app)
        self.api_key = keysvc.create_key('resp-test')['key']

    def test_responses_logs_upstream_account_across_all_three_paths(self) -> None:
        # 1) 非流式 200
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION_OK))):
            r1 = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'hello', 'stream': False},
            )
        self.assertEqual(r1.status_code, 200, r1.text)
        row1 = db.query_one('SELECT status, account FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row1['status'], 200)
        self.assertEqual(row1['account'], self.expected_label)

        # 2) 流式开流前 >=400 错误
        bad_err = {'error': {'message': 'Input token length too long', 'type': 'invalid_request_error'}}
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(400, bad_err))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            r2 = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'hello', 'stream': True},
            )
        self.assertEqual(r2.status_code, 400, r2.text)
        row2 = db.query_one('SELECT status, account FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row2['status'], 400)
        self.assertEqual(row2['account'], self.expected_label)

        # 3) 流式 200 正常完成
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION_OK))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            r3 = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'hello', 'stream': True},
            )
        self.assertEqual(r3.status_code, 200, r3.text)
        row3 = db.query_one('SELECT status, account, completion_tokens FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row3['status'], 200)
        self.assertEqual(row3['account'], self.expected_label)
        self.assertEqual(row3['completion_tokens'], 5)

        # 4) 合成流在 COMMIT_AFTER 之后才结束排队选号 -> /v1/responses 与 /v1/chat/completions 落库仍能 100% 记录真实账号
        real_pick = xhxaccounts.pick

        def delayed_check_pick(*args, **kwargs):
            return real_pick(*args, **kwargs)

        orig_v1_call = xhxupstream._v1_call

        async def delayed_v1_call(body: dict, track: dict | None = None):
            await asyncio.sleep(0.05)  # 故意晚于 COMMIT_AFTER(0.02s) 再进入选号
            return await orig_v1_call(body, track)

        with mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.03), \
                mock.patch.object(xhxupstream, '_v1_call', side_effect=delayed_v1_call), \
                mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION_OK))), \
                mock.patch.object(xhxaccounts, 'pick', side_effect=delayed_check_pick):
            r4 = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'late-pick-resp', 'stream': True},
            )
            self.assertEqual(r4.status_code, 200, r4.text)
            row4 = db.query_one('SELECT status, account FROM request_logs ORDER BY id DESC LIMIT 1')
            self.assertEqual(row4['status'], 200)
            self.assertEqual(row4['account'], self.expected_label)

            r5 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'messages': [{'role': 'user', 'content': 'late-pick-chat'}], 'stream': True},
            )
            self.assertEqual(r5.status_code, 200, r5.text)
            row5 = db.query_one('SELECT status, account FROM request_logs ORDER BY id DESC LIMIT 1')
            self.assertEqual(row5['status'], 200)
            self.assertEqual(row5['account'], self.expected_label)

    def test_responses_client_disconnect_cancels_upstream_under_1_5s_and_records_499(self) -> None:
        # v1.2.10：默认轮询间隔改为可配置 XHX_DISCONNECT_POLL_INTERVAL（默认 5.0s）。这里用配置 patch
        # 回 1.0s（不动 is_disconnected 的语义），继续铉住「间隔 + 少量时间内止损」的 < 1.5s 断言。
        self.assertEqual(config.XHX_DISCONNECT_POLL_INTERVAL, 5.0)
        poll_patch = mock.patch.object(gateway, 'DISCONNECT_POLL_INTERVAL', 1.0)
        poll_patch.start()
        self.addCleanup(poll_patch.stop)
        self.assertEqual(gateway.DISCONNECT_POLL_INTERVAL, 1.0)

        # 场景 A：流式请求在 COMMIT_AFTER(45s) 等待上游响应头期间，客户端断连 -> ~1.0s (<1.5s) 取消并记 499
        cancelled_a = asyncio.Event()
        v1_entered_a: float | None = None
        v1_cancelled_a: float | None = None

        async def hanging_v1_a(_token: str, _body: dict):
            nonlocal v1_entered_a, v1_cancelled_a
            v1_entered_a = time.monotonic()
            try:
                await asyncio.sleep(30.0)
                return 200, COMPLETION_OK
            except asyncio.CancelledError:
                v1_cancelled_a = time.monotonic()
                cancelled_a.set()
                raise

        async def fake_disc_a(req_self) -> bool:
            return v1_entered_a is not None and (time.monotonic() - v1_entered_a) >= 0.05

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 45.0), \
                mock.patch.object(xhx, 'chat_v1', hanging_v1_a), \
                mock.patch.object(Request, 'is_disconnected', fake_disc_a):
            r_a = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'slow', 'stream': True},
            )
        self.assertEqual(r_a.status_code, 499, r_a.text)
        self.assertEqual(r_a.json()['error']['code'], 'client_disconnected')
        self.assertTrue(cancelled_a.is_set(), '上游 chat_v1 协程必须被立即取消')
        assert v1_entered_a is not None and v1_cancelled_a is not None
        cancel_span_a = v1_cancelled_a - v1_entered_a
        self.assertLess(cancel_span_a, 1.5, f'客户端断连必须在 1.5s 内秒级止损，实际耗时 {cancel_span_a:.2f}s')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
        row_a = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row_a['status'], 499)
        self.assertEqual(row_a['error'], 'client disconnected')

        # 场景 B：流式已提交 HTTP 200 头（已过 COMMIT_AFTER），在等待 15s 心跳期间客户端断连（0 token）-> <1.5s 止损并记 499 + account
        cancelled_b = asyncio.Event()
        v1_entered_b: float | None = None
        v1_cancelled_b: float | None = None
        tap_records: list[dict] = []
        orig_capture = tap_svc.capture

        def spy_capture(**kwargs):
            tap_records.append(kwargs)
            return orig_capture(**kwargs)

        async def hanging_v1_b(_token: str, _body: dict):
            nonlocal v1_entered_b, v1_cancelled_b
            v1_entered_b = time.monotonic()
            try:
                await asyncio.sleep(30.0)
                return 200, COMPLETION_OK
            except asyncio.CancelledError:
                v1_cancelled_b = time.monotonic()
                cancelled_b.set()
                raise

        async def fake_disc_b(req_self) -> bool:
            # 120ms 后断连：此时 COMMIT_AFTER(0.03s) 已过、首帧 role 已发出，正处于 15s 心跳静默等待期
            return v1_entered_b is not None and (time.monotonic() - v1_entered_b) >= 0.12

        with mock.patch.object(config, 'XHX_MODEL_CONCURRENCY', 'kimi-k3:1'), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.03), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 15.0), \
                mock.patch.object(xhx, 'chat_v1', hanging_v1_b), \
                mock.patch.object(Request, 'is_disconnected', fake_disc_b), \
                mock.patch.object(responses.tap_svc, 'capture', side_effect=spy_capture):
            r_b = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'slow-stream', 'stream': True},
            )
        self.assertEqual(r_b.status_code, 200)
        self.assertTrue(cancelled_b.is_set(), '流式静默期断连必须一路向下取消 _synth_stream 内的 _v1_call 任务')
        assert v1_entered_b is not None and v1_cancelled_b is not None
        cancel_span_b = v1_cancelled_b - v1_entered_b
        self.assertLess(cancel_span_b, 1.5, f'流式静默等待期断连必须在 1.5s 内止损，不能傻等 15s 心跳，实际耗时 {cancel_span_b:.2f}s')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
        row_b = db.query_one(
            'SELECT status, error, account, prompt_tokens, completion_tokens '
            'FROM request_logs ORDER BY id DESC LIMIT 1'
        )
        self.assertEqual(row_b['status'], 499, '未产出任何真实 token 即断连的流式请求必须记 499 而非假 200')
        self.assertEqual(row_b['error'], 'client disconnected')
        self.assertEqual(row_b['account'], self.expected_label)
        self.assertEqual((row_b['prompt_tokens'], row_b['completion_tokens']), (0, 0))
        self.assertEqual(tap_records[-1]['status'], 499)

    def test_nonstream_and_gateway_chat_disconnect_cancels_and_records_499(self) -> None:
        cancelled = 0

        async def hanging_v1(_token: str, _body: dict):
            nonlocal cancelled
            try:
                await asyncio.sleep(30.0)
                return 200, COMPLETION_OK
            except asyncio.CancelledError:
                cancelled += 1
                raise

        async def immediate_disc(req_self) -> bool:
            return True

        with mock.patch.object(gateway, 'DISCONNECT_POLL_INTERVAL', 0.05), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.01), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 15.0), \
                mock.patch.object(xhx, 'chat_v1', hanging_v1), \
                mock.patch.object(Request, 'is_disconnected', immediate_disc):
            # 1) /v1/responses 非流式断连 -> 499
            r1 = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'input': 'hi', 'stream': False},
            )
            self.assertEqual(r1.status_code, 499)

            # 2) /v1/chat/completions 非流式断连 -> 499
            r2 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
            )
            self.assertEqual(r2.status_code, 499)

            # 3) /v1/chat/completions 流式静默期断连（0 token）-> 日志记 499
            r3 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.api_key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True},
            )
            self.assertEqual(r3.status_code, 200)

        self.assertEqual(cancelled, 3)
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
        rows = db.query('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 3')
        self.assertEqual([(r['status'], r['error']) for r in rows], [
            (499, 'client disconnected'),
            (499, 'client disconnected'),
            (499, 'client disconnected'),
        ])


class UnknownV1PostWithSpaFallbackTest(unittest.TestCase):
    def test_unknown_post_v1_returns_404_even_with_spa_catchall_while_wrong_method_keeps_405(self) -> None:
        # 构造带真实网关路由 + SPA GET /{full_path:path} 静态兜底路由的应用实例，100% 还原生产前端托管环境
        test_app = FastAPI()
        test_app.add_exception_handler(StarletteHTTPException, server_main._json_http_error)
        test_app.include_router(gateway.router)
        test_app.include_router(responses.router)

        @test_app.get('/{full_path:path}', include_in_schema=False)
        def spa(full_path: str):
            if full_path.startswith(('v1/', 'v2/')):
                return JSONResponse(
                    {'error': {'message': f'未知的接口路径 /{full_path}',
                               'type': 'invalid_request_error',
                               'code': 'not_found'}},
                    status_code=404,
                )
            return JSONResponse({'page': full_path})

        c = TestClient(test_app)

        # 1) 未知 POST /v1/embeddings、/v1/completions 撞上 SPA GET 兜底时必须回 404 not_found（绝不误报 405）
        for unknown_path in ('/v1/embeddings', '/v1/completions', '/v2/embeddings'):
            r = c.post(unknown_path, json={'input': 'hi'})
            self.assertEqual(r.status_code, 404, f'{unknown_path} 不应误报 405：{r.text}')
            err = r.json()['error']
            self.assertEqual(err['code'], 'not_found')
            self.assertEqual(err['type'], 'invalid_request_error')
            self.assertEqual(err['message'], f'未知的接口路径 {unknown_path}')

        # 2) 小写 allow: GET, HEAD 头部大小写不敏感同样回 404
        scope = {
            'type': 'http',
            'method': 'POST',
            'path': '/v1/embeddings',
            'raw_path': b'/v1/embeddings',
            'query_string': b'',
            'headers': [],
            'app': test_app,
        }
        direct_resp = asyncio.run(
            server_main._json_http_error(
                Request(scope),
                StarletteHTTPException(status_code=405, detail='Method Not Allowed',
                                       headers={'allow': 'get, head'}),
            )
        )
        self.assertEqual(direct_resp.status_code, 404)
        self.assertEqual(json.loads(direct_resp.body)['error']['code'], 'not_found')

        # 3) 真实存在但方法不对的网关路径（DELETE /v1/chat/completions、PUT /v1/models）仍回 405 method_not_allowed
        r_del = c.delete('/v1/chat/completions')
        self.assertEqual(r_del.status_code, 405, r_del.text)
        self.assertEqual(r_del.json()['error']['code'], 'method_not_allowed')

        r_put = c.put('/v1/models')
        self.assertEqual(r_put.status_code, 405, r_put.text)
        self.assertEqual(r_put.json()['error']['code'], 'method_not_allowed')


if __name__ == '__main__':
    unittest.main()
