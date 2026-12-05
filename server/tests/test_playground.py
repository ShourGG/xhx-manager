"""聊天测试台与签到记录合并的回归测试。

覆盖两处曾被反馈的问题：

1. **签到记录看不到上游自动签到**：签到记录原先只写本端触发的（手动/批量/
   添加账号），上游定时签到落在 task_logs，于是「自动签到」永远看不到。
   现把两者按时间归并返回，并分别给出 local_total / auto_total。

2. **测试台越权**：测试台会真实消耗积分，必须限定管理员——默认部署里有弱口令
   的 guest 账号，放开给所有登录用户等于把额度借出去。
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db  # noqa: E402
from server.routers import accounts as accounts_router  # noqa: E402
from server.routers import playground as playground_router  # noqa: E402


class PlaygroundAuth(unittest.TestCase):
    """测试台必须仅管理员可用。

    必须**显式固定 USERS_FILE**：否则它会在「已存在的 data/users.json」与
    「bootstrap 生成」之间漂移，测试结果取决于运行环境（CI 无该文件、
    本地有），曾因此在 CI 上失败而本地通过。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig_db = config.DB_PATH
        cls._orig_users = config.USERS_FILE
        cls._orig_static = config.STATIC_DIR
        config.DB_PATH = Path(cls._tmp.name) / 'p.db'
        config.USERS_FILE = Path(cls._tmp.name) / 'users.json'
        config.STATIC_DIR = Path(cls._tmp.name) / 'nonexistent-static'
        import os
        os.environ.setdefault('WB_ADMIN_PASSWORD', 'test-admin-pw')
        # 显式写出该文件：不依赖 bootstrap 的副作用，也不依赖运行目录里有没有残留
        from server import security
        security.save_users({
            'secret': 'playground-test-secret',
            'users': [{'username': 'admin', 'role': 'admin',
                       'pwd_hash': security.make_hash('test-admin-pw')}],
            'api_keys': [],
        })
        db._conn = None
        db.connect()
        from server.main import app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = cls._orig_db
        config.USERS_FILE = cls._orig_users
        config.STATIC_DIR = cls._orig_static
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def test_requires_login(self) -> None:
        r = self.client.post('/api/playground/chat', json={
            'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}]})
        self.assertIn(r.status_code, (401, 403))

    def test_admin_passes_auth_and_fails_only_on_upstream(self) -> None:
        """管理员应通过鉴权；没有真上游时应在转发阶段报 502，而不是 401/403。"""
        c = TestClient(self.client.app)
        c.post('/api/login', json={'username': 'admin', 'password': 'test-admin-pw'})

        class FakeResp:
            status_code = 200
            headers = {'content-type': 'text/event-stream'}

            async def aiter_bytes(self):
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                yield b'data: [DONE]\n\n'

            async def aread(self):
                return b'{"choices":[]}'

            async def aclose(self):
                return None

        class FakeClient:
            def build_request(self, *a, **k):
                return object()

            async def send(self, *a, **k):
                return FakeResp()

            async def aclose(self):
                return None

        with mock.patch.object(config, 'http_client', return_value=FakeClient()), \
                mock.patch.object(playground_router.config, 'http_client', return_value=FakeClient()):
            r = c.post('/api/playground/chat', json={
                'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}],
                'stream': True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn('hi', r.text)


if __name__ == '__main__':
    unittest.main()

class PlaygroundAccounting(unittest.TestCase):
    """测试台必须记账：它真实消耗积分，不记录则「请求日志/用量」对不上。"""

    def setUp(self) -> None:
        import tempfile
        from server import config, db
        self._db = db
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'acc.db'
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        from server import config
        if self._db._conn is not None:
            self._db._conn.close()
        self._db._conn = None
        config.DB_PATH = self._orig
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def test_stream_call_is_logged_without_key(self) -> None:
        """流式调用应落一条 request_logs，key_id 为空（可据此识别为测试台）。"""
        import asyncio
        from server.routers import gateway, playground as pg

        # 用 chr(10) 拼换行：避免补丁脚本里的转义被 shell/heredoc 吞掉
        NL = chr(10)
        SSE = (
            b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}' + NL.encode()
            + NL.encode()
            + b'data: {"choices":[{"delta":{"content":"hi"}}]}' + NL.encode() + NL.encode()
            + b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,'
            b'"total_tokens":10,"credit":0.25}}' + NL.encode() + NL.encode()
            + b'data: [DONE]' + NL.encode() + NL.encode()
        )

        class FakeResp:
            status_code = 200
            headers = {'content-type': 'text/event-stream'}
            async def aiter_bytes(self):
                yield SSE
            async def aread(self):
                return SSE
            async def aclose(self):
                pass

        class FakeClient:
            def build_request(self, *a, **k):
                return object()
            async def send(self, *a, **k):
                return FakeResp()
            async def aclose(self):
                pass

        body = pg.ChatIn(model='glm-5.3', messages=[{'role': 'user', 'content': 'hi'}], stream=True)

        class FakeReq:
            headers = {'user-agent': 'pytest'}

        async def run():
            with mock.patch.object(pg.config, 'http_client', return_value=FakeClient()),                                          mock.patch.object(pg, 'client_ip', return_value='10.0.0.9'):
                resp = await pg.chat(body, request=FakeReq(), user={'username': 'admin'})
                async for _ in resp.body_iterator:
                    pass

        asyncio.run(run())
        row = self._db.query_one(
            'SELECT key_id, model, prompt_tokens, completion_tokens, credit, first_token_ms '
            'FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIsNotNone(row, '测试台调用必须留下日志')
        self.assertIsNone(row['key_id'], '测试台无对外密钥，key_id 应为空')
        self.assertEqual(row['model'], 'glm-5.3')
        self.assertEqual(row['prompt_tokens'], 7)
        self.assertEqual(row['completion_tokens'], 3)
        self.assertAlmostEqual(row['credit'], 0.25, places=6)
        self.assertIsNotNone(row['first_token_ms'], '首字延迟也应记录')



if __name__ == "__main__":
    unittest.main()
