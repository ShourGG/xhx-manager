"""v1.2.9 连接池根治补丁硬核回归单测：
1. 真实本地 TCP Server + 受限 httpx.AsyncClient(max_connections=4) + anyio.create_task_group()：
   分别对 DisconnectAwareByteReader + _wrap_v2_sse（v2 原生流）与
   DisconnectAwareByteReader + _synth_stream（v1 合成流提交后在途取消）
   连续执行 20 轮并发流中途 tg.cancel_scope.cancel()，断言：
   - pool._connections 中 ACTIVE 连接数始终为 0；
   - 0 次 PoolTimeout、0 次 `aclose(): asynchronous generator is already running` 未捕获异常；
   - 账号 _in_flight 归零，且第 21 个正常请求立即返回 HTTP 200。
2. GuardedStreamingResponse 在流式生成器尚未被首次迭代即遭遇客户端断连时，仍 100% 关闭底层响应。
3. _chat_timeout().pool == 15.0，且 _v1_call / _v2_stream 遇到 httpx.PoolTimeout 时只尝试 1 次立即返回 502。
4. config.reap_orphan_pool_connections 自愈保险丝可精准回收孤儿 ACTIVE 连接并恢复连接池可用性。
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

import anyio  # noqa: E402
import httpx  # noqa: E402

from server import config, db, security  # noqa: E402
from server.routers import gateway  # noqa: E402
from server.services import xhx, xhxaccounts, xhxupstream  # noqa: E402


def _jwt(sub: str = 'pu-v129', exp: int | None = None) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or int(time.time()) + 30 * 86400})}.sig"


def _active_connections(client: httpx.AsyncClient) -> list[str]:
    pool = client._transport._pool  # type: ignore[attr-defined]
    out: list[str] = []
    for conn in list(pool._connections):
        info = conn.info()
        if not conn.is_idle() and not conn.is_closed():
            out.append(info)
    return out


class _NeverDisconnectedRequest:
    async def is_disconnected(self) -> bool:
        return False


class _SlowUpstreamTcpServer:
    """真实本地 TCP HTTP/1.1 服务端：支持慢流式 chunked SSE、慢非流式挂起与正常快速 200 JSON/SSE。"""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, '127.0.0.1', 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for w in list(self._writers):
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            header_block = await reader.readuntil(b'\r\n\r\n')
            lines = header_block.decode('latin-1', errors='replace').split('\r\n')
            req_line = lines[0] if lines else 'GET / HTTP/1.1'
            parts = req_line.split(' ')
            path = parts[1] if len(parts) >= 2 else '/'
            content_len = 0
            for ln in lines[1:]:
                if ln.lower().startswith('content-length:'):
                    try:
                        content_len = int(ln.split(':', 1)[1].strip())
                    except ValueError:
                        content_len = 0
            if content_len > 0:
                await reader.readexactly(content_len)

            if path.startswith('/slow-v2'):
                writer.write(
                    b'HTTP/1.1 200 OK\r\n'
                    b'Content-Type: text/event-stream; charset=utf-8\r\n'
                    b'Transfer-Encoding: chunked\r\n'
                    b'Connection: keep-alive\r\n\r\n'
                )
                await writer.drain()
                first_sse = b'data: {"choices":[{"index":0,"delta":{"content":"chunk-1"},"finish_reason":null}]}\n\n'
                writer.write(f'{len(first_sse):x}\r\n'.encode('ascii') + first_sse + b'\r\n')
                await writer.drain()
                # 保持在途慢流直到客户端取消断连
                await asyncio.sleep(30.0)
            elif path.startswith('/slow-v1'):
                # 模拟 v1 非流式长思考期间尚未返回完整响应，客户端中途断连
                await asyncio.sleep(30.0)
            elif path.startswith('/ok-json'):
                body = json.dumps({
                    'id': 'cmpl-21',
                    'object': 'chat.completion',
                    'created': 1,
                    'model': 'sn-kimi-k3-1-pro',
                    'choices': [{
                        'index': 0,
                        'finish_reason': 'stop',
                        'message': {'role': 'assistant', 'content': '21st-ok'},
                    }],
                    'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
                }).encode('utf-8')
                writer.write(
                    b'HTTP/1.1 200 OK\r\n'
                    b'Content-Type: application/json\r\n'
                    + f'Content-Length: {len(body)}\r\n'.encode('ascii')
                    + b'Connection: keep-alive\r\n\r\n'
                    + body
                )
                await writer.drain()
            else:
                sse = (
                    b'data: {"choices":[{"index":0,"delta":{"content":"21st-v2-ok"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                )
                writer.write(
                    b'HTTP/1.1 200 OK\r\n'
                    b'Content-Type: text/event-stream; charset=utf-8\r\n'
                    + f'Content-Length: {len(sse)}\r\n'.encode('ascii')
                    + b'Connection: keep-alive\r\n\r\n'
                    + sse
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass


class AnyioCancelPoolLeakRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = Path(self._tmp.name) / 'v129.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'test-secret-v129',
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('pw')}],
            'api_keys': [],
        })
        xhxaccounts._in_flight.clear()
        for i in range(1, 5):
            xhxaccounts.upsert_login(
                token=f'biz-u{i}',
                access_token=_jwt(f'u{i}'),
                source='test',
                name=f'测试号{i}',
            )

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

    def test_v2_stream_20_rounds_anyio_cancel_zero_active_leak_and_21st_succeeds(self) -> None:
        async def scenario() -> None:
            loop = asyncio.get_running_loop()
            loop_errors: list[dict] = []
            unraisable_errors: list[object] = []
            orig_handler = loop.get_exception_handler()
            orig_unraisable = sys.unraisablehook

            loop.set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
            sys.unraisablehook = lambda args: unraisable_errors.append(args)

            srv = _SlowUpstreamTcpServer()
            await srv.start()
            client = httpx.AsyncClient(
                trust_env=False,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
                timeout=httpx.Timeout(5.0, connect=2.0, write=5.0, pool=0.4),
            )
            try:
                concurrency_per_round = 3
                for round_idx in range(20):
                    async with anyio.create_task_group() as tg:
                        got_first_chunks = [asyncio.Event() for _ in range(concurrency_per_round)]

                        async def drive_one(slot: int, r_idx: int = round_idx) -> None:
                            acct = xhxaccounts.pick()
                            self.assertIsNotNone(acct)
                            assert acct is not None
                            req = client.build_request(
                                'POST',
                                f'http://127.0.0.1:{srv.port}/slow-v2?r={r_idx}&s={slot}',
                                json={'stream': True},
                            )
                            raw_resp = await client.send(req, stream=True)
                            wrapped = xhxupstream._wrap_v2_sse(
                                raw_resp, acct['id'], xhxaccounts.label(acct),
                            )
                            reader = gateway.DisconnectAwareByteReader(
                                wrapped, _NeverDisconnectedRequest(), interval=0.5,
                            )
                            try:
                                async for chunk in reader:
                                    if b'chunk-1' in chunk:
                                        got_first_chunks[slot].set()
                            finally:
                                with config.shield_cancel():
                                    try:
                                        await reader.aclose()
                                    finally:
                                        await wrapped.aclose()

                        for s in range(concurrency_per_round):
                            tg.start_soon(drive_one, s)

                        for ev in got_first_chunks:
                            await ev.wait()
                        # 让所有流进入下一块等待态（next_task 在途挂起在 httpcore 读取锁内），随即触发 anyio CancelScope 取消
                        await asyncio.sleep(0.005)
                        tg.cancel_scope.cancel()

                    self.assertEqual(
                        _active_connections(client), [],
                        f'第 {round_idx + 1} 轮 anyio 取消后连接池残留了 ACTIVE 连接',
                    )
                    self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

                # 第 21 个正常请求：在同一 max_connections=4 连接池上必须立即 200 成功
                r21 = await client.get(f'http://127.0.0.1:{srv.port}/ok-v2')
                self.assertEqual(r21.status_code, 200)
                self.assertIn('21st-v2-ok', r21.text)
                self.assertEqual(_active_connections(client), [])

                bad_msgs = [
                    str(ctx.get('exception') or ctx.get('message') or '')
                    for ctx in loop_errors
                ] + [str(getattr(u, 'exc_value', u)) for u in unraisable_errors]
                for msg in bad_msgs:
                    self.assertNotIn('asynchronous generator is already running', msg)
                self.assertEqual(loop_errors, [], f'存在未捕获事件循环异常: {loop_errors}')
                self.assertEqual(unraisable_errors, [], f'存在未捕获 unraisable 异常: {unraisable_errors}')
            finally:
                loop.set_exception_handler(orig_handler)
                sys.unraisablehook = orig_unraisable
                await client.aclose()
                await srv.close()

        asyncio.run(scenario())

    def test_synth_stream_20_rounds_anyio_cancel_zero_active_leak_and_21st_succeeds(self) -> None:
        async def scenario() -> None:
            loop = asyncio.get_running_loop()
            loop_errors: list[dict] = []
            unraisable_errors: list[object] = []
            orig_handler = loop.get_exception_handler()
            orig_unraisable = sys.unraisablehook

            loop.set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
            sys.unraisablehook = lambda args: unraisable_errors.append(args)

            srv = _SlowUpstreamTcpServer()
            await srv.start()
            shared_client = httpx.AsyncClient(
                trust_env=False,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
                timeout=httpx.Timeout(5.0, connect=2.0, write=5.0, pool=0.4),
            )
            borrowed = config._BorrowedClient(shared_client)

            try:
                with mock.patch.object(config, 'XHX_ORIGIN', f'http://127.0.0.1:{srv.port}'), \
                        mock.patch.object(xhx, 'PATH_CHAT_V1', '/slow-v1'), \
                        mock.patch.object(config, 'http_client', return_value=borrowed), \
                        mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.01), \
                        mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.02):
                    concurrency_per_round = 3
                    for round_idx in range(20):
                        async with anyio.create_task_group() as tg:
                            committed_events = [asyncio.Event() for _ in range(concurrency_per_round)]

                            async def drive_synth(slot: int, r_idx: int = round_idx) -> None:
                                resp = await xhxupstream._synth_stream({
                                    'model': 'sn-kimi-k3-1-pro',
                                    'stream': True,
                                    'messages': [{'role': 'user', 'content': f'r={r_idx}-s={slot}'}],
                                })
                                reader = gateway.DisconnectAwareByteReader(
                                    resp, _NeverDisconnectedRequest(), interval=0.5,
                                )
                                try:
                                    async for chunk in reader:
                                        if b'chat.completion.chunk' in chunk:
                                            committed_events[slot].set()
                                finally:
                                    with config.shield_cancel():
                                        try:
                                            await reader.aclose()
                                        finally:
                                            await resp.aclose()

                            for s in range(concurrency_per_round):
                                tg.start_soon(drive_synth, s)

                            for ev in committed_events:
                                await ev.wait()
                            await asyncio.sleep(0.005)
                            tg.cancel_scope.cancel()

                        self.assertEqual(
                            _active_connections(shared_client), [],
                            f'第 {round_idx + 1} 轮合成流取消后连接池残留了 ACTIVE 连接',
                        )
                        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

                    # 第 21 个正常请求：切到 /ok-json 走完整 _v1_call 必须立即 200 成功
                    with mock.patch.object(xhx, 'PATH_CHAT_V1', '/ok-json'):
                        st21, pl21, lab21 = await xhxupstream._v1_call({
                            'model': 'sn-kimi-k3-1-pro',
                            'messages': [{'role': 'user', 'content': '21st'}],
                        })
                        self.assertEqual(st21, 200)
                        self.assertEqual(pl21['choices'][0]['message']['content'], '21st-ok')
                        self.assertTrue(bool(lab21))

                self.assertEqual(_active_connections(shared_client), [])
                self.assertEqual(loop_errors, [], f'存在未捕获事件循环异常: {loop_errors}')
                self.assertEqual(unraisable_errors, [], f'存在未捕获 unraisable 异常: {unraisable_errors}')
            finally:
                loop.set_exception_handler(orig_handler)
                sys.unraisablehook = orig_unraisable
                await shared_client.aclose()
                await srv.close()

        asyncio.run(scenario())

    def test_guarded_streaming_response_closes_upstream_even_if_generator_never_started(self) -> None:
        closed_count = 0

        async def never_iterated_gen():
            yield b'data: never\n\n'

        async def on_abort() -> None:
            nonlocal closed_count
            await asyncio.sleep(0)
            closed_count += 1

        async def scenario() -> None:
            resp = gateway.GuardedStreamingResponse(
                never_iterated_gen(),
                status_code=200,
                media_type='text/event-stream',
                on_abort=on_abort,
            )

            async def broken_send(_msg: dict) -> None:
                # 模拟在发送 http.response.start 响应头时客户端已断连，尚未进入 body_iterator.__anext__()
                raise OSError('client socket closed before body iteration')

            async def dummy_receive() -> dict:
                return {'type': 'http.disconnect'}

            with self.assertRaises( Exception ):
                await resp({'type': 'http', 'asgi': {'spec_version': '2.4'}}, dummy_receive, broken_send)

        asyncio.run(scenario())
        self.assertEqual(closed_count, 1, '生成器未首次迭代即断连时，on_abort 仍必须执行释放底层连接')

    def test_chat_timeout_pool_15s_and_pool_timeout_never_retries_accounts(self) -> None:
        t_chat = xhx._chat_timeout()
        self.assertEqual(t_chat.pool, 15.0)
        self.assertEqual(t_chat.connect, 15.0)
        self.assertEqual(t_chat.write, 120.0)
        self.assertEqual(t_chat.read, float(config.XHX_CHAT_TIMEOUT))

        t_v2 = xhx._v2_timeout()
        self.assertEqual(t_v2.pool, 15.0)

        # _v1_call 遇到 httpx.PoolTimeout 时只尝试 1 次立即返回 502，绝不换号重试 3 次
        v1_attempts = 0

        async def pool_timeout_v1(_token: str, _body: dict):
            nonlocal v1_attempts
            v1_attempts += 1
            raise httpx.PoolTimeout('pool exhausted')

        with mock.patch.object(xhx, 'chat_v1', pool_timeout_v1), \
                mock.patch.object(config, 'XHX_MAX_ATTEMPTS', 3):
            st, payload, _label = asyncio.run(xhxupstream._v1_call({
                'model': 'sn-kimi-k3-1-pro',
                'messages': [{'role': 'user', 'content': 'hi'}],
            }))

        self.assertEqual(st, 502)
        self.assertEqual(v1_attempts, 1, 'PoolTimeout 属本机连接池耗尽，绝不能换号傻等重试 3 次')
        self.assertIn('PoolTimeout', payload['error']['message'])
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

        # _v2_stream 遇到 httpx.PoolTimeout 时同样只尝试 1 次不重试 v2
        v2_attempts = 0

        async def pool_timeout_v2(_token: str, _body: dict):
            nonlocal v2_attempts
            v2_attempts += 1
            raise httpx.PoolTimeout('v2 pool exhausted')

        with mock.patch.object(xhx, 'chat_v2_open', pool_timeout_v2):
            resp_v2 = asyncio.run(xhxupstream._v2_stream({
                'model': 'sn-kimi-k3-1-pro',
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}],
            }, fallback=False))

        self.assertEqual(resp_v2.status_code, 502)
        self.assertEqual(v2_attempts, 1, '_v2_stream 遇到 PoolTimeout 不应换连接重试')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_orphan_active_connection_self_heal_fuse_recovers_locked_pool(self) -> None:
        async def scenario() -> None:
            srv = _SlowUpstreamTcpServer()
            await srv.start()
            client = httpx.AsyncClient(
                trust_env=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                timeout=httpx.Timeout(3.0, connect=1.0, write=2.0, pool=0.15),
            )
            try:
                # 打开 2 条流占满 max_connections=2，并人为模拟旧版异常中断后 _requests 已移除但 _connections 仍卡在 ACTIVE 的死锁现场
                r1 = await client.send(
                    client.build_request('POST', f'http://127.0.0.1:{srv.port}/slow-v2?o=1'),
                    stream=True,
                )
                r2 = await client.send(
                    client.build_request('POST', f'http://127.0.0.1:{srv.port}/slow-v2?o=2'),
                    stream=True,
                )
                pool = client._transport._pool  # type: ignore[attr-defined]
                self.assertEqual(len(_active_connections(client)), 2)
                # 模拟 PoolByteStream 已把 _requests 清空但连接仍卡在 ACTIVE
                pool._requests.clear()

                # 自愈前新请求必撞 PoolTimeout
                with self.assertRaises(httpx.PoolTimeout):
                    await client.get(f'http://127.0.0.1:{srv.port}/ok-json')

                # 触发自愈保险丝 -> 精准回收 2 条孤儿 ACTIVE 连接
                reaped = await config.reap_orphan_pool_connections(client)
                self.assertEqual(reaped, 2)
                self.assertEqual(_active_connections(client), [])

                # 自愈后同一连接池立即恢复正常 200 请求
                ok_resp = await client.get(f'http://127.0.0.1:{srv.port}/ok-json')
                self.assertEqual(ok_resp.status_code, 200)
                self.assertEqual(ok_resp.json()['choices'][0]['message']['content'], '21st-ok')

                # 顺带清理原响应对象引用
                r1.stream._closed = True  # type: ignore[attr-defined]
                r2.stream._closed = True  # type: ignore[attr-defined]
            finally:
                await client.aclose()
                await srv.close()

        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
