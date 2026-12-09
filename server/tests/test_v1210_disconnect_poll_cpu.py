"""v1.2.10 断连轮询降耗补丁回归单测。

线上现象（v1.2.9，~700 并发流、单 uvicorn 进程）：主线程 49% CPU 耗在
`is_client_disconnected → Request.is_disconnected → BaseHTTPMiddleware.receive_or_disconnect`，
每次调用都新建 anyio TaskGroup + 2 个任务 + CancelScope；来源是
`DisconnectAwareByteReader` 的逐 chunk 检查与 1s 空闲轮询。

本文件钉住：
1. 中间件栈里不再有任何 `BaseHTTPMiddleware`（含 `@app.middleware('http')`），注册顺序不变；
   走真实中间件栈调 `request.is_disconnected()` 不再新建 TaskGroup。
2. 改写后的纯 ASGI 中间件行为与改写前一致：缓存头 / 安全头（setdefault 语义）/
   会话续期 Set-Cookie / `/api/*` Content-Length 413 / 数据面 CORS 预检与实际请求头。
3. `DisconnectAwareByteReader` 持续出 chunk 时 `is_disconnected` 调用为 0，静默超过间隔才轮询；
   断连仍能被发现并回收上游连接（真 TCP 慢流）。
4. `XHX_DISCONNECT_POLL_INTERVAL` 默认 5.0s，可配置；await_with_disconnect 同样使用它。
5. 真实 ASGI 驱动（不 mock is_disconnected）：流式靠 Starlette listen_for_disconnect 秒级止损记 499，
   非流式靠轮询在「间隔 + 少量时间」内止损记 499，上游任务被取消、账号在途归零。
6. 性能护栏：N 个并发流 1 秒内的 `is_disconnected` 调用次数有硬上界。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import anyio  # noqa: E402
import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, PlainTextResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from server import config, db, keysvc, main as server_main, security  # noqa: E402
from server.routers import gateway  # noqa: E402
from server.services import gatewaycors, xhx, xhxaccounts, xhxupstream  # noqa: E402
from server.tests.test_v127_bulkhead_disconnect import COMPLETION_OK, _TempEnvTest  # noqa: E402
from server.tests.test_v129_anyio_pool_leak import (  # noqa: E402
    _SlowUpstreamTcpServer,
    _active_connections,
)

_EXPECTED_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; font-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


# ── 1. 中间件栈形态 ────────────────────────────────────────────────


class MiddlewareStackIsPureAsgiTest(unittest.TestCase):
    def test_no_base_http_middleware_and_order_unchanged(self) -> None:
        stack = server_main.app.user_middleware
        for m in stack:
            self.assertFalse(
                isinstance(m.cls, type) and issubclass(m.cls, BaseHTTPMiddleware),
                f'{m.cls!r} 是 BaseHTTPMiddleware：会让每次 receive() 新建 anyio TaskGroup',
            )
        names = [m.cls.__name__ for m in stack]
        # 外 → 内，与 v1.2.9 的注册顺序一一对应（cache_headers → SecurityHeaders，
        # limit_api_body → ApiContentLengthLimit），可选层按配置出现。
        expected = ['SecurityHeadersMiddleware']
        if config.GZIP_ENABLED:
            expected.append('StaticGzipMiddleware')
        expected += ['ApiBodyLimitMiddleware', 'GatewayInFlightMiddleware',
                     'ApiContentLengthLimitMiddleware', 'GatewayCorsMiddleware']
        if config.CORS_ORIGINS:
            expected.append('CORSMiddleware')
        if config.BASE_PATH:
            expected.insert(0, 'StripBasePathMiddleware')
        self.assertEqual(names, expected)

    def test_is_disconnected_through_real_stack_creates_no_task_group(self) -> None:
        """走与主应用相同的中间件栈调 200 次 is_disconnected：TaskGroup 新建次数必须为 0。"""
        probe_calls = 200
        counts: dict[str, int] = {}

        def build(extra_base_http: bool) -> FastAPI:
            app = FastAPI()
            app.user_middleware = list(server_main.app.user_middleware)
            if extra_base_http:
                async def passthrough(request, call_next):
                    return await call_next(request)
                app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)

            real_ctg = anyio.create_task_group

            @app.post('/v1/_disc_probe')
            async def probe(request: Request):
                await request.body()
                n = 0

                def counting():
                    nonlocal n
                    n += 1
                    return real_ctg()

                with mock.patch.object(anyio, 'create_task_group', counting):
                    for _ in range(probe_calls):
                        self.assertFalse(await request.is_disconnected())
                counts['n'] = n
                return JSONResponse({'ok': True})
            return app

        with mock.patch.object(gatewaycors, 'settings',
                               return_value={'enabled': False, 'origins': [], 'max_age': 600}):
            r = TestClient(build(False)).post('/v1/_disc_probe', json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(counts['n'], 0, '纯 ASGI 栈下 is_disconnected 不应新建任何 TaskGroup')

            # 对照组：多套一层 BaseHTTPMiddleware 就会每次调用新建一个 TaskGroup（护栏有效性自证）
            r = TestClient(build(True)).post('/v1/_disc_probe', json={})
            self.assertEqual(r.status_code, 200)
            self.assertGreaterEqual(counts['n'], probe_calls)


# ── 2. 纯 ASGI 改写后的行为一致性 ───────────────────────────────────


def _mini_app() -> FastAPI:
    """只挂 SecurityHeaders 的最小应用：钉 setdefault / 覆盖写 / 非 http 透传语义。"""
    app = FastAPI()

    @app.get('/api/custom-frame')
    async def custom_frame():
        return PlainTextResponse('x', headers={
            'X-Frame-Options': 'SAMEORIGIN',
            'Cache-Control': 'public, max-age=60',
            'Content-Security-Policy': "default-src 'none'",
        })

    @app.get('/plain')
    async def plain():
        return PlainTextResponse('x')

    @app.get('/icons/a.png')
    async def png():
        return PlainTextResponse('x')

    @app.get('/favicon/b')
    async def fav():
        return PlainTextResponse('x')

    @app.get('/_next/static/c.js')
    async def static_js():
        return PlainTextResponse('x')

    @app.get('/v2/x')
    async def v2():
        return PlainTextResponse('x')

    @app.get('/healthz')
    async def hz():
        return PlainTextResponse('x')

    app.add_middleware(server_main.SecurityHeadersMiddleware)
    return app


class SecurityHeadersParityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.c = TestClient(_mini_app())

    def _assert_security_defaults(self, r) -> None:
        self.assertEqual(r.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(r.headers['x-frame-options'], 'DENY')
        self.assertEqual(r.headers['referrer-policy'], 'no-referrer')
        self.assertEqual(r.headers['permissions-policy'], 'geolocation=(), microphone=(), camera=()')
        self.assertEqual(r.headers['content-security-policy'], _EXPECTED_CSP)

    def test_cache_policy_by_path(self) -> None:
        cases = {
            '/_next/static/c.js': ('public, max-age=31536000, immutable', None),
            '/v2/x': ('no-store, no-cache, must-revalidate', 'no-cache'),
            '/healthz': ('no-store, no-cache, must-revalidate', 'no-cache'),
            '/icons/a.png': ('public, max-age=86400', None),
            '/favicon/b': ('public, max-age=86400', None),
            '/plain': ('no-cache', None),
        }
        for path, (cc, pragma) in cases.items():
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(r.headers.get_list('cache-control'), [cc], path)
            self.assertEqual(r.headers.get('pragma'), pragma, path)
            self._assert_security_defaults(r)

    def test_cache_control_overwritten_but_security_headers_setdefault(self) -> None:
        r = self.c.get('/api/custom-frame')
        # Cache-Control：与改写前一样**覆盖**下游值（只保留一条）
        self.assertEqual(r.headers.get_list('cache-control'), ['no-store, no-cache, must-revalidate'])
        self.assertEqual(r.headers['pragma'], 'no-cache')
        # 安全头：下游已写的保留（setdefault），没写的补上
        self.assertEqual(r.headers.get_list('x-frame-options'), ['SAMEORIGIN'])
        self.assertEqual(r.headers.get_list('content-security-policy'), ["default-src 'none'"])
        self.assertEqual(r.headers['x-content-type-options'], 'nosniff')

    def test_non_http_scope_passthrough(self) -> None:
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope['type'])

        mw = server_main.SecurityHeadersMiddleware(inner)
        asyncio.run(mw({'type': 'lifespan'}, None, None))
        self.assertEqual(seen, ['lifespan'])


class MainAppMiddlewareBehaviourTest(_TempEnvTest):
    def setUp(self) -> None:
        super().setUp()
        self.c = TestClient(server_main.app)

    def test_api_and_v1_headers_on_real_app(self) -> None:
        r = self.c.get('/api/status')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')
        self.assertEqual(r.headers['pragma'], 'no-cache')
        self.assertEqual(r.headers['content-security-policy'], _EXPECTED_CSP)
        # 管理面小 JSON 不该被压缩（纯 ASGI 后 GZip 的 minimum_size 恢复生效）
        r = self.c.get('/api/status', headers={'Accept-Encoding': 'gzip'})
        self.assertNotIn('content-encoding', r.headers)

        r = self.c.post('/v1/embeddings', json={})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')
        self.assertEqual(r.headers['x-frame-options'], 'DENY')

    def test_api_content_length_limit_413_only_on_api(self) -> None:
        big = str(server_main.MAX_API_BODY_BYTES + 1)
        r = self.c.post('/api/login', content=b'{}', headers={'content-length': big,
                                                              'content-type': 'application/json'})
        self.assertEqual(r.status_code, 413)
        self.assertIn('16 MB', r.json()['detail'])
        # 413 也带安全头 / 缓存头（与改写前一样位于 SecurityHeaders 之内）
        self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')
        self.assertEqual(r.headers['x-content-type-options'], 'nosniff')

        # 非法 Content-Length 按 0 处理，交给后续层（不 413）
        mw_hits = []

        async def inner(scope, receive, send):
            mw_hits.append(scope['path'])

        mw = server_main.ApiContentLengthLimitMiddleware(inner)
        asyncio.run(mw({'type': 'http', 'path': '/api/x', 'headers': [(b'content-length', b'abc')]},
                       None, None))
        asyncio.run(mw({'type': 'http', 'path': '/v1/x', 'headers': [(b'content-length', big.encode())]},
                       None, None))
        self.assertEqual(mw_hits, ['/api/x', '/v1/x'])

        # 上限常量每请求现读（可 patch），与原 `@app.middleware` 版本一致
        with mock.patch.object(server_main, 'MAX_API_BODY_BYTES', 10):
            r = self.c.post('/api/login', content=b'{"username":"a","password":"b"}',
                            headers={'content-type': 'application/json'})
        self.assertEqual(r.status_code, 413)

    def test_session_renewal_sets_cookie_with_same_attributes(self) -> None:
        r = self.c.post('/api/login', json={'username': 'admin', 'password': 'pw'})
        self.assertEqual(r.status_code, 200, r.text)
        with mock.patch.object(security, 'needs_renewal', return_value=True):
            r = self.c.get('/api/me')
        self.assertEqual(r.status_code, 200)
        cookies = r.headers.get_list('set-cookie')
        self.assertEqual(len(cookies), 1, cookies)
        ck = cookies[0]
        self.assertTrue(ck.startswith(config.COOKIE_NAME + '='), ck)
        for attr in ('HttpOnly', f'Max-Age={config.SESSION_DAYS * 86400}', 'Path=/', 'SameSite=lax'):
            self.assertIn(attr, ck)
        self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')

        # 不需要续期时不写 cookie
        with mock.patch.object(security, 'needs_renewal', return_value=False):
            r = self.c.get('/api/me')
        self.assertEqual(r.headers.get_list('set-cookie'), [])

        # 续期失败不能让请求失败
        with mock.patch.object(security, 'needs_renewal', return_value=True), \
                mock.patch.object(security, 'issue_token', side_effect=RuntimeError('boom')):
            r = self.c.get('/api/me')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get_list('set-cookie'), [])

    def test_gateway_cors_preflight_and_actual_through_full_stack(self) -> None:
        cfg = {'enabled': True, 'origins': ['https://a.example'], 'max_age': 600}
        with mock.patch.object(gatewaycors, 'settings', return_value=cfg):
            r = self.c.options('/v1/chat/completions', headers={
                'origin': 'https://a.example', 'access-control-request-method': 'POST',
                'access-control-request-headers': 'authorization,content-type,openai-beta,x-evil'})
            self.assertEqual(r.status_code, 204)
            self.assertEqual(r.headers['access-control-allow-origin'], 'https://a.example')
            self.assertEqual(r.headers['access-control-allow-methods'], 'GET,POST,OPTIONS')
            self.assertEqual(r.headers['access-control-allow-headers'],
                             'authorization,content-type,openai-beta')
            self.assertEqual(r.headers['access-control-max-age'], '600')
            self.assertEqual(r.headers['vary'], 'Origin')
            self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')
            self.assertEqual(r.headers['x-frame-options'], 'DENY')

            r = self.c.options('/v1/chat/completions', headers={
                'origin': 'https://evil.example', 'access-control-request-method': 'POST'})
            self.assertEqual(r.status_code, 403)
            self.assertEqual(r.json()['error']['code'], 'origin_not_allowed')
            self.assertNotIn('access-control-allow-origin', r.headers)

            r = self.c.get('/v1/models', headers={'origin': 'https://a.example'})
            self.assertEqual(r.headers.get_list('access-control-allow-origin'), ['https://a.example'])
            self.assertEqual(r.headers['access-control-expose-headers'], 'x-trace-id,x-request-id')
            self.assertIn('Origin', r.headers['vary'])
            self.assertEqual(r.headers['cache-control'], 'no-store, no-cache, must-revalidate')


# ── 3. DisconnectAwareByteReader / await_with_disconnect 轮询口径 ───────


class _CountingRequest:
    def __init__(self, disconnected_after: float | None = None) -> None:
        self.calls = 0
        self._t0 = time.monotonic()
        self._after = disconnected_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self._after is not None and time.monotonic() - self._t0 >= self._after


class _FakeResp:
    def __init__(self, chunks: int, gap: float, first_gap: float | None = None) -> None:
        self.chunks = chunks
        self.gap = gap
        self.first_gap = gap if first_gap is None else first_gap
        self.closed = False

    def aiter_bytes(self):
        outer = self

        async def gen():
            try:
                for i in range(outer.chunks):
                    await asyncio.sleep(outer.first_gap if i == 0 else outer.gap)
                    yield f'data: {i}\n\n'.encode()
            finally:
                outer.closed = True
        return gen()


class DisconnectPollIntervalConfigTest(unittest.TestCase):
    def test_default_and_env_override(self) -> None:
        if not os.environ.get('XHX_DISCONNECT_POLL_INTERVAL'):
            self.assertEqual(config.XHX_DISCONNECT_POLL_INTERVAL, 5.0)
        self.assertEqual(gateway.DISCONNECT_POLL_INTERVAL, config.XHX_DISCONNECT_POLL_INTERVAL)
        with mock.patch.dict(os.environ, {'XHX_DISCONNECT_POLL_INTERVAL': '2.5'}):
            self.assertEqual(config._env_float('XHX_DISCONNECT_POLL_INTERVAL', 5.0), 2.5)
        with mock.patch.dict(os.environ, {'XHX_DISCONNECT_POLL_INTERVAL': 'abc'}):
            self.assertEqual(config._env_float('XHX_DISCONNECT_POLL_INTERVAL', 5.0), 5.0)
        with mock.patch.dict(os.environ, {'XHX_DISCONNECT_POLL_INTERVAL': ''}):
            self.assertEqual(config._env_float('XHX_DISCONNECT_POLL_INTERVAL', 5.0), 5.0)

    def test_reader_and_await_pick_up_patched_module_interval(self) -> None:
        with mock.patch.object(gateway, 'DISCONNECT_POLL_INTERVAL', 0.37):
            reader = gateway.DisconnectAwareByteReader(_FakeResp(0, 0), _CountingRequest())
            self.assertEqual(reader._poll, 0.37)
        reader = gateway.DisconnectAwareByteReader(_FakeResp(0, 0), _CountingRequest())
        self.assertEqual(reader._poll, config.XHX_DISCONNECT_POLL_INTERVAL)


class DisconnectAwareByteReaderPollingTest(unittest.TestCase):
    def test_flowing_chunks_never_call_is_disconnected(self) -> None:
        async def scenario() -> tuple[int, int, bool]:
            req = _CountingRequest()
            resp = _FakeResp(chunks=40, gap=0.005)
            reader = gateway.DisconnectAwareByteReader(resp, req, interval=0.2)
            got = 0
            async for _ in reader:
                got += 1
            await reader.aclose()
            return got, req.calls, reader.client_disconnected

        got, calls, disc = asyncio.run(scenario())
        self.assertEqual(got, 40)
        self.assertEqual(calls, 0, '持续出 chunk 时不应调用 is_disconnected（v1.2.10 去掉逐块检查）')
        self.assertFalse(disc)

    def test_idle_longer_than_interval_polls(self) -> None:
        async def scenario() -> tuple[int, int]:
            req = _CountingRequest()
            # 首块等 0.55s（静默期），之后快速出完
            resp = _FakeResp(chunks=5, gap=0.002, first_gap=0.55)
            reader = gateway.DisconnectAwareByteReader(resp, req, interval=0.2)
            got = 0
            async for _ in reader:
                got += 1
            return got, req.calls

        got, calls = asyncio.run(scenario())
        self.assertEqual(got, 5)
        # 0.55s 静默 / 0.2s 间隔 → 2 次轮询（容忍调度抖动 1~3 次）；出块阶段 0 次
        self.assertGreaterEqual(calls, 1)
        self.assertLessEqual(calls, 3)

    def test_disconnect_during_idle_stops_and_closes_upstream(self) -> None:
        async def scenario():
            req = _CountingRequest(disconnected_after=0.1)
            resp = _FakeResp(chunks=3, gap=10.0, first_gap=0.0)
            reader = gateway.DisconnectAwareByteReader(resp, req, interval=0.15)
            t0 = time.monotonic()
            got = [c async for c in reader]
            return got, reader.client_disconnected, resp.closed, time.monotonic() - t0

        got, disc, closed, elapsed = asyncio.run(scenario())
        self.assertEqual(len(got), 1)
        self.assertTrue(disc)
        self.assertTrue(closed, '断连后必须关闭上游迭代器')
        self.assertLess(elapsed, 1.0)

    def test_await_with_disconnect_polls_only_after_interval(self) -> None:
        async def fast():
            await asyncio.sleep(0.05)
            return 'ok'

        async def scenario():
            req = _CountingRequest()
            res = await gateway.await_with_disconnect(fast(), req, interval=0.3)
            req2 = _CountingRequest(disconnected_after=0.0)
            cancelled = asyncio.Event()

            async def hang():
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            t0 = time.monotonic()
            with self.assertRaises(gateway.ClientDisconnectedError):
                await gateway.await_with_disconnect(hang(), req2, interval=0.1)
            return res, req.calls, req2.calls, cancelled.is_set(), time.monotonic() - t0

        res, calls_fast, calls_hang, cancelled, elapsed = asyncio.run(scenario())
        self.assertEqual(res, 'ok')
        self.assertEqual(calls_fast, 0, '上游在间隔内返回时一次都不轮询')
        self.assertEqual(calls_hang, 1)
        self.assertTrue(cancelled)
        self.assertLess(elapsed, 1.0)


class RealTcpDisconnectRecycleTest(unittest.TestCase):
    def test_reader_on_real_tcp_slow_stream_recycles_connection_on_disconnect(self) -> None:
        async def scenario() -> None:
            srv = _SlowUpstreamTcpServer()
            await srv.start()
            client = httpx.AsyncClient(
                trust_env=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                timeout=httpx.Timeout(5.0, connect=2.0, write=5.0, pool=0.5),
            )
            try:
                for round_idx in range(3):
                    resp = await client.send(client.build_request(
                        'POST', f'http://127.0.0.1:{srv.port}/slow-v2?r={round_idx}', json={}),
                        stream=True)
                    req = _CountingRequest()
                    reader = gateway.DisconnectAwareByteReader(resp, req, interval=0.1)
                    chunks = []
                    try:
                        async for chunk in reader:
                            chunks.append(chunk)
                            # 第一块到手 → 客户端断开（下一次静默轮询发现）
                            req._after = 0.0
                    finally:
                        with config.shield_cancel():
                            try:
                                await reader.aclose()
                            finally:
                                await resp.aclose()
                    self.assertTrue(any(b'chunk-1' in c for c in chunks))
                    self.assertTrue(reader.client_disconnected)
                    self.assertEqual(req.calls, 1, '出块阶段不轮询，静默期第一次轮询即发现断连')
                    self.assertEqual(_active_connections(client), [])
                ok = await client.get(f'http://127.0.0.1:{srv.port}/ok-json')
                self.assertEqual(ok.status_code, 200)
            finally:
                await client.aclose()
                await srv.close()

        asyncio.run(scenario())


# ── 5. 真实 ASGI 驱动：断连止损与 499 记账（不 mock is_disconnected）────────


class _AsgiDriver:
    """直接以 ASGI 调用主应用：可在任意时刻让 receive() 返回 http.disconnect。

    receive 的语义模仿 uvicorn：body 发完后阻塞到断连；被取消（is_disconnected
    用已取消的 CancelScope 调它）时立即返回、不消费消息。
    """

    def __init__(self, path: str, body: dict, api_key: str) -> None:
        self.raw = json.dumps(body).encode()
        self.scope = {
            'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
            'path': path, 'raw_path': path.encode(), 'query_string': b'', 'root_path': '',
            'headers': [
                (b'host', b'testserver'), (b'content-type', b'application/json'),
                (b'authorization', f'Bearer {api_key}'.encode()),
                (b'content-length', str(len(self.raw)).encode()),
            ],
            'client': ('127.0.0.1', 50000), 'server': ('testserver', 80), 'state': {},
        }
        self.disconnect = asyncio.Event()
        self.started = asyncio.Event()
        self.messages: list[dict] = []
        self._body_sent = False

    async def receive(self) -> dict:
        if not self._body_sent:
            self._body_sent = True
            return {'type': 'http.request', 'body': self.raw, 'more_body': False}
        await self.disconnect.wait()
        return {'type': 'http.disconnect'}

    async def send(self, message: dict) -> None:
        self.messages.append(message)
        if message['type'] == 'http.response.start':
            self.started.set()

    @property
    def status(self) -> int | None:
        for m in self.messages:
            if m['type'] == 'http.response.start':
                return m['status']
        return None


class RealAsgiDisconnect499Test(_TempEnvTest):
    def setUp(self) -> None:
        super().setUp()
        self._add_account('u-v1210', '浣熊降耗号')
        self.api_key = keysvc.create_key('v1210')['key']

    def _run(self, path: str, body: dict, *, disconnect_at: str | float):
        events: dict[str, float] = {}

        async def hanging_v1(_token: str, _body: dict):
            events['entered'] = time.monotonic()
            try:
                await asyncio.sleep(30.0)
                return 200, COMPLETION_OK
            except asyncio.CancelledError:
                events['cancelled'] = time.monotonic()
                raise

        disc_calls = 0
        real_is_disc = Request.is_disconnected

        async def counting_is_disc(req_self):
            nonlocal disc_calls
            disc_calls += 1
            return await real_is_disc(req_self)

        async def scenario():
            drv = _AsgiDriver(path, body, self.api_key)
            task = asyncio.ensure_future(server_main.app(drv.scope, drv.receive, drv.send))
            if disconnect_at == 'after_start':
                await asyncio.wait_for(drv.started.wait(), 5)
                await asyncio.sleep(0.1)
            else:
                await asyncio.sleep(float(disconnect_at))
            events['disconnect'] = time.monotonic()
            drv.disconnect.set()
            await asyncio.wait_for(task, 5)
            events['done'] = time.monotonic()
            return drv

        with mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 15.0), \
                mock.patch.object(xhx, 'chat_v1', hanging_v1), \
                mock.patch.object(Request, 'is_disconnected', counting_is_disc):
            drv = asyncio.run(scenario())
        return drv, events, disc_calls

    def test_stream_disconnect_detected_by_listen_for_disconnect_without_polling(self) -> None:
        # 默认间隔 5.0s 不动：流式阶段靠 Starlette listen_for_disconnect 秒级止损
        self.assertEqual(gateway.DISCONNECT_POLL_INTERVAL, config.XHX_DISCONNECT_POLL_INTERVAL)
        for path, body in (
            ('/v1/chat/completions', {'model': 'sn-kimi-k3-1-pro', 'stream': True,
                                      'messages': [{'role': 'user', 'content': 'hi'}]}),
            ('/v1/responses', {'model': 'sn-kimi-k3-1-pro', 'stream': True, 'input': 'hi'}),
        ):
            with self.subTest(path=path):
                drv, ev, disc_calls = self._run(path, body, disconnect_at='after_start')
                self.assertEqual(drv.status, 200)
                self.assertIn('cancelled', ev, '断连后上游 chat_v1 必须被取消')
                self.assertLess(ev['cancelled'] - ev['disconnect'], 1.0,
                                '流式断连必须远早于 5s 轮询间隔被发现')
                self.assertEqual(disc_calls, 0, '流式出块/短静默阶段不应触发任何 is_disconnected 轮询')
                self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
                row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertEqual((row['status'], row['error']), (499, 'client disconnected'))

    def test_nonstream_disconnect_detected_within_interval_and_records_499(self) -> None:
        for path, body in (
            ('/v1/chat/completions', {'model': 'sn-kimi-k3-1-pro', 'stream': False,
                                      'messages': [{'role': 'user', 'content': 'hi'}]}),
            ('/v1/responses', {'model': 'sn-kimi-k3-1-pro', 'stream': False, 'input': 'hi'}),
        ):
            with self.subTest(path=path), mock.patch.object(gateway, 'DISCONNECT_POLL_INTERVAL', 0.25):
                drv, ev, disc_calls = self._run(path, body, disconnect_at=0.1)
                self.assertEqual(drv.status, 499)
                self.assertIn('cancelled', ev)
                # 真实 Request.is_disconnected（纯 ASGI）在「间隔 + 少量时间」内发现断连
                self.assertLess(ev['cancelled'] - ev['disconnect'], 0.25 + 0.5)
                self.assertGreaterEqual(disc_calls, 1)
                self.assertLessEqual(disc_calls, 3)
                self.assertEqual(xhxaccounts.summary()['in_flight'], 0)
                row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertEqual((row['status'], row['error']), (499, 'client disconnected'))


# ── 6. 性能护栏 ──────────────────────────────────────────────────────


class DisconnectPollPerfGuardTest(unittest.TestCase):
    N = 100

    def _run_streams(self, *, gap: float, first_gap: float, chunks: int, interval: float | None) -> int:
        async def scenario() -> int:
            reqs = [_CountingRequest() for _ in range(self.N)]

            async def one(req: _CountingRequest) -> None:
                reader = gateway.DisconnectAwareByteReader(
                    _FakeResp(chunks=chunks, gap=gap, first_gap=first_gap), req, interval=interval)
                async for _ in reader:
                    pass
                await reader.aclose()

            await asyncio.gather(*(one(r) for r in reqs))
            return sum(r.calls for r in reqs)
        return asyncio.run(scenario())

    def test_flowing_streams_one_second_zero_polls(self) -> None:
        # 100 条流 × 每 10ms 一块 × 1s：v1.2.9 逐块检查会调用 ~10000 次，现在必须为 0
        calls = self._run_streams(gap=0.01, first_gap=0.01, chunks=100, interval=None)
        self.assertEqual(calls, 0)

    def test_idle_streams_poll_upper_bound(self) -> None:
        # 100 条流静默 1.2s：默认 5s 间隔下 0 次；按 v1.2.9 的 1s 间隔是 100 次
        calls_default = self._run_streams(gap=0.0, first_gap=1.2, chunks=1, interval=None)
        self.assertEqual(calls_default, 0)
        calls_1s = self._run_streams(gap=0.0, first_gap=1.2, chunks=1, interval=1.0)
        self.assertLessEqual(calls_1s, self.N * 2)
        self.assertGreater(calls_1s, calls_default)


if __name__ == '__main__':
    unittest.main()
