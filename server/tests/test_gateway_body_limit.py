"""请求体上限的回归（本端配置 + 读取时强制截断）。

漏洞背景：只看 `Content-Length` 判断大小时，分块传输缺头、或伪造偏小的头，
超大请求体仍会被整段读进内存（正是上限要防的内存耗尽）。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import os
from unittest import mock
import unittest

from starlette.requests import Request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.routers import gateway  # noqa: E402


def _reset_cache() -> None:
    gateway._BODY_LIMIT_SOURCE['value'] = ''


def _request(body: bytes, headers: dict | None = None) -> Request:
    scope = {
        'type': 'http',
        'method': 'POST',
        'path': '/v1/chat/completions',
        'headers': [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent = {'done': False}

    async def receive():
        if sent['done']:
            return {'type': 'http.disconnect'}
        sent['done'] = True
        return {'type': 'http.request', 'body': body, 'more_body': False}

    return Request(scope, receive)


class BodyLimitResolution(unittest.TestCase):
    """上限只由本端决定：默认 32 MB，`WB_GATEWAY_MAX_BODY_MB` 可调。"""

    def tearDown(self) -> None:
        _reset_cache()

    def test_default_is_32mb(self) -> None:
        self.assertEqual(gateway.DEFAULT_MAX_BODY_MB, int(os.environ.get('WB_GATEWAY_MAX_BODY_MB') or 32))
        self.assertEqual(gateway.max_body_bytes(), gateway.DEFAULT_MAX_BODY_MB * 1024 * 1024)

    def test_source_marks_env_override(self) -> None:
        with mock.patch.dict(os.environ, {'WB_GATEWAY_MAX_BODY_MB': '64'}):
            gateway.max_body_bytes()
            self.assertEqual(gateway._BODY_LIMIT_SOURCE['value'], 'env')
        with mock.patch.dict(os.environ, {'WB_GATEWAY_MAX_BODY_MB': ''}):
            gateway.max_body_bytes()
            self.assertEqual(gateway._BODY_LIMIT_SOURCE['value'], '')


class BodyLimitEnforcement(unittest.TestCase):
    """大小校验必须落在实际读取上，而不只是信任 Content-Length。"""

    def setUp(self) -> None:
        # 设为 1 MiB，便于构造超限体
        self._orig = gateway.DEFAULT_MAX_BODY_MB
        gateway.DEFAULT_MAX_BODY_MB = 1
        _reset_cache()
        self.big = json.dumps(
            {'model': 'x', 'messages': [{'role': 'user', 'content': 'a' * (2 * 1024 * 1024)}]}
        ).encode()
        self.small = json.dumps({'model': 'x', 'messages': []}).encode()

    def tearDown(self) -> None:
        gateway.DEFAULT_MAX_BODY_MB = self._orig
        _reset_cache()

    def _read(self, body: bytes, headers: dict | None = None):
        return asyncio.run(gateway._read_json_body(_request(body, headers)))

    def test_too_large_with_content_length(self) -> None:
        _, err = self._read(self.big, {'content-length': str(len(self.big))})
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 413)

    def test_too_large_without_content_length(self) -> None:
        """分块/缺头时原先可绕过，现在必须也拦。"""
        _, err = self._read(self.big, {})
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 413)

    def test_too_large_with_forged_content_length(self) -> None:
        """伪造偏小的 Content-Length 不能绕过。"""
        _, err = self._read(self.big, {'content-length': '100'})
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 413)

    def test_small_body_passes(self) -> None:
        body, err = self._read(self.small, {'content-length': str(len(self.small))})
        self.assertIsNone(err)
        self.assertIsInstance(body, dict)

    def test_non_json_is_400(self) -> None:
        _, err = self._read(b'not json', {'content-length': '8'})
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 400)

    def test_non_object_is_400(self) -> None:
        raw = json.dumps([1, 2, 3]).encode()
        _, err = self._read(raw, {'content-length': str(len(raw))})
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 400)

    def test_error_message_has_guidance(self) -> None:
        """报错要说清怎么改，而不是只丢一个 413。"""
        _, err = self._read(self.big, {})
        msg = json.loads(err.body)['error']['message']
        self.assertIn('上限', msg)
        self.assertIn('WB_GATEWAY_MAX_BODY_MB', msg,
                      '要指出本网关自己的环境变量')


if __name__ == '__main__':
    unittest.main()
