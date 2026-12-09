"""小浣熊集成的契约测试：协议工具、账号池、进程内上游、账号管理接口、定时任务。

全部离线：对小浣熊的网络调用一律打桩（`server.services.xhx` 的函数），
只验证本服务自己的行为。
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
from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, security  # noqa: E402
from server.services import xhx, xhxaccounts, xhxbilling, xhxtasks, xhxupstream  # noqa: E402


def _jwt(sub: str = 'pu-user-1', exp: int | None = None) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')
    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or int(time.time()) + 30 * 86400})}.sig"


def _run(coro):
    return asyncio.run(coro)


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = Path(self._tmp.name) / 'x.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        xhxaccounts._in_flight.clear()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE = self._orig
        xhxaccounts._in_flight.clear()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _add(self, sub: str, name: str = '', **fields) -> dict:
        tok = _jwt(sub)
        acct = xhxaccounts.upsert_login(token='biz-' + sub, access_token=tok, source='test', name=name)
        if fields:
            xhxaccounts.update_fields(acct['id'], **fields)
        return xhxaccounts.get(acct['id'])


# ── 1) 协议工具 ──────────────────────────────────────────────────────

class ProtocolHelpersTest(unittest.TestCase):
    def test_encrypt_matches_frontend_vector(self) -> None:
        """与网页前端（Node aes-128-cfb）逐字节一致：iv=0x07*16，明文 96721085。"""
        out = base64.b64decode(xhx.encrypt_param('96721085', iv=bytes([7]) * 16))
        self.assertEqual(out[:16], bytes([7]) * 16, 'iv 必须前置')
        self.assertEqual(out[16:].hex(), 'c1bdfd2d29a73795')

    def test_encrypt_uses_random_iv(self) -> None:
        self.assertNotEqual(xhx.encrypt_param('x'), xhx.encrypt_param('x'))

    def test_jwt_claims(self) -> None:
        self.assertEqual(xhx.jwt_claims(_jwt('abc', 123))['sub'], 'abc')
        self.assertEqual(xhx.jwt_claims('not-a-jwt'), {})

    def test_mask_phone(self) -> None:
        self.assertEqual(xhx.mask_phone('13800138000'), '138******00')
        self.assertEqual(xhx.mask_phone(''), '')

    def test_invite_view_and_link(self) -> None:
        self.assertEqual(xhx.invite_link('AB 12'), 'https://xiaohuanxiong.com/events/refer?code=AB%2012')
        v = xhxaccounts.invite_view({'invite_code': 'X9', 'registered_invitee_count': 2,
                                     'remaining_reward_invitees': 18, 'register_reward_points': 1500,
                                     'granted_points': 3000, 'marketing_text': ''})
        self.assertEqual(v, {'code': 'X9', 'link': 'https://xiaohuanxiong.com/events/refer?code=X9',
                             'invited': 2, 'remaining': 18, 'reward': 1500, 'granted': 3000})
        self.assertIsNone(xhxaccounts.invite_view({}))
        self.assertIsNone(xhxaccounts.invite_view(None))
    def test_classify_failure(self) -> None:
        self.assertEqual(xhx.classify_failure(401, {'code': 200003}), 'auth')
        self.assertEqual(xhx.classify_failure(400, {'biz_code': 'AUTH_X'}), 'auth')
        self.assertEqual(xhx.classify_failure(429, {}), 'rate')
        self.assertEqual(xhx.classify_failure(400, {'code': 200108}), 'rate')
        self.assertEqual(
            xhx.classify_failure(
                400,
                {'error': {'message': '检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]'}},
            ),
            'rate',
        )
        self.assertTrue(
            xhx.is_v2_restricted(
                400,
                {'error': {'message': '检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]'}},
            )
        )
        self.assertEqual(xhx.v2_restriction_ttl(429, {'code': 200108}), 45.0)
        self.assertGreaterEqual(
            xhx.v2_restriction_ttl(
                400,
                {'error': {'message': '检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]'}},
            ),
            7200.0,
        )
        self.assertEqual(xhx.classify_failure(400, {'message': '积分不足'}), 'quota')
        self.assertEqual(xhx.classify_failure(404, {'error': {'message': 'model not found'}}), 'model')
        self.assertEqual(xhx.classify_failure(500, {'x': 1}), 'other')

    def test_error_message_shapes(self) -> None:
        self.assertEqual(xhx.error_message(404, {'error': {'message': 'model not found'}}), 'model not found')
        self.assertIn('code=200003', xhx.error_message(401, {'code': 200003, 'message': 'bad'}))
        self.assertIn('code=9', xhx.error_message(200, {'status': {'code': 9, 'message': 'x'}}))
        self.assertEqual(xhx.error_message(502, None), 'HTTP 502')


# ── 2) 账号池 ────────────────────────────────────────────────────────

class AccountPoolTest(_TempDb):
    def test_relogin_updates_same_row_and_resets_state(self) -> None:
        a = self._add('u1', 'A')
        xhxaccounts.mark_failure(a['id'], 'auth', 'expired')
        self.assertEqual(xhxaccounts.get(a['id'])['status'], 'invalid')
        b = xhxaccounts.upsert_login(token='biz-new', access_token=_jwt('u1'), source='oauth')
        self.assertEqual(a['id'], b['id'], '同一 uid 不该新增行')
        self.assertEqual(b['status'], 'ok')
        self.assertEqual(b['token'], 'biz-new')
        self.assertEqual(len(xhxaccounts.all_raw()), 1)

    def test_public_view_never_contains_tokens(self) -> None:
        a = self._add('u1')
        view = json.dumps(xhxaccounts.list_public())
        self.assertNotIn(a['token'], view)
        self.assertNotIn(a['access_token'], view)

    def test_pick_prefers_least_recently_used_and_tracks_in_flight(self) -> None:
        a = self._add('u1')
        b = self._add('u2')
        first = xhxaccounts.pick()
        second = xhxaccounts.pick()
        self.assertEqual({first['id'], second['id']}, {a['id'], b['id']}, '两次应摊到两个号')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 2)
        xhxaccounts.release(first['id'])
        xhxaccounts.release(second['id'])
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_pick_skips_unusable_accounts(self) -> None:
        self._add('off', enabled=0)
        self._add('bad', status='invalid')
        self._add('cool', cooldown_until=int(time.time()) + 600)
        self._add('expired', exp=int(time.time()) - 10)
        self.assertIsNone(xhxaccounts.pick())
        ok = self._add('ok')
        self.assertEqual(xhxaccounts.pick()['id'], ok['id'])

    def test_pick_respects_exclude_and_in_flight_limit(self) -> None:
        a = self._add('u1')
        self.assertIsNone(xhxaccounts.pick({a['id']}))
        with mock.patch.object(config, 'XHX_MAX_IN_FLIGHT', 1):
            self.assertEqual(xhxaccounts.pick()['id'], a['id'])
            self.assertIsNone(xhxaccounts.pick(), '满载的号要跳过')

    def test_mark_failure_kinds(self) -> None:
        a = self._add('u1')
        xhxaccounts.mark_failure(a['id'], 'rate', 'slow down')
        self.assertGreater(xhxaccounts.get(a['id'])['cooldown_until'], time.time() + 60)
        self.assertEqual(xhxaccounts.health(xhxaccounts.get(a['id'])), 'cooling')
        b = self._add('u2')
        xhxaccounts.mark_failure(b['id'], 'quota', 'no points')
        self.assertEqual(xhxaccounts.get(b['id'])['cooldown_until'], db.day_start_ts() + 86400)
        c = self._add('u3')
        xhxaccounts.mark_failure(c['id'], 'other', 'boom')
        self.assertEqual(xhxaccounts.health(xhxaccounts.get(c['id'])), 'ok', '与账号无关的错误不处置')
        self.assertEqual(xhxaccounts.get(c['id'])['last_error'], 'boom')

    def test_delete_removes_bills(self) -> None:
        a = self._add('u1')
        db.execute('INSERT INTO xhx_bills(uid, bill_id, ts, points) VALUES(?, ?, ?, ?)', ('u1', 'b', 1, 5))
        self.assertTrue(xhxaccounts.delete(a['id']))
        self.assertEqual(db.query_one('SELECT COUNT(*) AS n FROM xhx_bills')['n'], 0)


# ── 3) 进程内上游 ─────────────────────────────────────────────────────

COMPLETION = {
    'id': 'abc', 'created': 1, 'model': 'sn-x', 'object': 'chat.completion',
    'choices': [{'index': 0, 'finish_reason': 'stop', 'provider_specific_fields': {},
                 'message': {'role': 'assistant', 'content': '成功' * 30,
                             'reasoning_content': '想' * 100,
                             'provider_specific_fields': {'reasoning': '想' * 100}}}],
    'usage': {'prompt_tokens': 5, 'completion_tokens': 7, 'total_tokens': 12},
}


def _frames(raw: bytes) -> list:
    out = []
    for line in raw.decode('utf-8').splitlines():
        if line.startswith('data:'):
            payload = line[5:].strip()
            out.append(payload if payload == '[DONE]' else json.loads(payload))
    return out


class SynthFramesTest(unittest.TestCase):
    def test_full_stream_shape(self) -> None:
        frames = _frames(b''.join(xhxupstream.synth_frames(COMPLETION, 'sn-x', True)))
        self.assertEqual(frames[0]['choices'][0]['delta'], {'role': 'assistant', 'content': ''})
        self.assertEqual(frames[-1], '[DONE]')
        usage = frames[-2]
        self.assertEqual(usage['choices'], [])
        self.assertEqual(usage['usage']['total_tokens'], 12)
        finish = frames[-3]['choices'][0]
        self.assertEqual((finish['delta'], finish['finish_reason']), ({}, 'stop'))
        body = [f['choices'][0]['delta'] for f in frames[1:-3]]
        self.assertEqual(''.join(d.get('reasoning_content', '') for d in body), '想' * 100)
        self.assertEqual(''.join(d.get('content', '') for d in body), '成功' * 30)
        self.assertTrue(all(f['object'] == 'chat.completion.chunk' for f in frames[:-1]))

    def test_tool_calls_become_deltas(self) -> None:
        comp = {'choices': [{'finish_reason': 'tool_calls', 'message': {
            'content': None, 'tool_calls': [
                {'id': 'c1', 'type': 'function', 'function': {'name': 'f', 'arguments': '{"a":1}'}}]}}]}
        frames = _frames(b''.join(xhxupstream.synth_frames(comp, 'm', False)))
        tc = [f['choices'][0]['delta']['tool_calls'][0] for f in frames[:-1]
              if f['choices'] and 'tool_calls' in f['choices'][0]['delta']]
        self.assertEqual(tc, [{'index': 0, 'id': 'c1', 'type': 'function',
                               'function': {'name': 'f', 'arguments': '{"a":1}'}}])
        self.assertEqual(frames[-2]['choices'][0]['finish_reason'], 'tool_calls')

    def test_no_usage_frame_unless_requested(self) -> None:
        frames = _frames(b''.join(xhxupstream.synth_frames(COMPLETION, 'sn-x', False)))
        self.assertTrue(all(f == '[DONE]' or f['choices'] for f in frames))

    def test_short_text_splits_into_multiple_content_deltas_and_paced_iter_preserves_frames(self) -> None:
        short_comp = {
            'id': 'short-1',
            'created': 1,
            'model': 'sn-x',
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': 'Hello world!'}}],
        }
        raw_frames = xhxupstream.synth_frames(short_comp, 'sn-x', False)
        parsed = _frames(b''.join(raw_frames))
        content_deltas = [
            f['choices'][0]['delta']['content']
            for f in parsed
            if f != '[DONE]' and f['choices'] and f['choices'][0]['delta'].get('content')
        ]
        self.assertGreaterEqual(len(content_deltas), 3, '短文本必须拆分为多个独立 delta.content 帧，不能只发单 chunk')
        self.assertEqual(''.join(content_deltas), 'Hello world!')
        self.assertEqual(xhxupstream._content_slice_size(9000), 128)

        async def collect(pace_ms: int) -> list[bytes]:
            with mock.patch.object(config, 'XHX_SYNTH_PACE_MS', pace_ms):
                return [f async for f in xhxupstream._paced_iter(raw_frames)]

        self.assertEqual(_run(collect(2)), raw_frames)
        self.assertEqual(_run(collect(0)), raw_frames)


class InProcessUpstreamTest(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        self.a = self._add('u1', 'A')
        self.b = self._add('u2', 'B')

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(mounts={config.XHX_INTERNAL_MOUNT: xhxupstream.XhxTransport()})

    def _post(self, body: dict) -> tuple[int, dict, bytes]:
        async def go():
            async with self._client() as c:
                r = await c.post(f'{config.XHX_INTERNAL_MOUNT}/v1/chat/completions', json=body)
                return r.status_code, dict(r.headers), r.content
        return _run(go())

    def test_nonstream_success_strips_private_fields_and_names_account(self) -> None:
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION))):
            status, headers, raw = self._post({'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertNotIn('provider_specific_fields', body['choices'][0])
        self.assertNotIn('provider_specific_fields', body['choices'][0]['message'])
        self.assertIn(xhxupstream.ACCOUNT_HEADER, headers)
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0, '在途计数必须归还')

    def test_auth_failure_marks_invalid_and_retries_next_account(self) -> None:
        calls = []

        async def fake(token, payload):
            calls.append(token)
            if len(calls) == 1:
                return 401, {'code': 200003, 'message': 'authorization_verify_error'}
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake):
            status, _h, _raw = self._post({'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1], '必须换号重试')
        states = sorted(a['state'] for a in xhxaccounts.list_public())
        self.assertEqual(states, ['invalid', 'ok'])

    def test_model_error_blocks_each_account_then_404_without_upstream(self) -> None:
        fake = mock.AsyncMock(return_value=(404, {'error': {'code': 5, 'message': 'model not found'}}))
        with mock.patch.object(xhx, 'chat_v1', fake):
            status, _h, raw = self._post({'model': 'nope', 'messages': [{'role': 'user', 'content': 'hi'}]})
            self.assertEqual(status, 404)
            self.assertEqual(json.loads(raw)['error']['code'], 'model_not_found')
            self.assertEqual(fake.await_count, 2, '模型不可用要换号再试一次')
            status, _h, raw = self._post({'model': 'nope', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 404)
        self.assertEqual(fake.await_count, 2, '所有账号都屏蔽了该模型时直接 404，不再打上游')
        self.assertEqual(json.loads(raw)['error']['code'], 'model_not_found')
        self.assertEqual(xhxaccounts.summary()['states'], {'ok': 2}, '模型不可用不代表账号坏了')

    def test_model_block_only_skips_that_account_for_that_model(self) -> None:
        calls: list[tuple[str, str]] = []

        async def fake(token, payload):
            calls.append((token, payload['model']))
            if payload['model'] == 'sn-pro' and token == calls[0][0]:
                return 404, {'error': {'message': 'model not found'}}
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake):
            self.assertEqual(self._post({'model': 'sn-pro', 'messages': [{'role': 'user', 'content': 'a'}]})[0], 200)
            blocked = calls[0][0]
            for _ in range(3):
                self.assertEqual(self._post({'model': 'sn-pro', 'messages': [{'role': 'user', 'content': 'b'}]})[0], 200)
            self.assertNotIn((blocked, 'sn-pro'), calls[2:], '被屏蔽的账号不再接这个模型')
            for _ in range(4):
                self._post({'model': 'sn-lite', 'messages': [{'role': 'user', 'content': 'c'}]})
            seen_other = {tok for tok, m in calls if m == 'sn-lite'}
        self.assertIn(blocked, seen_other, '其它模型照常可以用这个账号')

    def test_no_account_is_503(self) -> None:
        xhxaccounts.set_enabled(self.a['id'], False)
        xhxaccounts.set_enabled(self.b['id'], False)
        status, _h, raw = self._post({'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw)['error']['code'], 'no_available_account')

    def test_bad_request_rejected_locally(self) -> None:
        self.assertEqual(self._post({'messages': [{'role': 'user', 'content': 'x'}]})[0], 400)
        self.assertEqual(self._post({'model': 'm', 'messages': []})[0], 400)

    def test_v1_stream_fast_path(self) -> None:
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            status, headers, raw = self._post({'model': 'sn-x', 'stream': True,
                                               'stream_options': {'include_usage': True},
                                               'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        self.assertIn('text/event-stream', headers['content-type'])
        frames = _frames(raw)
        self.assertEqual(frames[-1], '[DONE]')
        self.assertEqual(frames[-2]['usage']['total_tokens'], 12)

    def test_v1_stream_fast_failure_returns_real_status(self) -> None:
        fake = mock.AsyncMock(return_value=(404, {'error': {'message': 'model not found'}}))
        with mock.patch.object(xhx, 'chat_v1', fake), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            status, headers, _raw = self._post({'model': 'x', 'stream': True,
                                                'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 404, '快速失败要回真实状态码，而不是 200 + 错误帧')
        self.assertIn('application/json', headers['content-type'])

    def test_v1_stream_slow_path_sends_heartbeats_then_content(self) -> None:
        async def slow(token, payload):
            await asyncio.sleep(0.25)
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', slow), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.05), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.05):
            status, _h, raw = self._post({'model': 'sn-x', 'stream': True,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        frames = _frames(raw)
        deltas = [f['choices'][0]['delta'] for f in frames if f != '[DONE]' and f['choices']]
        self.assertEqual(deltas[0], {'role': 'assistant', 'content': ''})
        self.assertIn({}, deltas, '等待期间要有空 delta 心跳帧')
        self.assertEqual(''.join(d.get('content', '') for d in deltas), '成功' * 30)
        self.assertEqual(sum(1 for d in deltas if d.get('role')), 1, '角色帧只发一次')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def _sse_response(self, chunks: list[bytes], status: int = 200,
                      ctype: str = 'text/event-stream') -> httpx.Response:
        async def gen():
            for c in chunks:
                yield c
        return httpx.Response(status, headers={'content-type': ctype}, content=gen())

    def test_v2_passthrough(self) -> None:
        chunks = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b'data: [DONE]\n\n']
        with mock.patch.object(xhx, 'chat_v2_open', mock.AsyncMock(return_value=self._sse_response(chunks))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v2'):
            status, _h, raw = self._post({'model': 'sn-x', 'stream': True,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        self.assertEqual(raw, b''.join(chunks), 'v2 原生流要原样透传')
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_auto_falls_back_to_v1_without_cooling_the_account(self) -> None:
        rejected = httpx.Response(429, headers={'content-type': 'application/json'},
                                  content=json.dumps({'code': 200108}).encode())
        with mock.patch.object(xhx, 'chat_v2_open', mock.AsyncMock(return_value=rejected)), \
                mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='auto'):
            status, _h, raw = self._post({'model': 'sn-x', 'stream': True,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        self.assertEqual(_frames(raw)[-1], '[DONE]')
        self.assertEqual(xhxaccounts.summary()['states'], {'ok': 2},
                         'v2 的 200108 不代表账号坏了，不该冷却')

    def test_auto_retries_other_v2_accounts_on_200109_before_falling_back_to_v1(self) -> None:
        chunks = [b'data: {"choices":[{"delta":{"content":"fast-v2"}}]}\n\n', b'data: [DONE]\n\n']
        v2_tokens: list[str] = []

        async def fake_v2(token, payload):
            v2_tokens.append(token)
            if len(v2_tokens) == 1:
                return httpx.Response(
                    400,
                    headers={'content-type': 'application/json'},
                    content=json.dumps({
                        'error': {'message': '检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]'}
                    }).encode(),
                )
            return self._sse_response(chunks)

        v1 = mock.AsyncMock(return_value=(200, COMPLETION))
        with mock.patch.object(xhx, 'chat_v2_open', fake_v2), \
                mock.patch.object(xhx, 'chat_v1', v1), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='auto'):
            status, _h, raw = self._post({'model': 'sn-x', 'stream': True,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
            self.assertEqual(status, 200)
            self.assertEqual(raw, b''.join(chunks), '应当换到健康 v2 账号原生直出，不应降级 v1')
            v1.assert_not_awaited()
            self.assertEqual(len(v2_tokens), 2)
            self.assertNotEqual(v2_tokens[0], v2_tokens[1])
            bad_tok, good_tok = v2_tokens[0], v2_tokens[1]
            # 第二次调用应直接跳过已标记 v2 受限的账号，1 次直出
            status2, _h2, raw2 = self._post({'model': 'sn-x', 'stream': True,
                                             'messages': [{'role': 'user', 'content': 'hi again'}]})
            self.assertEqual(status2, 200)
            self.assertEqual(raw2, b''.join(chunks))
            self.assertEqual(v2_tokens[-1], good_tok, '受限 v2 账号在 TTL 内应被自动跳过')
            self.assertNotEqual(bad_tok, good_tok)
        self.assertEqual(xhxaccounts.summary()['states'], {'ok': 2})

    def test_multiturn_conversation_sticks_to_same_healthy_account(self) -> None:
        used_tokens: list[str] = []

        async def fake_v1(token, payload):
            used_tokens.append(token)
            return 200, COMPLETION

        turn1 = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'You are Codex.\nx-anthropic-billing-header: req-1'},
                {'role': 'user', 'content': 'inspect repo'},
            ],
        }
        turn2 = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'You are Codex.\nx-anthropic-billing-header: req-2'},
                {'role': 'user', 'content': 'inspect repo'},
                {'role': 'assistant', 'content': 'checked files'},
                {'role': 'user', 'content': 'now patch it'},
            ],
        }
        turn3 = {
            'model': 'sn-x',
            'messages': [*turn2['messages'], {'role': 'assistant', 'content': 'patched'}, {'role': 'user', 'content': 'run tests'}],
        }
        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            self.assertEqual(self._post(turn1)[0], 200)
            # 插入一个无关单轮请求把 LRU 推到另一个号
            self.assertEqual(self._post({'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'unrelated'}]})[0], 200)
            self.assertNotEqual(used_tokens[0], used_tokens[1])
            # 回到原多轮会话第 2、3 轮：即使原账号刚用过，也应粘回首轮账号命中 KV 缓存
            self.assertEqual(self._post(turn2)[0], 200)
            self.assertEqual(self._post(turn3)[0], 200)
        self.assertEqual(used_tokens[2], used_tokens[0], '多轮会话第 2 轮应粘回首轮账号')
        self.assertEqual(used_tokens[3], used_tokens[0], '多轮会话第 3 轮应继续粘在同一账号')

    def _office_sse(self, *, error: bool = False) -> httpx.Response:
        def env(delta: str, finish: str = '', usage: dict | None = None, hb: bool = False, code: int = 0) -> bytes:
            obj = {'data': {'usage': usage or {'prompt_tokens': 0, 'completion_tokens': 0},
                            'choices': [{'delta': delta, 'finish_reason': finish}]},
                   'status': {'code': code, 'message': 'boom' if code else ''}, 'is_heartbeat': hb}
            return ('data:' + json.dumps(obj, ensure_ascii=False) + '\n\n').encode()
        if error:
            chunks = [env('', code=13)]
        else:
            chunks = [env('', hb=True), env('你'), env('好'),
                      env('', 'stop', {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5})]
        return self._sse_response(chunks)

    def test_office_model_streams_as_openai_frames(self) -> None:
        opened = mock.AsyncMock(return_value=self._office_sse())
        v1 = mock.AsyncMock(return_value=(200, COMPLETION))
        with mock.patch.object(xhx, 'office_open', opened), mock.patch.object(xhx, 'chat_v1', v1):
            status, headers, raw = self._post({'model': 'office-raccoon-default', 'stream': True,
                                               'stream_options': {'include_usage': True},
                                               'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        self.assertIn('text/event-stream', headers['content-type'])
        v1.assert_not_awaited()
        frames = _frames(raw)
        self.assertEqual(frames[-1], '[DONE]')
        self.assertEqual(frames[-2]['usage']['total_tokens'], 5)
        deltas = [f['choices'][0]['delta'] for f in frames[:-2]]
        self.assertEqual(deltas[0].get('role'), 'assistant')
        self.assertEqual(''.join(d.get('content', '') for d in deltas), '你好')
        self.assertEqual(frames[-3]['choices'][0]['finish_reason'], 'stop')
        self.assertTrue(all(f['model'] == xhx.OFFICE_MODEL for f in frames[:-1]))
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_office_model_non_stream_is_aggregated(self) -> None:
        with mock.patch.object(xhx, 'office_open', mock.AsyncMock(return_value=self._office_sse())):
            status, _h, raw = self._post({'model': xhx.OFFICE_MODEL,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body['choices'][0]['message']['content'], '你好')
        self.assertEqual(body['usage']['total_tokens'], 5)
        self.assertEqual(xhxaccounts.summary()['in_flight'], 0)

    def test_office_envelope_error_maps_to_502(self) -> None:
        with mock.patch.object(xhx, 'office_open', mock.AsyncMock(return_value=self._office_sse(error=True))):
            status, _h, raw = self._post({'model': xhx.OFFICE_MODEL,
                                          'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(status, 502)
        self.assertIn('code=13', json.loads(raw)['error']['message'])

    def test_office_body_shape(self) -> None:
        body = xhx.office_body({'max_tokens': 77, 'messages': [
            {'role': 'user', 'content': [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]}]})
        self.assertEqual((body['model'], body['stream'], body['max_new_tokens']), (xhx.OFFICE_MODEL, True, 77))
        self.assertEqual(body['messages'][0]['type'], 'text')
        self.assertIn('a', body['messages'][0]['content'])
    def test_models_and_healthz(self) -> None:
        cat = {'models': [{'id': 'sn-a', 'name': 'A', 'context_length': 10, 'max_output_tokens': 5,
                           'supports_images': True, 'supports_reasoning': True}], 'source': 'xhx'}

        async def go():
            async with self._client() as c:
                m = await c.get(f'{config.XHX_INTERNAL_MOUNT}/v1/models')
                h = await c.get(f'{config.XHX_INTERNAL_MOUNT}/healthz')
                return m.json(), h.json()

        from server.services import modelcatalog
        with mock.patch.object(modelcatalog, 'catalog', mock.AsyncMock(return_value=cat)):
            models, health = _run(go())
        self.assertEqual(models['data'][0]['id'], 'sn-a')
        self.assertEqual(models['data'][0]['owned_by'], 'xiaohuanxiong')
        self.assertEqual(health['accounts'], 2)


# ── 4) 网关端到端（密钥 → 网关 → 进程内上游）──────────────────────────────

class GatewayEndToEndTest(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        self._add('u1', '浣熊一号')
        from server.main import app
        self.client = TestClient(app)
        self.key = keysvc.create_key('k')['key']

    def test_chat_through_gateway_logs_the_account(self) -> None:
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION))):
            r = self.client.post('/v1/chat/completions', headers={'Authorization': f'Bearer {self.key}'},
                                 json={'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(r.status_code, 200, r.text)
        row = db.query_one('SELECT account, status, prompt_tokens FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['status'], 200)
        self.assertEqual(row['prompt_tokens'], 5)
        self.assertTrue(row['account'].startswith('浣熊一号('), row['account'])

    def test_stream_through_gateway(self) -> None:
        with mock.patch.object(xhx, 'chat_v1', mock.AsyncMock(return_value=(200, COMPLETION))), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            r = self.client.post('/v1/chat/completions', headers={'Authorization': f'Bearer {self.key}'},
                                 json={'model': 'sn-x', 'stream': True,
                                       'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(_frames(r.content)[-1], '[DONE]')
        row = db.query_one('SELECT account, completion_tokens, stream FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual((row['stream'], row['completion_tokens']), (1, 7),
                         '网关注入 include_usage 后，合成流末尾的 usage 要被记账')
        self.assertTrue(row['account'])


    def test_healthz_hides_pool_size_unless_enabled(self) -> None:
        with mock.patch.dict('os.environ', {'WB_HEALTHZ_DETAIL': ''}):
            body = self.client.get('/healthz').json()
        self.assertEqual(body['service'], 'xhx-manager')
        self.assertTrue(body['upstream_ok'])
        self.assertNotIn('accounts', body)
        with mock.patch.dict('os.environ', {'WB_HEALTHZ_DETAIL': '1'}):
            body = self.client.get('/healthz').json()
        self.assertEqual((body['accounts'], body['healthy']), (1, 1))
        self.assertIn(body['stream_mode'], ('v1', 'auto', 'v2'))

# ── 5) 账号管理接口 ──────────────────────────────────────────────────

class AccountsApiTest(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        security.save_users({'secret': 'S', 'users': [
            {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('pw')},
            {'username': 'viewer', 'role': 'viewer', 'pwd_hash': security.make_hash('pw')},
        ], 'api_keys': []})
        from server.main import app
        self.client = TestClient(app)
        self._login('admin')
        self.patches = [
            mock.patch.object(xhx, 'confirm_session', mock.AsyncMock(side_effect=lambda t: 'biz-' + t[-6:])),
            mock.patch.object(xhx, 'user_info', mock.AsyncMock(return_value={'name': '浣熊', 'phone': '13800138000'})),
            mock.patch.object(xhx, 'balance', mock.AsyncMock(return_value={'available_points': 9000, 'daily_points': 300})),
            mock.patch.object(xhx, 'tasks', mock.AsyncMock(return_value={
                'new_user_task_states': [{'key': 'register_pack', 'status': 'completed'}],
                'invite': {'invite_code': 'c'}})),
            mock.patch.object(xhx, 'bills', mock.AsyncMock(return_value=[
                {'bill_id': 'b1', 'points': 3000, 'created_at': '2026-11-29T01:00:00+08:00'},
                {'bill_id': 'b2', 'points': -12, 'created_at': '2026-11-29T02:00:00+08:00'}])),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.client.cookies.clear()
        super().tearDown()

    def _login(self, user: str) -> None:
        self.client.cookies.clear()
        r = self.client.post('/api/login', json={'username': user, 'password': 'pw'})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.cookies.update(dict(r.cookies))

    def test_add_by_token_then_list_without_leaking(self) -> None:
        tok = _jwt('pu-1')
        r = self.client.post('/api/accounts/login/token', json={'token': 'Bearer ' + tok})
        self.assertEqual(r.status_code, 200, r.text)
        acct = r.json()
        self.assertEqual(acct['name'], '浣熊')
        self.assertEqual(acct['phone'], '138******00')
        self.assertEqual(acct['balance']['available'], 9000)
        listing = self.client.get('/api/accounts')
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn(tok, listing.text)
        self.assertNotIn('biz-', listing.text)
        self.assertEqual(listing.json()['summary']['points_available'], 9000)
        self.assertEqual(listing.json()['items'][0]['invite']['code'], 'c')
        self.assertIn('/events/refer?code=c', listing.json()['items'][0]['invite']['link'])
        self.assertEqual(listing.json()['summary']['invited'], 0)
        self.assertEqual(db.query_one('SELECT COUNT(*) AS n FROM xhx_bills')['n'], 2, '账单要同步入库')

    def test_invalid_token_rejected(self) -> None:
        r = self.client.post('/api/accounts/login/token', json={'token': 'not-a-jwt-at-all'})
        self.assertEqual(r.status_code, 400)
        with mock.patch.object(xhx, 'user_info', mock.AsyncMock(
                side_effect=xhx.XhxError('auth', 401, 200003, {'code': 200003}))):
            r = self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-2')})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(xhxaccounts.all_raw(), [])

    def test_import_tokens_json_formats(self) -> None:
        content = json.dumps([{'token': _jwt('a'), 'name': 'n1'}, {'access_token': _jwt('b')}])
        r = self.client.post('/api/accounts/import', json={'content': content})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['ok'], 2)
        r = self.client.post('/api/accounts/import', json={'content': json.dumps({'accounts': [{'token': _jwt('c')}]})})
        self.assertEqual(r.json()['ok'], 1)
        self.assertEqual(len(xhxaccounts.all_raw()), 3)

    def test_viewer_can_list_but_not_add(self) -> None:
        self._login('viewer')
        self.assertEqual(self.client.get('/api/accounts').status_code, 200)
        self.assertEqual(self.client.post('/api/accounts/login/token', json={'token': _jwt('x')}).status_code, 403)

    def test_patch_reset_delete(self) -> None:
        acct = self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-1')}).json()
        r = self.client.patch(f"/api/accounts/{acct['id']}", json={'enabled': False, 'note': '备用'})
        self.assertEqual((r.json()['enabled'], r.json()['note'], r.json()['state']), (False, '备用', 'disabled'))
        xhxaccounts.mark_failure(acct['id'], 'auth', 'x')
        self.assertEqual(self.client.post(f"/api/accounts/{acct['id']}/reset").json()['status'], 'ok')
        self.assertEqual(self.client.delete(f"/api/accounts/{acct['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/accounts/{acct['id']}").status_code, 404)

    def test_oauth_callback_flow(self) -> None:
        start = self.client.post('/api/accounts/login/oauth/start', json={}).json()
        self.assertEqual(len(start['state']), 64)
        self.assertIn('desktop_callback=loopback', start['url'])
        self.assertTrue(start['redirect'].startswith('http://127.0.0.1:'))
        with mock.patch.object(xhx, 'exchange_code', mock.AsyncMock(return_value=_jwt('pu-oauth'))):
            page = self.client.get('/auth/callback', params={'code': 'c', 'state': start['state']})
        self.assertEqual(page.status_code, 200)
        self.assertIn('授权成功', page.text)
        poll = self.client.get('/api/accounts/login/oauth/poll', params={'state': start['state']}).json()
        self.assertEqual(poll['status'], 'done')
        self.assertEqual(xhxaccounts.all_raw()[0]['uid'], 'pu-oauth')

    def test_oauth_callback_rejects_unknown_state(self) -> None:
        with mock.patch.object(xhx, 'exchange_code', mock.AsyncMock(return_value=_jwt('z'))) as ex:
            page = self.client.get('/auth/callback', params={'code': 'c', 'state': 'f' * 64})
        self.assertEqual(page.status_code, 400)
        ex.assert_not_awaited()

    def test_oauth_complete_with_pasted_url(self) -> None:
        start = self.client.post('/api/accounts/login/oauth/start', json={'port': 17653}).json()
        self.assertIn(':17653/', start['redirect'])
        url = f"http://127.0.0.1:17653/auth/callback?code=abc&state={start['state']}"
        with mock.patch.object(xhx, 'exchange_code', mock.AsyncMock(return_value=_jwt('pu-paste'))) as ex:
            r = self.client.post('/api/accounts/login/oauth/complete', json={'callback_url': url})
        self.assertEqual(r.status_code, 200, r.text)
        ex.assert_awaited_once_with('abc', start['state'])

    def test_checkin_records_day_and_log(self) -> None:
        acct = self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-1')}).json()
        with mock.patch.object(xhx, 'daily_grant', mock.AsyncMock(return_value={})):
            r = self.client.post(f"/api/accounts/{acct['id']}/checkin")
        self.assertTrue(r.json()['ok'])
        self.assertTrue(r.json()['account']['checked_in_today'])
        logs = self.client.get('/api/checkin-logs').json()
        self.assertEqual(logs['total'], 1)
        self.assertTrue(logs['items'][0]['success'])

    def test_settings_roundtrip(self) -> None:
        r = self.client.put('/api/accounts/settings', json={'stream_mode': 'auto', 'auto_checkin': False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()['stream_mode'], r.json()['auto_checkin']), ('auto', False))
        self.assertEqual(xhxupstream.stream_mode(), 'auto')
        self.assertEqual(self.client.put('/api/accounts/settings', json={'stream_mode': 'x'}).status_code, 400)

    def test_credits_stats_come_from_bills(self) -> None:
        self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-1')})
        r = self.client.get('/api/stats/credits', params={'start': '2026-11-01', 'end': '2026-11-30'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['total'], {'income': 3000.0, 'expense': 12.0, 'net': 2988.0})


    def test_settings_checkin_time(self) -> None:
        self.assertEqual(self.client.get('/api/accounts/settings').json()['checkin_time'], '00:05')
        r = self.client.put('/api/accounts/settings', json={'checkin_time': '07:30'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['checkin_time'], '07:30')
        for bad in ('7:30', '24:00', '12:60', 'x'):
            self.assertEqual(self.client.put('/api/accounts/settings', json={'checkin_time': bad}).status_code,
                             400, bad)
        self.assertEqual(xhxtasks.settings()['checkin_time'], '07:30')

    def test_qr_login_flow(self) -> None:
        session = {'code': 'qr-1', 'content': 'https://xiaohuanxiong.com/login?code=qr-1',
                   'expires_in': 120, 'poll_interval': 2}
        with mock.patch.object(xhx, 'qr_create', mock.AsyncMock(return_value=session)):
            r = self.client.post('/api/accounts/login/qr/start')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['content'], session['content'])
        self.assertEqual(self.client.get('/api/accounts/login/qr/poll', params={'code': 'other'}).json()['status'],
                         'unknown', '只认本服务签发的扫码会话')
        steps = [{'status': 'pending', 'access_token': ''},
                 {'status': 'logging', 'access_token': ''},
                 {'status': 'success', 'access_token': _jwt('pu-qr')}]
        poll = mock.AsyncMock(side_effect=steps)
        with mock.patch.object(xhx, 'qr_poll', poll):
            got = [self.client.get('/api/accounts/login/qr/poll', params={'code': 'qr-1'}).json()
                   for _ in range(4)]
        self.assertEqual([g['status'] for g in got], ['pending', 'logging', 'done', 'done'])
        self.assertEqual(poll.await_count, 3, '完成后不再问上游')
        self.assertEqual(xhxaccounts.all_raw()[0]['uid'], 'pu-qr')
        self.assertEqual(xhxaccounts.all_raw()[0]['source'], 'qr')

    def test_qr_canceled_is_terminal(self) -> None:
        session = {'code': 'qr-2', 'content': 'c', 'expires_in': 120, 'poll_interval': 2}
        with mock.patch.object(xhx, 'qr_create', mock.AsyncMock(return_value=session)):
            self.client.post('/api/accounts/login/qr/start')
        poll = mock.AsyncMock(return_value={'status': 'canceled', 'access_token': ''})
        with mock.patch.object(xhx, 'qr_poll', poll):
            a = self.client.get('/api/accounts/login/qr/poll', params={'code': 'qr-2'}).json()
            b = self.client.get('/api/accounts/login/qr/poll', params={'code': 'qr-2'}).json()
        self.assertEqual((a['status'], b['status']), ('canceled', 'canceled'))
        self.assertEqual(poll.await_count, 1)
        self.assertEqual(xhxaccounts.all_raw(), [])

    def test_desktop_import(self) -> None:
        good = _jwt('pu-desktop-user-0001')
        self.assertGreater(len(good), 80)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'auth.json'
            f.write_text(json.dumps({'auth': {'access_token': good, 'note': 'not.a.jwt'},
                                     'profiles': [{'token': good}]}), encoding='utf-8')
            with mock.patch.dict('os.environ', {'XHX_DESKTOP_AUTH': str(f)}):
                r = self.client.post('/api/accounts/login/desktop')
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()['ok'], r.json()['failed']), (1, 0), '同一个令牌只导入一次')
            self.assertEqual(xhxaccounts.all_raw()[0]['source'], 'desktop')
            with mock.patch.dict('os.environ', {'XHX_DESKTOP_AUTH': str(Path(d) / 'missing.json')}):
                self.assertEqual(self.client.post('/api/accounts/login/desktop').status_code, 404)
            f.write_text('{"nothing": "here"}', encoding='utf-8')
            with mock.patch.dict('os.environ', {'XHX_DESKTOP_AUTH': str(f)}):
                self.assertEqual(self.client.post('/api/accounts/login/desktop').status_code, 400)

    def test_viewer_cannot_use_qr_or_desktop(self) -> None:
        self._login('viewer')
        self.assertEqual(self.client.post('/api/accounts/login/qr/start').status_code, 403)
        self.assertEqual(self.client.post('/api/accounts/login/desktop').status_code, 403)

    def test_claim_returns_summary(self) -> None:
        acct = self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-1')}).json()
        with mock.patch.object(xhx, 'daily_grant', mock.AsyncMock(return_value={})), \
                mock.patch.object(xhx, 'desktop_grant', mock.AsyncMock(return_value={'granted': True, 'points': 500})), \
                mock.patch.object(xhx, 'mobile_grant', mock.AsyncMock(return_value={'granted': False})):
            r = self.client.post(f"/api/accounts/{acct['id']}/claim-first-login")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['granted_points'], 500)
        self.assertEqual(body['summary']['available'], 9000)
        self.assertEqual(body['summary']['daily'], 300)
        self.assertEqual(body['summary']['tasks'], {'register_pack': 'completed'})
        self.assertEqual(body['summary']['invite_code'], 'c')
        self.assertFalse(body['summary']['full_house'])

    def test_claim_on_dead_account_reports_failure(self) -> None:
        acct = self.client.post('/api/accounts/login/token', json={'token': _jwt('pu-1')}).json()
        err = xhx.XhxError('expired', 401, 200003, {'code': 200003})
        with mock.patch.object(xhx, 'daily_grant', mock.AsyncMock(side_effect=err)), \
                mock.patch.object(xhx, 'desktop_grant', mock.AsyncMock(side_effect=err)), \
                mock.patch.object(xhx, 'mobile_grant', mock.AsyncMock(side_effect=err)):
            body = self.client.post(f"/api/accounts/{acct['id']}/claim-first-login").json()
        self.assertFalse(body['ok'])
        self.assertTrue(body['message'])

# ── 6) 定时任务 ──────────────────────────────────────────────────────

class TasksTest(_TempDb):
    def test_run_once_checks_in_only_pending_accounts(self) -> None:
        a = self._add('u1')
        b = self._add('u2', checkin_day=xhxaccounts.today())
        grant = mock.AsyncMock(return_value={})
        with mock.patch.object(xhx, 'daily_grant', grant), \
                mock.patch.object(xhxtasks, 'checkin_start_ts', return_value=0), \
                mock.patch.object(xhxtasks, 'refresh_account', mock.AsyncMock(return_value={'ok': True})):
            res = _run(xhxtasks.run_once())
        self.assertEqual(res['checkin'], 1)
        self.assertEqual(grant.await_args.args[0], a['token'])
        self.assertEqual(xhxaccounts.get(a['id'])['checkin_day'], xhxaccounts.today())
        self.assertEqual(xhxaccounts.get(b['id'])['checkin_day'], xhxaccounts.today())

    def test_run_once_respects_switches(self) -> None:
        self._add('u1')
        xhxtasks.save_settings({'auto_checkin': False, 'auto_refresh': False})
        grant = mock.AsyncMock(return_value={})
        with mock.patch.object(xhx, 'daily_grant', grant):
            res = _run(xhxtasks.run_once())
        grant.assert_not_awaited()
        self.assertEqual((res['checkin'], res['refreshed']), (0, 0))

    def test_checkin_auth_failure_marks_invalid(self) -> None:
        a = self._add('u1')
        err = xhx.XhxError('expired', 401, 200003, {'code': 200003})
        with mock.patch.object(xhx, 'daily_grant', mock.AsyncMock(side_effect=err)):
            res = _run(xhxtasks.checkin_account(a))
        self.assertFalse(res['ok'])
        self.assertEqual(xhxaccounts.get(a['id'])['status'], 'invalid')

    def test_sync_bills_is_incremental(self) -> None:
        a = self._add('u1')
        page = [{'bill_id': f'b{i}', 'points': 1, 'created_at': '2026-11-29T00:00:00Z'} for i in range(3)]
        with mock.patch.object(xhx, 'bills', mock.AsyncMock(return_value=page)):
            self.assertEqual(_run(xhxtasks.sync_bills(a)), 3)
            self.assertEqual(_run(xhxtasks.sync_bills(a)), 0, '已同步过的账单不重复入库')


    def test_auto_checkin_waits_for_configured_time(self) -> None:
        self._add('u1')
        grant = mock.AsyncMock(return_value={})
        with mock.patch.object(xhx, 'daily_grant', grant), \
                mock.patch.object(xhxtasks, 'refresh_account', mock.AsyncMock(return_value={'ok': True})):
            with mock.patch.object(xhxtasks, 'checkin_start_ts', return_value=int(time.time()) + 3600):
                self.assertEqual(_run(xhxtasks.run_once())['checkin'], 0)
            grant.assert_not_awaited()
            with mock.patch.object(xhxtasks, 'checkin_start_ts', return_value=int(time.time()) - 1):
                self.assertEqual(_run(xhxtasks.run_once())['checkin'], 1)

    def test_checkin_time_schedule(self) -> None:
        xhxtasks.save_settings({'checkin_time': '08:00'})
        start = xhxtasks.checkin_start_ts()
        self.assertEqual(start - db.day_start_ts(), 8 * 3600)
        self.assertAlmostEqual(xhxtasks.seconds_until_next_checkin(start - 100), 100, delta=1)
        self.assertAlmostEqual(xhxtasks.seconds_until_next_checkin(start + 100), 86400 - 100, delta=3601)
        with self.assertRaises(ValueError):
            xhxtasks.save_settings({'checkin_time': '8点'})

    def test_renew_is_serialized_per_account(self) -> None:
        a = self._add('u1')
        new_tok = _jwt('u1', int(time.time()) + 60 * 86400)

        async def slow_refresh(_tok):
            await asyncio.sleep(0.1)
            return new_tok, ''

        async def go():
            return await asyncio.gather(xhxtasks.renew_account(a), xhxtasks.renew_account(a))

        with mock.patch.object(xhx, 'refresh_token', slow_refresh), \
                mock.patch.object(xhx, 'confirm_session', mock.AsyncMock(return_value='biz-new')):
            res = _run(go())
        self.assertEqual(sorted(r['ok'] for r in res), [False, True], '同一账号同一时间只允许一个续期')
        fresh = xhxaccounts.get(a['id'])
        self.assertEqual((fresh['token'], fresh['access_token']), ('biz-new', new_tok))

    def test_renew_failure_is_reported_not_raised(self) -> None:
        a = self._add('u1')
        with mock.patch.object(xhx, 'refresh_token', mock.AsyncMock(return_value=(_jwt('u1'), ''))), \
                mock.patch.object(xhx, 'confirm_session', mock.AsyncMock(side_effect=httpx.ConnectError('down'))):
            res = _run(xhxtasks.renew_account(a))
        self.assertFalse(res['ok'])
        self.assertEqual(xhxaccounts.get(a['id'])['token'], 'biz-u1', '失败时不动原令牌')

# ── 7) 积分账单 ↔ 请求日志 ──────────────────────────────────────────────

class BillingSettleTest(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        xhxbilling._synced_at.clear()
        self.a = self._add('pu-aaaaaaaa1', '甲')
        self.b = self._add('pu-bbbbbbbb2', '乙')
        keysvc.create_key('k')
        self.key_id = db.query_one('SELECT id FROM api_keys ORDER BY id DESC LIMIT 1')['id']
        self.now = int(time.time())

    def tearDown(self) -> None:
        xhxbilling._synced_at.clear()
        super().tearDown()

    def _log(self, acct: dict, ts: int, status: int = 200) -> int:
        db.add_request_log(ts=ts, key_id=self.key_id, ip='1.1.1.1', model='sn-x', mapped_model='',
                           account_expected=1, status=status, prompt_tokens=100, completion_tokens=5,
                           latency_ms=10, first_token_ms=None, first_frame_ms=None, ua='', error=None,
                           stream=1, credit=None, realm='cn', cache_hit_tokens=None,
                           cache_miss_tokens=None, cache_write_tokens=None, effort=None, channel='',
                           account=xhxaccounts.label(acct))
        db.bump_usage(self.key_id, 'sn-x', 100, 5, None, realm='cn', ts=ts)
        return db.query_one('SELECT MAX(id) AS id FROM request_logs')['id']

    def _bill(self, acct: dict, bill_id: str, ts: int, points: float, event: str = '桌面端 LLM 对话消耗') -> None:
        db.execute('INSERT INTO xhx_bills(uid, bill_id, ts, points, event, biz_type, client_type) '
                   'VALUES(?, ?, ?, ?, ?, ?, ?)', (acct['uid'], bill_id, ts, points, event, 'desktop', 'desktop'))

    def _credit(self, log_id: int):
        return db.query_one('SELECT credit FROM request_logs WHERE id = ?', (log_id,))['credit']

    def test_matches_nearest_bill_of_the_same_account(self) -> None:
        t = self.now - 60
        la = self._log(self.a, t)
        lb = self._log(self.b, t + 1)
        self._bill(self.a, 'x-test-call', t - 4, -1)      # 不经网关的调用（例如测活），更早 4 秒
        self._bill(self.a, 'x-real', t, -2)
        self._bill(self.b, 'y-real', t + 1, -5)
        self.assertEqual(xhxbilling.settle(), 2)
        self.assertEqual((self._credit(la), self._credit(lb)), (2, 5), '必须按时间差全局最近配对，且不跨账号')
        unmatched = db.query_one("SELECT log_id FROM xhx_bills WHERE bill_id = 'x-test-call'")['log_id']
        self.assertIsNone(unmatched)
        self.assertEqual(db.query_one('SELECT used_credit FROM api_keys WHERE id = ?', (self.key_id,))['used_credit'], 7)
        self.assertEqual(db.query_one('SELECT SUM(credit) AS c FROM usage_daily')['c'], 7)
        self.assertEqual(db.query_one('SELECT SUM(credit) AS c FROM usage_hourly')['c'], 7)
        self.assertEqual(xhxbilling.settle(), 0, '已对上的不重复计')

    def test_bill_too_far_or_task_consumption_is_ignored(self) -> None:
        t = self.now - 60
        lg = self._log(self.a, t)
        self._bill(self.a, 'far', t - 120, -3)
        self._bill(self.a, 'task', t, -9, event='任务消耗 · 某个任务')
        self.assertEqual(xhxbilling.settle(), 0)
        self.assertIsNone(self._credit(lg))

    def test_no_bill_after_grace_means_zero_and_late_bill_still_wins(self) -> None:
        t = self.now - 600
        ok_log = self._log(self.a, t)
        err_log = self._log(self.a, t + 30, status=502)
        xhxbilling.note_synced(self.a['uid'], t + 10)
        xhxbilling.settle()
        self.assertIsNone(self._credit(ok_log), '账单还没同步到请求结束之后足够久，不能下结论')
        xhxbilling.note_synced(self.a['uid'], self.now)
        xhxbilling.settle()
        self.assertEqual(self._credit(ok_log), 0, '同步过且没有账单 → 这次没扣积分')
        self.assertIsNone(self._credit(err_log), '失败的请求不下「0 积分」的结论')
        self._bill(self.a, 'late', t + 2, -4)
        self.assertEqual(xhxbilling.settle(), 1)
        self.assertEqual(self._credit(ok_log), 4)

    def test_release_hook_and_schedule(self) -> None:
        seen = []
        xhxaccounts.on_release = seen.append
        try:
            xhxaccounts.release(self.a['id'])
        finally:
            xhxaccounts.on_release = None
        self.assertEqual(seen, [self.a['id']])

        async def go():
            with mock.patch.object(xhxbilling, 'SETTLE_DELAY', 0.01), \
                    mock.patch.object(xhxbilling, 'MIN_INTERVAL', 0), \
                    mock.patch.object(xhxbilling, 'SETTLE_GRACE', 0.01), \
                    mock.patch.object(xhxbilling, 'settle_account', mock.AsyncMock(return_value=0)) as sa:
                xhxbilling.schedule(self.a['id'])
                xhxbilling.schedule(self.a['id'])
                self.assertEqual(len(xhxbilling._tasks), 1, '同一账号合并成一个任务')
                await asyncio.sleep(0.2)
                return sa.await_count
        self.assertGreaterEqual(_run(go()), 1)
        self.assertEqual(xhxbilling._tasks, {})

    def test_sync_bills_marks_synced(self) -> None:
        with mock.patch.object(xhx, 'bills', mock.AsyncMock(return_value=[])):
            _run(xhxtasks.sync_bills(self.a))
        self.assertGreaterEqual(xhxbilling._synced_at[self.a['uid']], self.now)

    def test_synth_slow_path_still_reports_account(self) -> None:
        async def slow(token, payload):
            await asyncio.sleep(0.15)
            return 200, COMPLETION

        async def go():
            async with httpx.AsyncClient(mounts={config.XHX_INTERNAL_MOUNT: xhxupstream.XhxTransport()}) as c:
                r = await c.post(f'{config.XHX_INTERNAL_MOUNT}/v1/chat/completions',
                                 json={'model': 'sn-x', 'stream': True,
                                       'messages': [{'role': 'user', 'content': 'hi'}]})
                return dict(r.headers)
        with mock.patch.object(xhx, 'chat_v1', slow), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02), \
                mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.05):
            headers = _run(go())
        self.assertTrue(headers.get(xhxupstream.ACCOUNT_HEADER), '合成流慢路径也要带上账号，日志才能对账')

# ── 8) 小浣熊的提示词缓存统计（OpenAI 口径 cached_tokens）─────────────────

class CacheUsageTest(unittest.TestCase):
    def test_gateway_reads_openai_cached_tokens(self) -> None:
        from server.routers import gateway as G
        self.assertEqual(G._usage_cache({'prompt_tokens': 33386,
                                         'prompt_tokens_details': {'cached_tokens': 33280}}),
                         (33280, 106, None))
        self.assertEqual(G._usage_cache({'prompt_tokens': 500, 'prompt_tokens_details': {}}),
                         (0, 500, None), '给了 details 但没有命中数 = 这次没命中')
        self.assertEqual(G._usage_cache({'prompt_tokens': 500, 'prompt_tokens_details': {
            'cache_write_tokens': 0, 'cache_creation_tokens': 0}}), (0, 500, None))
        self.assertEqual(G._usage_cache({'prompt_tokens': 100, 'completion_tokens': 5}),
                         (None, None, None), '完全没有缓存字段仍是「未采集」')
        self.assertEqual(G._usage_cache({'prompt_cache_hit_tokens': 12, 'prompt_cache_miss_tokens': 3,
                                         'prompt_tokens_details': {'cached_tokens': 99}}),
                         (12, 3, None), '腾讯口径优先')

    def test_anthropic_usage_maps_cached_tokens(self) -> None:
        from server.routers import anthropic as A
        u = A._usage_fields({'prompt_tokens': 1000, 'completion_tokens': 7,
                             'prompt_tokens_details': {'cached_tokens': 900}}) \
            if hasattr(A, '_usage_fields') else None
        if u is None:
            self.skipTest('no _usage_fields')
        self.assertEqual((u['input_tokens'], u['cache_read_input_tokens']), (100, 900))

# ── 9) 返回给客户端的错误不带上游品牌名 ───────────────────────────────────

class ErrorBrandingTest(unittest.TestCase):
    def test_sensitive_words_get_clear_neutral_message(self) -> None:
        payload = {'code': 100041, 'biz_code': 'COMMON_SENSITIVE_WORDS',
                   'message': 'sensitive_words_error', 'details': 'content has sensitive words'}
        err = xhxupstream._upstream_error(400, payload)['error']
        self.assertEqual(err['code'], 'content_filter')
        self.assertEqual(err['type'], 'invalid_request_error')
        self.assertIn('敏感词', err['message'])
        self.assertNotIn('小浣熊', json.dumps(err, ensure_ascii=False))

    def test_other_errors_not_branded(self) -> None:
        err = xhxupstream._upstream_error(404, {'error': {'code': 5, 'message': 'model not found'}})['error']
        self.assertTrue(err['message'].startswith('上游：'))
        self.assertNotIn('小浣熊', err['message'])
        self.assertNotIn('小浣熊', xhxupstream._model_missing('x')['error']['message'])


# ── 10) 流式假 200 治理、瞬时 502 换号重试与 Kimi K3 参数兼容 ─────────────

class StreamReliabilityAndCompatTest(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        self.a = self._add('u1', '甲')
        self.b = self._add('u2', '乙')
        from server.main import app
        self.client = TestClient(app)
        self.key = keysvc.create_key('k')['key']

    def test_kimi_k3_sampling_params_normalized_only_for_kimi(self) -> None:
        seen: list[dict] = []

        async def fake_v1(_token, payload):
            seen.append(dict(payload))
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            r1 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'temperature': 0.8, 'top_p': 0.7,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
            r2 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-deepseek-v4-1-flash-1017', 'temperature': 0.8, 'top_p': 0.7,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual((seen[0]['temperature'], seen[0]['top_p']), (1, 0.95))
        self.assertEqual((seen[1]['temperature'], seen[1]['top_p']), (0.8, 0.7))

    def test_v1_retries_once_on_transient_502_or_connect_error_but_not_read_timeout(self) -> None:
        tokens_502: list[str] = []

        async def flaky_502(token, _payload):
            tokens_502.append(token)
            if len(tokens_502) == 1:
                return 502, {'raw': '<html>502 Bad Gateway</html>'}
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', flaky_502):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(tokens_502), 2)
        self.assertNotEqual(tokens_502[0], tokens_502[1])

        tokens_conn: list[str] = []

        async def flaky_conn(token, _payload):
            tokens_conn.append(token)
            if len(tokens_conn) == 1:
                raise httpx.ConnectTimeout('connect timed out')
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', flaky_conn):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(tokens_conn), 2)

        timeout_calls = 0

        async def always_read_timeout(_token, _payload):
            nonlocal timeout_calls
            timeout_calls += 1
            raise httpx.ReadTimeout('read timed out')

        with mock.patch.object(xhx, 'chat_v1', always_read_timeout):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-x', 'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r.status_code, 502)
        self.assertEqual(timeout_calls, 1, 'ReadTimeout 已耗时很久，不应再翻倍重试')

    def test_late_synth_stream_error_records_real_failure_in_request_logs(self) -> None:
        async def slow_fail(_token, _payload):
            await asyncio.sleep(0.08)
            return 400, {'error': {'message': 'Range of input length should be [1, 983616]',
                                   'type': 'invalid_request_error'}}

        with mock.patch.object(xhx, 'chat_v1', slow_fail), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhxupstream, 'COMMIT_AFTER', 0.02):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-qwen4-max', 'stream': True,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r.status_code, 200)
        row = db.query_one('SELECT status, error, completion_tokens FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['completion_tokens'], 0)
        self.assertEqual(row['status'], 400, '上下文超限属于客户端请求越界，应按 400 记账而不是伪装成 200 或 502')
        self.assertIn('Range of input length', row['error'] or '')
        self.assertIn('context_length_exceeded', row['error'] or '')

    def test_context_length_exceeded_maps_to_standard_code_across_protocols(self) -> None:
        long_litellm_msg = (
            "litellm.BadRequestError: OpenAIException - Range of input length should be [1, 983616]\n\n"
            "LiteLLM: model group 'sn-qwen4-max' failed with the error above and no fallback model group "
            "was found for it, so the request was not retried on another model. " + ("padding-" * 40)
        )
        fake = mock.AsyncMock(return_value=(400, {'error': {'message': long_litellm_msg}}))
        with mock.patch.object(xhx, 'chat_v1', fake), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'):
            # 1) Chat Completions
            r_chat = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-qwen4-max', 'stream': True,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
            self.assertEqual(r_chat.status_code, 400)
            err_chat = r_chat.json()['error']
            self.assertEqual(err_chat['code'], 'context_length_exceeded')
            self.assertEqual(err_chat['type'], 'invalid_request_error')
            self.assertIn('prompt is too long', err_chat['message'])

            # 2) Responses API（流式开流前超过 500 字节的错误 JSON 也必须完整保留 code）
            r_resp = self.client.post(
                '/v1/responses',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-qwen4-max', 'stream': True, 'input': 'hi'},
            )
            self.assertEqual(r_resp.status_code, 400)
            err_resp = r_resp.json()['error']
            self.assertEqual(err_resp['code'], 'context_length_exceeded')
            self.assertEqual(err_resp['type'], 'invalid_request_error')

            # 3) Anthropic Messages API（非流式返回 invalid_request_error + prompt is too long）
            r_anth = self.client.post(
                '/v1/messages',
                headers={'x-api-key': self.key, 'anthropic-version': '2023-06-01'},
                json={'model': 'sn-qwen4-max', 'max_tokens': 64,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
            self.assertEqual(r_anth.status_code, 400)
            self.assertEqual(r_anth.json()['error']['type'], 'invalid_request_error')
            self.assertIn('prompt is too long', r_anth.json()['error']['message'])

    def test_qwen_english_inappropriate_content_triggers_rescue_ladder(self) -> None:
        calls: list[dict] = []

        async def fake_v1(_token, payload):
            calls.append(dict(payload))
            if len(calls) == 1:
                return 400, {'error': {
                    'message': "litellm.BadRequestError: OpenAIException - Input text data may contain inappropriate content.\n\nLiteLLM: model group 'sn-qwen4-max' failed",
                }}
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-qwen4-max',
                    'messages': [
                        {'role': 'system', 'content': 'First rule. Second rule.'},
                        {'role': 'user', 'content': 'check reverse proxy'},
                    ],
                },
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreaterEqual(len(calls), 2, '阿里英文审核提示应当进入 8 阶无损脱敏救援')

    def test_kimi_frequency_penalty_blobref_degrade_reasoning_backfill_and_two_hop_502_retry(self) -> None:
        c = self._add('u3', '丙')
        self.assertIsNotNone(c)
        seen: list[dict] = []

        async def fake_v1(_token, payload):
            seen.append(json.loads(json.dumps(payload)))
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            # 1) Kimi K3 frequency_penalty 归 0 + blobref: 伪图片降级为文本块（正常 data:image 保持原样）
            r1 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-kimi-k3-1-pro',
                    'frequency_penalty': 0.5,
                    'messages': [{
                        'role': 'user',
                        'content': [
                            {'type': 'text', 'text': 'look'},
                            {'type': 'image_url', 'image_url': {'url': 'blobref:image/png;90b3cdf2'}},
                            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
                        ],
                    }],
                },
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            self.assertEqual(seen[-1]['frequency_penalty'], 0)
            parts = seen[-1]['messages'][0]['content']
            self.assertEqual(parts[1], {'type': 'text', 'text': '[image omitted: blobref:image/png;90b3cdf2]'})
            self.assertEqual(parts[2]['type'], 'image_url')

            # 2) /v1/chat/completions 直通时：tool_calls 缺 reasoning_content 自动补位，普通 assistant 不乱加
            r2 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-deepseek-v4-1-flash-1017',
                    'frequency_penalty': 0.5,
                    'messages': [
                        {'role': 'user', 'content': 'q1'},
                        {'role': 'assistant', 'content': 'plain reply'},
                        {'role': 'user', 'content': 'q2'},
                        {
                            'role': 'assistant',
                            'content': '',
                            'tool_calls': [{'id': 'c1', 'type': 'function',
                                            'function': {'name': 'ls', 'arguments': '{}'}}],
                        },
                        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'},
                        {
                            'role': 'assistant',
                            'content': '',
                            'reasoning': 'from-alt-field',
                            'tool_calls': [{'id': 'c2', 'type': 'function',
                                            'function': {'name': 'pwd', 'arguments': '{}'}}],
                        },
                        {'role': 'tool', 'tool_call_id': 'c2', 'content': '/tmp'},
                    ],
                },
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(seen[-1]['frequency_penalty'], 0.5, '非 Kimi 模型不应篡改 frequency_penalty')
            out_msgs = seen[-1]['messages']
            self.assertNotIn('reasoning_content', out_msgs[1], '普通历史 assistant 回复不应凭空注入 reasoning_content')
            self.assertEqual(out_msgs[3]['reasoning_content'], ' ', '缺失 reasoning_content 的 tool_calls 应补单空格占位')
            self.assertEqual(out_msgs[5]['reasoning_content'], 'from-alt-field', '已有 reasoning 字段应无损复制到 reasoning_content')

        # 3) 商汤假 200 兜底问候语信封连续撞 2 个号时，第 3 个号仍能救回 200
        attempts: list[str] = []
        bogus_envelope = {
            'data': {
                'id': '18ef-bogus',
                'choices': [{'index': 0, 'role': 'assistant', 'message': '嗨，你好！我是商汤小浣熊'}],
            }
        }

        async def two_bogus_then_ok(token, _payload):
            attempts.append(token)
            if len(attempts) <= 2:
                return 200, bogus_envelope
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', two_bogus_then_ok):
            r3 = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-deepseek-v4-1-flash-1017',
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 3)

    def test_kimi_k3_presence_penalty_reasoning_effort_and_multimodal_parts_compat(self) -> None:
        seen: list[dict] = []

        async def fake_v1(_token, payload):
            seen.append(json.loads(json.dumps(payload)))
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            # 1) Kimi K3 presence_penalty -> 0，且 reasoning_effort 各档位映射符合预期
            for raw_effort, expected_effort in (
                ('minimal', 'low'),
                ('medium', 'high'),
                ('xhigh', 'max'),
                ('HIGH', 'high'),
            ):
                r = self.client.post(
                    '/v1/chat/completions',
                    headers={'Authorization': f'Bearer {self.key}'},
                    json={
                        'model': 'sn-kimi-k3-1-pro',
                        'presence_penalty': 0.6,
                        'reasoning_effort': raw_effort,
                        'messages': [{'role': 'user', 'content': 'hi'}],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(seen[-1]['presence_penalty'], 0)
                self.assertEqual(seen[-1]['reasoning_effort'], expected_effort)

            # 2) Kimi K3 reasoning_effort='none' -> 移除 reasoning_effort 并补 thinking={'type': 'disabled'}
            r_none = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-kimi-k3-1-pro',
                    'reasoning_effort': 'none',
                    'messages': [{'role': 'user', 'content': 'hi'}],
                },
            )
            self.assertEqual(r_none.status_code, 200, r_none.text)
            self.assertNotIn('reasoning_effort', seen[-1])
            self.assertEqual(seen[-1]['thinking'], {'type': 'disabled'})

            # 3) 非 Kimi 模型（如 sn-deepseek-v4-1-flash-1017）不篡改 presence_penalty 与 reasoning_effort='medium'
            r_other = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-deepseek-v4-1-flash-1017',
                    'presence_penalty': 0.6,
                    'reasoning_effort': 'medium',
                    'messages': [{'role': 'user', 'content': 'hi'}],
                },
            )
            self.assertEqual(r_other.status_code, 200, r_other.text)
            self.assertEqual(seen[-1]['presence_penalty'], 0.6)
            self.assertEqual(seen[-1]['reasoning_effort'], 'medium')
            self.assertNotIn('thinking', seen[-1])

            # 4) 多模态 content 列表中 input_text -> text，且与图片并存的空文本块被剔除（全空时不删成 []）
            r_mm = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={
                    'model': 'sn-kimi-k3-1-pro',
                    'messages': [
                        {
                            'role': 'user',
                            'content': [
                                {'type': 'text', 'text': ''},
                                {'type': 'input_text', 'text': 'hello'},
                                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
                            ],
                        },
                        {
                            'role': 'assistant',
                            'content': 'ok',
                        },
                        {
                            'role': 'user',
                            'content': [
                                {'type': 'text', 'text': ''},
                                {'type': 'text', 'text': ''},
                            ],
                        },
                    ],
                },
            )
            self.assertEqual(r_mm.status_code, 200, r_mm.text)
            mm_msgs = seen[-1]['messages']
            self.assertEqual(
                mm_msgs[0]['content'],
                [
                    {'type': 'text', 'text': 'hello'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
                ],
            )
            self.assertEqual(mm_msgs[2]['content'], [{'type': 'text', 'text': ''}], '全空文本块至少保留一块，不删成空数组')

    def test_auto_stream_models_routes_kimi_to_v2_with_fallback_while_deepseek_stays_v1(self) -> None:
        def make_v2_sse() -> httpx.Response:
            chunks = [
                b'data: {"id":"v2-1","object":"chat.completion.chunk","created":1,"model":"sn-kimi-k3-1-pro",'
                b'"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n',
                b'data: {"id":"v2-1","object":"chat.completion.chunk","created":1,"model":"sn-kimi-k3-1-pro",'
                b'"choices":[{"index":0,"delta":{"content":"native-v2"},"finish_reason":null}]}\n\n',
                b'data: {"id":"v2-1","object":"chat.completion.chunk","created":1,"model":"sn-kimi-k3-1-pro",'
                b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                b'data: [DONE]\n\n',
            ]

            async def gen():
                for c in chunks:
                    yield c

            return httpx.Response(200, headers={'content-type': 'text/event-stream; charset=utf-8'}, content=gen())

        v2_ok = mock.AsyncMock(side_effect=lambda _tok, _pl: make_v2_sse())
        v1_mock = mock.AsyncMock(return_value=(200, COMPLETION))

        with mock.patch.object(config, 'XHX_AUTO_STREAM_MODELS', 'kimi-k3'), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhx, 'chat_v2_open', v2_ok), \
                mock.patch.object(xhx, 'chat_v1', v1_mock):
            # 1) 命中 XHX_AUTO_STREAM_MODELS 的 kimi-k3 流式请求自动走 chat_v2_open 真流
            r_kimi = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'stream': True,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
            self.assertEqual(r_kimi.status_code, 200, r_kimi.text)
            self.assertIn(b'native-v2', r_kimi.content)
            self.assertEqual(v2_ok.await_count, 1)
            v1_mock.assert_not_awaited()

            # 2) 同环境下未命中的 sn-deepseek-v4-1-flash-1017 流式请求仍直走 chat_v1
            r_ds = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-deepseek-v4-1-flash-1017', 'stream': True,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
            self.assertEqual(r_ds.status_code, 200, r_ds.text)
            self.assertEqual(_frames(r_ds.content)[-1], '[DONE]')
            self.assertEqual(v2_ok.await_count, 1, 'deepseek 不应触发 chat_v2_open')
            self.assertEqual(v1_mock.await_count, 1)

        # 3) 当 kimi-k3 走 v2 遭遇 200109 账号受限时，自动无感降级到 chat_v1 合成流
        def make_200109() -> httpx.Response:
            return httpx.Response(
                400,
                headers={'content-type': 'application/json'},
                content=json.dumps({
                    'error': {'message': '检测到异常调用或非官方客户端访问，账号已临时限制使用 [200109]'},
                }).encode('utf-8'),
            )

        v2_blocked = mock.AsyncMock(side_effect=lambda _tok, _pl: make_200109())
        v1_fallback = mock.AsyncMock(return_value=(200, COMPLETION))
        with mock.patch.object(config, 'XHX_AUTO_STREAM_MODELS', 'kimi-k3'), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='v1'), \
                mock.patch.object(xhx, 'chat_v2_open', v2_blocked), \
                mock.patch.object(xhx, 'chat_v1', v1_fallback):
            r_fb = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {self.key}'},
                json={'model': 'sn-kimi-k3-1-pro', 'stream': True,
                      'messages': [{'role': 'user', 'content': 'hi'}]},
            )
        self.assertEqual(r_fb.status_code, 200, r_fb.text)
        self.assertEqual(_frames(r_fb.content)[-1], '[DONE]')
        self.assertGreaterEqual(v2_blocked.await_count, 1)
        self.assertEqual(v1_fallback.await_count, 1, '所有候选账号 v2 受限后必须降级 chat_v1 成功返回')

    def test_wrap_v2_sse_emits_keepalive_on_line_boundary_and_releases_account(self) -> None:
        acct = xhxaccounts.pick(set(), 'sn-kimi-k3-1-pro')
        self.assertIsNotNone(acct)
        aid = acct['id']
        self.assertEqual(xhxaccounts._in_flight.get(aid, 0), 1)

        closed = False
        finished_cb = 0

        class _SlowV2Resp:
            status_code = 200
            headers = {'content-type': 'text/event-stream; charset=utf-8'}

            async def aiter_raw(self):
                # 首包前静默超过心跳间隔（at_line_start=True -> 应产出 keep-alive）
                await asyncio.sleep(0.08)
                yield (
                    b'data: {"id":"v2-hb","object":"chat.completion.chunk","created":1,'
                    b'"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n'
                )
                # 完整换行帧后再次静默超过心跳间隔（at_line_start=True -> 应再次产出 keep-alive）
                await asyncio.sleep(0.08)
                yield (
                    b'data: {"id":"v2-hb","object":"chat.completion.chunk","created":1,'
                    b'"choices":[{"index":0,"delta":{"content":"done"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                )

            async def aclose(self) -> None:
                nonlocal closed
                closed = True

        def on_finish() -> None:
            nonlocal finished_cb
            finished_cb += 1

        async def consume() -> list[bytes]:
            wrapped = xhxupstream._wrap_v2_sse(
                _SlowV2Resp(), aid, xhxaccounts.label(acct), on_clean_finish=on_finish,  # type: ignore[arg-type]
            )
            out: list[bytes] = []
            try:
                async for chunk in wrapped.aiter_bytes():
                    out.append(chunk)
            finally:
                await wrapped.aclose()
            return out

        with mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.03):
            chunks = _run(consume())

        raw = b''.join(chunks)
        self.assertGreaterEqual(raw.count(b': keep-alive\n\n'), 2, f'静默期应产出至少 2 个心跳帧：{raw!r}')
        frames = _frames(raw)
        self.assertEqual(frames[-1], '[DONE]')
        self.assertEqual(frames[1]['choices'][0]['delta']['content'], 'done')
        self.assertTrue(closed, '流结束后必须关闭底层响应')
        self.assertEqual(finished_cb, 1, '正常读完应触发 on_clean_finish')
        self.assertEqual(xhxaccounts._in_flight.get(aid, 0), 0, '流结束后必须释放账号在途计数')

    def test_wrap_v2_sse_never_injects_keepalive_mid_line(self) -> None:
        acct = xhxaccounts.pick(set(), 'sn-kimi-k3-1-pro')
        self.assertIsNotNone(acct)
        aid = acct['id']

        class _SplitLineV2Resp:
            status_code = 200
            headers = {'content-type': 'text/event-stream; charset=utf-8'}

            async def aiter_raw(self):
                # 第一个 TCP 分片停在一行 JSON 半中间（不以 \n 结尾）
                yield b'data: {"id":"v2-split","object":"chat.completion.chunk","choices":[{"index":0,"delta":'
                # 半行中间暂停超过 2 个心跳周期：at_line_start=False，绝不能插入 : keep-alive\n\n！
                await asyncio.sleep(0.09)
                yield b'{"content":"intact-json"},"finish_reason":null}]}\n\n'
                # 行完整结束后暂停超过心跳周期：此时处于行首边界，允许发心跳
                await asyncio.sleep(0.08)
                yield (
                    b'data: {"id":"v2-split","object":"chat.completion.chunk",'
                    b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                )

            async def aclose(self) -> None:
                return None

        async def consume() -> bytes:
            wrapped = xhxupstream._wrap_v2_sse(
                _SplitLineV2Resp(), aid, xhxaccounts.label(acct),  # type: ignore[arg-type]
            )
            buf = bytearray()
            try:
                async for chunk in wrapped.aiter_bytes():
                    buf.extend(chunk)
            finally:
                await wrapped.aclose()
            return bytes(buf)

        with mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.03):
            raw = _run(consume())

        # 1) 完整行之后的静默期确实产出了心跳帧
        self.assertIn(b': keep-alive\n\n', raw)
        # 2) 半行分片未被心跳帧劈开，所有 data: 行 JSON 100% 完整可解析
        parsed_frames = _frames(raw)
        self.assertEqual(parsed_frames[-1], '[DONE]')
        self.assertEqual(parsed_frames[0]['choices'][0]['delta']['content'], 'intact-json')
        self.assertEqual(parsed_frames[1]['choices'][0]['finish_reason'], 'stop')
        self.assertEqual(xhxaccounts._in_flight.get(aid, 0), 0)

    def test_wrap_v2_sse_early_close_cancels_pending_read_and_releases_account(self) -> None:
        acct = xhxaccounts.pick(set(), 'sn-kimi-k3-1-pro')
        self.assertIsNotNone(acct)
        aid = acct['id']
        closed = False
        finished_cb = 0

        class _HangingV2Resp:
            status_code = 200
            headers = {'content-type': 'text/event-stream; charset=utf-8'}

            async def aiter_raw(self):
                await asyncio.sleep(10.0)
                yield b'data: [DONE]\n\n'

            async def aclose(self) -> None:
                nonlocal closed
                closed = True

        def on_finish() -> None:
            nonlocal finished_cb
            finished_cb += 1

        async def consume_first_and_abort() -> bytes:
            wrapped = xhxupstream._wrap_v2_sse(
                _HangingV2Resp(), aid, xhxaccounts.label(acct), on_clean_finish=on_finish,  # type: ignore[arg-type]
            )
            first = b''
            try:
                async for chunk in wrapped.aiter_bytes():
                    first = chunk
                    break
            finally:
                await wrapped.aclose()
            return first

        with mock.patch.object(xhxupstream, 'HEARTBEAT_EVERY', 0.03):
            got = _run(consume_first_and_abort())

        self.assertEqual(got, b': keep-alive\n\n')
        self.assertTrue(closed, '提前断开时必须关闭上游响应')
        self.assertEqual(finished_cb, 0, '中途断开不应触发 on_clean_finish')
        self.assertEqual(xhxaccounts._in_flight.get(aid, 0), 0, '中途断开必须正常释放账号')


if __name__ == '__main__':
    unittest.main()
