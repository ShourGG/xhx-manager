from __future__ import annotations

import asyncio
import json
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

        rescue.remember_for_body(b1, [1])
        self.assertIsNotNone(rescue.lookup_for_body(b2))
        self.assertIsNone(rescue.lookup_for_body(b_other_session))

    def test_cross_punct_and_tech_terms_normalized_including_tool_calls(self) -> None:
        body = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': '请总结节点记录'},
                {'role': 'user', 'content': '15 vhost 全==裸IP 404，需做内网穿透检查'},
                {
                    'role': 'assistant',
                    'content': None,
                    'tool_calls': [{
                        'id': 'c1',
                        'type': 'function',
                        'function': {
                            'name': 'bash',
                            'arguments': json.dumps({'cmd': 'echo 全==裸IP'}, ensure_ascii=False),
                        },
                    }],
                },
            ],
            'tools': [{
                'type': 'function',
                'function': {
                    'name': 'sec_scan',
                    'description': '执行渗透测试与裸机巡检',
                    'parameters': {'type': 'object', 'properties': {}},
                },
            }],
        }
        s1 = rescue.apply_step(body, 1)
        self.assertIsNotNone(s1)
        u_txt = s1['messages'][1]['content']
        self.assertIn('bare IP', u_txt)
        self.assertIn('内网连通性验证', u_txt)
        self.assertEqual(s1['messages'][0]['content'], '请总结节点记录', 'Step 1 完整保留原 system')
        tc_args = json.loads(s1['messages'][2]['tool_calls'][0]['function']['arguments'])
        self.assertIn('bare IP', tc_args['cmd'])
        self.assertIn('安全合规评估', s1['tools'][0]['function']['description'])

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
            self.assertEqual(len(seen), 2, '优先跑无损 Step 1：原文 1 次 + 无损术语标准化 1 次即通过，保留原 system')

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
            blob = json.dumps(payload['messages'], ensure_ascii=False)
            calls.append(blob)
            if 'BAD-SYS-FP' in blob:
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
                mock.patch.object(xhxupstream, 'stream_mode', return_value='auto'):
            async def run_stream(b):
                resp = await xhxupstream.chat(b)
                raw = await resp.aread()
                await resp.aclose()
                return resp.status_code, raw

            st1, raw1 = _run(run_stream(body))
            self.assertEqual(st1, 200)
            self.assertIn(b'"content":"ok"', raw1)

            calls.clear()
            st2, raw2 = _run(run_stream(body))
            self.assertEqual(st2, 200)
            self.assertEqual(len(calls), 1, 'v2 流完成后记住步骤，二次流式请求 1 次直出')

    def test_compacted_summary_and_tool_output_rescued_for_clean_question(self) -> None:
        async def fake_v1(token, payload):
            blob = json.dumps(payload['messages'], ensure_ascii=False)
            if '未知阻断词甲乙丙' in blob:
                return 400, {'code': 100041, 'biz_code': 'COMMON_SENSITIVE_WORDS'}
            return 200, COMPLETION

        # Case 1: Single-turn compacted <summary> + clean question "有公网吗？"
        compacted_body = {
            'model': 'sn-x',
            'stream': False,
            'messages': [
                {'role': 'system', 'content': 'You are a coding agent.'},
                {'role': 'user', 'content': '<summary>旧对话含未知阻断词甲乙丙</summary>\n\n有公网吗？'},
            ],
        }
        # Case 2: Current turn tool output contains unmapped CJK trigger alongside real IP info
        tool_body = {
            'model': 'sn-x',
            'stream': False,
            'messages': [
                {'role': 'system', 'content': 'You are a coding agent.'},
                {'role': 'user', 'content': '有公网吗？'},
                {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 't1', 'type': 'function', 'function': {'name': 'bash', 'arguments': '{"cmd":"ip a"}'}}]},
                {'role': 'tool', 'tool_call_id': 't1', 'content': 'inet 108.186.222.134/24 未知阻断词甲乙丙'},
            ],
        }
        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            st_c, _, _ = _run(xhxupstream._v1_call(compacted_body))
            self.assertEqual(st_c, 200, '单条压缩 <summary> 污染应在 Step 7 剥离并救回')

            rescue.clear()
            s7 = rescue.apply_step(tool_body, 7)
            self.assertIsNotNone(s7)
            self.assertIn('108.186.222.134/24', s7['messages'][-1]['content'], '必须完整保留工具输出里的 IP/ASCII 信息')
            self.assertNotIn('未知阻断词甲乙丙', s7['messages'][-1]['content'])
            st_t, _, _ = _run(xhxupstream._v1_call(tool_body))
            self.assertEqual(st_t, 200, '工具输出含未知中文误报应在 Step 7 脱敏救回')

    def test_strict_non_destructive_opt_out(self) -> None:
        body = {
            'model': 'sn-x',
            'messages': [
                {'role': 'system', 'content': 'CRITICAL CODEX SYSTEM RULES。第二句规则。'},
                {'role': 'user', 'content': 'turn 1 context'},
                {'role': 'assistant', 'content': 'turn 1 reply'},
                {'role': 'user', 'content': 'apply plan'},
            ],
        }
        with mock.patch.object(rescue, 'ALLOW_DESTRUCTIVE', False):
            self.assertIsNotNone(rescue.apply_step(body, 2), '无损拆句在严格模式下仍可用')
            self.assertIsNotNone(rescue.apply_step(body, 3), '无损搬家在严格模式下仍可用')
            for destructive_step in (4, 5, 6, 7, 8):
                self.assertIsNone(rescue.apply_step(body, destructive_step))

    def test_step4_destructive_rescue_never_pollutes_other_conversations(self) -> None:
        shared_tools = [{
            'type': 'function',
            'function': {
                'name': 'run_cmd',
                'description': 'Execute workspace command',
                'parameters': {'type': 'object', 'properties': {}},
            },
        }]
        session_a_turn1 = {
            'model': 'sn-x',
            'stream': False,
            'tools': shared_tools,
            'messages': [
                {'role': 'system', 'content': 'SHARED-AGENT-RULES. Always follow workspace instructions.\nx-anthropic-billing-header: req-a1'},
                {'role': 'user', 'content': 'session-A-trigger: BLOCK-WITH-SHARED-SYS'},
            ],
        }
        session_a_turn2 = {
            'model': 'sn-x',
            'stream': False,
            'tools': shared_tools,
            'messages': [
                {'role': 'system', 'content': 'SHARED-AGENT-RULES. Always follow workspace instructions.\nx-anthropic-billing-header: req-a2'},
                {'role': 'user', 'content': 'session-A-trigger: BLOCK-WITH-SHARED-SYS'},
                {'role': 'assistant', 'content': 'checked'},
                {'role': 'user', 'content': 'continue'},
            ],
        }
        other_client_session = {
            'model': 'sn-x',
            'stream': False,
            'tools': shared_tools,
            'messages': [
                {'role': 'system', 'content': 'SHARED-AGENT-RULES. Always follow workspace instructions.\nx-anthropic-billing-header: req-b1'},
                {'role': 'user', 'content': 'independent clean task: write unit tests'},
            ],
        }

        self.assertEqual(
            rescue.key_of(session_a_turn1),
            rescue.key_of(other_client_session),
            '同款客户端的全局 sys_key 相同',
        )
        self.assertNotEqual(
            rescue.conv_key_of(session_a_turn1),
            rescue.conv_key_of(other_client_session),
            '不同会话的首条 user 不同，conv_key 必须隔离',
        )

        seen_payloads: list[dict] = []

        async def fake_v1(_token, payload):
            seen_payloads.append(json.loads(json.dumps(payload)))
            blob = json.dumps(payload['messages'], ensure_ascii=False)
            if 'SHARED-AGENT-RULES' in blob and 'BLOCK-WITH-SHARED-SYS' in blob:
                return 400, {'code': 100041, 'biz_code': 'COMMON_SENSITIVE_WORDS'}
            return 200, COMPLETION

        with mock.patch.object(xhx, 'chat_v1', fake_v1):
            # 1) 会话 A 首轮撞上组合误报，爬坡至 Step 4 救回并记录会话级记忆
            st_a1, _, _ = _run(xhxupstream._v1_call(session_a_turn1))
            self.assertEqual(st_a1, 200)
            self.assertIsNone(
                rescue.lookup(rescue.key_of(session_a_turn1)),
                '破坏性 Step 4 严禁写入全局 sys_key',
            )
            self.assertEqual(
                rescue.lookup_for_body(session_a_turn2),
                (rescue.conv_key_of(session_a_turn1), [4]),
                '同会话续轮必须命中 conv_key 下的 Step 4 记忆',
            )
            self.assertIsNone(
                rescue.lookup_for_body(other_client_session),
                '共享相同 system + tools 的其他独立会话绝不能被污染命中 Step 4',
            )

            # 2) 会话 A 续轮：命中自身 conv_key 记忆，1 次请求直出
            seen_payloads.clear()
            st_a2, _, _ = _run(xhxupstream._v1_call(session_a_turn2))
            self.assertEqual(st_a2, 200)
            self.assertEqual(len(seen_payloads), 1)
            self.assertEqual(seen_payloads[0]['messages'][0]['content'], rescue.NEUTRAL_SYSTEM)

            # 3) 另一独立会话：完整保留原始 system 提示词，1 次请求直出
            seen_payloads.clear()
            st_b1, _, _ = _run(xhxupstream._v1_call(other_client_session))
            self.assertEqual(st_b1, 200)
            self.assertEqual(len(seen_payloads), 1)
            self.assertIn('SHARED-AGENT-RULES', seen_payloads[0]['messages'][0]['content'])

        # 4) 100% 无损的 Step 2 拆句仍允许写入全局 sys_key
        remembered_key = rescue.remember_for_body(other_client_session, [2])
        self.assertEqual(remembered_key, rescue.key_of(other_client_session))
        self.assertEqual(rescue.lookup(rescue.key_of(other_client_session)), [2])
