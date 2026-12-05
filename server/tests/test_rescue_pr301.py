from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import httpx

from server.services import rescue, xhx, xhxupstream
from server.tests.test_xhx import _TempDb, COMPLETION


def _run(coro):
    return asyncio.run(coro)


class RescuePr301Test(_TempDb):
    def setUp(self) -> None:
        super().setUp()
        rescue.clear()
        self.acct = self._add('pu-rescue001', 'R1')

    def tearDown(self) -> None:
        rescue.clear()
        super().tearDown()

    def test_billing_header_stripped_and_session_isolated(self) -> None:
        b1 = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'SYS\nx-anthropic-billing-header: req-111\ntail'},
                {'role': 'user', 'content': 'session A'},
            ],
        }
        b2 = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'SYS\nx-anthropic-billing-header: req-999\ntail'},
                {'role': 'user', 'content': 'session A'},
                {'role': 'assistant', 'content': 'ok'},
                {'role': 'user', 'content': 'turn 2'},
            ],
        }
        b_other_session = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'SYS\ntail'},
                {'role': 'user', 'content': 'session B clean'},
            ],
        }
        self.assertEqual(rescue.key_of(b1), rescue.key_of(b2))
        self.assertEqual(rescue.conv_key_of(b1), rescue.conv_key_of(b2))
        self.assertNotEqual(rescue.conv_key_of(b1), rescue.conv_key_of(b_other_session))

        rescue.remember_for_body(b1, [2])
        self.assertIsNotNone(rescue.lookup_for_body(b2))
        self.assertIsNone(rescue.lookup_for_body(b_other_session))

    def test_cross_punct_and_tech_terms_normalized(self) -> None:
        body = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': '请总结节点记录'},
                {'role': 'user', 'content': '15 vhost 全==裸IP 404，需做内网穿透检查'},
            ],
        }
        s2 = rescue.apply_step(body, 2)
        self.assertIsNotNone(s2)
        u_txt = s2['messages'][1]['content']
        self.assertIn('bare IP', u_txt)
        self.assertIn('内网连通性验证', u_txt)
        self.assertEqual(s2['messages'][0]['content'], '请总结节点记录', 'Stage 2 保留原 system')

    def test_v1_upfront_replay_and_invalidation(self) -> None:
        seen = []
        block_all = False

        async def fake_v1(token, payload):
            msgs = payload['messages']
            u = msgs[-1]['content']
            seen.append((msgs[0]['content'], u))
            if block_all or '==裸IP' in u:
                return 400, {'code': 100041, 'biz_code': 'COMMON_SENSITIVE_WORDS', 'message': 'sensitive_words_error'}
            return 200, COMPLETION

        body = {
            'model': 'sn-x',
            'stream': False,
            'messages': [
                {'role': 'system', 'content': '压缩任务指令'},
                {'role': 'user', 'content': '15 vhost 全==裸IP 404'},
            ],
        }
        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            st1, _, _ = _run(xhxupstream._v1_call(body))
            self.assertEqual(st1, 200)
            self.assertEqual(len(seen), 2, '默认仅启用无损 step=2：原文 1 次 + 无损术语标准化 1 次即通过，绝不删改 system')

            seen.clear()
            body_turn2 = {
                **body,
                'messages': [*body['messages'], {'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': '继续检查==裸IP'}],
            }
            st2, _, _ = _run(xhxupstream._v1_call(body_turn2))
            self.assertEqual(st2, 200)
            self.assertEqual(len(seen), 1, '记忆命中必须 1 次调用直出，不再先撞 400')

            block_all = True
            seen.clear()
            st3, pl3, _ = _run(xhxupstream._v1_call(body_turn2))
            self.assertEqual(st3, 400)
            self.assertEqual(pl3['error']['code'], 'content_filter')
            self.assertIsNone(rescue.lookup_for_body(body_turn2), '失效后记忆必须被清除')

    def test_v2_native_stream_rescues_without_downgrading_to_v1(self) -> None:
        calls = []

        async def fake_v2_open(token, payload):
            sys_txt = payload['messages'][0]['content']
            calls.append(sys_txt)
            if 'BAD-SYS-FP' in sys_txt:
                return httpx.Response(
                    400,
                    headers={'content-type': 'application/json'},
                    content=b'{"code": 100041, "biz_code": "COMMON_SENSITIVE_WORDS"}',
                )
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream; charset=utf-8'},
                stream=xhxupstream._GenStream(xhxupstream._iter([
                    b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n',
                    b'data: [DONE]\n\n',
                ])),
            )

        body = {
            'model': 'sn-x',
            'stream': True,
            'messages': [
                {'role': 'system', 'content': 'BAD-SYS-FP'},
                {'role': 'user', 'content': 'hello'},
            ],
        }
        with mock.patch.object(xhx, 'chat_v2_open', fake_v2_open), \
                mock.patch.object(xhxupstream, 'stream_mode', return_value='auto'), \
                mock.patch.object(rescue, 'ALLOW_DESTRUCTIVE', True):
            async def run_stream(b):
                resp = await xhxupstream.chat(b)
                raw = await resp.aread()
                await resp.aclose()
                return resp.status_code, raw

            st1, raw1 = _run(run_stream(body))
            self.assertEqual(st1, 200)
            self.assertIn(b'"content":"ok"', raw1)
            self.assertEqual(len(calls), 2, 'v2 原文 400 后直接在 v2 Stage 1 救回，不降级 v1')

            calls.clear()
            st2, raw2 = _run(run_stream(body))
            self.assertEqual(st2, 200)
            self.assertEqual(len(calls), 1, 'v2 流完成后记住 Stage 1，二次流式请求 1 次直出')

    def test_default_mode_never_strips_system_prompt_or_history(self) -> None:
        body = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'CRITICAL CODEX SYSTEM RULES'},
                {'role': 'user', 'content': 'turn 1 context'},
                {'role': 'assistant', 'content': 'turn 1 reply'},
                {'role': 'user', 'content': 'apply plan'},
            ],
        }
        for destructive_step in (1, 3, 4, 5, 6):
            self.assertIsNone(rescue.apply_step(body, destructive_step),
                              f'默认模式下破坏性 step={destructive_step} 必须禁用，防止删 System / 删历史导致降智')
