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
        self.assertEqual(config.APP_VERSION, '1.2.7')
        self.assertEqual(
            config.XHX_USER_AGENT,
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        )
        self.assertNotIn('xhx-manager', config.XHX_USER_AGENT)
        self.assertEqual(xhx.headers('tok')['user-agent'], config.XHX_USER_AGENT)
        self.assertEqual(config.XHX_V2_MAX_IN_FLIGHT, 1)
        self.assertEqual(config.XHX_MODEL_CONCURRENCY, '')
        self.assertEqual(config.XHX_MODEL_QUEUE_TIMEOUT, 120)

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

    def test_responses_client_disconnect_cancels_upstream_under_1_5s_and_records_499(self) -> None:
        # 使用真实默认 DISCONNECT_POLL_INTERVAL = 1.0s，验证 < 1.5s 秒级止损（不修改轮询间隔常量！）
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
