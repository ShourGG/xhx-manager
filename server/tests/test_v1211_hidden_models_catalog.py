"""v1.2.11 回归测试：透出小浣熊官方 visible=false 隐藏模型与面板模型中心展示修复。"""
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

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, main as server_main, security  # noqa: E402
from server.services import modelcatalog, xhx, xhxaccounts  # noqa: E402


def _jwt(sub: str = 'pu-u1', exp: int | None = None) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')

    return f"{enc({'alg': 'HS256'})}.{enc({'sub': sub, 'exp': exp or int(time.time()) + 30 * 86400})}.sig"


def _sample_upstream_catalog() -> dict:
    return {
        'categories': [
            {
                'name': 'flagship',
                'default_model': 'sn-kimi-k3-1-pro',
                'default_models': {'coding': 'sn-qwen3-coder', 'empty': ''},
                'models': [
                    {
                        'model_name': 'sn-hidden-first',
                        'description': 'Hidden First Model',
                        'visible': False,
                        'tags': ['vision'],
                        'billing_multiplier': 0.5,
                        'billing_category': 'standard',
                        'billing_status': 'active',
                        'billing_status_note': '',
                        'params': {
                            'context_window': 262144,
                            'max_tokens': 32768,
                            'raccoon_thinking': {
                                'supported': True,
                                'can_disable': False,
                                'default_level': 'level_4',
                                'display_levels': [
                                    {'value': 'level_2', 'label': 'Low'},
                                    {'value': 'level_4', 'label': 'High'},
                                ],
                            },
                        },
                    },
                    {
                        'model_name': 'sn-kimi-k3-1-pro',
                        'description': 'Kimi K3 Pro',
                        'visible': True,
                        'tags': ['vision'],
                        'billing_multiplier': 1,
                        'billing_effective_multiplier': 0,
                        'billing_category': 'promo',
                        'billing_status': 'limited_free',
                        'billing_status_note': '12月底前限免',
                        'params': {
                            'context_window': 262144,
                            'max_tokens': 65536,
                            'raccoon_thinking': {
                                'supported': True,
                                'can_disable': False,
                                'default_level': 'level_4',
                                'display_levels': [
                                    {'value': 'level_2', 'label': 'Low'},
                                    {'value': 'level_4', 'label': 'High'},
                                    {'value': 'level_5', 'label': 'Max'},
                                ],
                            },
                        },
                    },
                    {
                        'model_name': 'sn-qwen3-coder',
                        'description': 'Qwen3 Coder',
                        'visible': True,
                        'tags': [],
                        'billing_multiplier': 0.25,
                        'billing_category': 'standard',
                        'billing_status': 'normal',
                        'params': {
                            'context_window': 131072,
                            'max_tokens': 16384,
                            'raccoon_thinking': {
                                'supported': True,
                                'can_disable': True,
                                'default_level': 'level_3',
                                'display_levels': [
                                    {'value': 'level_3', 'label': 'Medium'},
                                ],
                            },
                        },
                    },
                    {
                        'model_name': 'sn-sensenova-hidden-free',
                        'description': 'SenseNova Hidden Free',
                        'visible': False,
                        'tags': [],
                        'billing_effective_multiplier': 0,
                        'billing_category': 'promo',
                        'billing_status': 'normal',
                        'billing_status_note': '内测免费',
                        'params': {
                            'context_window': 65536,
                            'max_tokens': 8192,
                        },
                    },
                ],
            },
        ],
    }


class _TempEnvTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = Path(self._tmp.name) / 'v1211.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'test-secret-v1211',
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('StrongPass1!')}],
            'api_keys': [],
        })
        xhxaccounts._in_flight.clear()
        modelcatalog.invalidate()

    def tearDown(self) -> None:
        asyncio.run(config.close_clients())
        modelcatalog.invalidate()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE = self._orig
        xhxaccounts._in_flight.clear()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _add_account(self, sub: str = 'u-v1211', name: str = '目录号') -> dict:
        acct = xhxaccounts.upsert_login(
            token='biz-' + sub,
            access_token=_jwt(sub),
            source='test',
            name=name,
        )
        return xhxaccounts.get(acct['id']) or acct


class HiddenModelsCatalogTest(_TempEnvTest):
    def test_config_defaults_and_xhx_model_catalog_hidden_and_defaults(self) -> None:
        self.assertEqual(config.APP_VERSION, '1.2.12')
        self.assertTrue(config.XHX_INCLUDE_HIDDEN_MODELS)

        raw = _sample_upstream_catalog()
        with mock.patch.object(xhx, '_call', mock.AsyncMock(return_value=raw)):
            # 默认开启：保留 visible=false 模型，并标注分类 default_model / default_models
            items_default = asyncio.run(xhx.model_catalog('tok'))
            self.assertEqual(
                [m['model_name'] for m in items_default],
                ['sn-hidden-first', 'sn-kimi-k3-1-pro', 'sn-qwen3-coder', 'sn-sensenova-hidden-free'],
            )
            by_name = {m['model_name']: m for m in items_default}
            self.assertTrue(by_name['sn-kimi-k3-1-pro'].get('is_default'))
            self.assertTrue(by_name['sn-qwen3-coder'].get('is_default'))
            self.assertFalse(by_name['sn-hidden-first'].get('is_default', False))
            # 不应污染上游原始 dict
            self.assertNotIn('is_default', raw['categories'][0]['models'][1])

            # 显式 include_hidden=False：过滤掉 visible=false
            items_visible_only = asyncio.run(xhx.model_catalog('tok', include_hidden=False))
            self.assertEqual(
                [m['model_name'] for m in items_visible_only],
                ['sn-kimi-k3-1-pro', 'sn-qwen3-coder'],
            )

            # 全局开关 XHX_INCLUDE_HIDDEN_MODELS=False 时自动过滤，且显式 include_hidden=True 可覆盖
            with mock.patch.object(config, 'XHX_INCLUDE_HIDDEN_MODELS', False):
                items_cfg_off = asyncio.run(xhx.model_catalog('tok'))
                self.assertEqual(
                    [m['model_name'] for m in items_cfg_off],
                    ['sn-kimi-k3-1-pro', 'sn-qwen3-coder'],
                )
                items_override = asyncio.run(xhx.model_catalog('tok', include_hidden=True))
                self.assertEqual(len(items_override), 4)

    def test_decorate_ordering_office_and_summarize(self) -> None:
        self._add_account()
        raw = _sample_upstream_catalog()
        with mock.patch.object(xhx, '_call', mock.AsyncMock(return_value=raw)):
            cat = asyncio.run(modelcatalog.catalog(force=True))

        self.assertEqual(cat['source'], 'xhx')
        models = cat['models']
        # 稳定排序：可见模型在前（原序）→ 隐藏模型在后（原序）→ Office 置底
        self.assertEqual(
            [m['id'] for m in models],
            [
                'sn-kimi-k3-1-pro',
                'sn-qwen3-coder',
                'sn-hidden-first',
                'sn-sensenova-hidden-free',
                xhx.OFFICE_MODEL,
            ],
        )
        by_id = {m['id']: m for m in models}

        kimi = by_id['sn-kimi-k3-1-pro']
        self.assertFalse(kimi['hidden'])
        self.assertTrue(kimi['is_default'])
        self.assertEqual(kimi['native_modality'], 'multimodal')
        self.assertEqual(kimi['native_modality_source'], 'xhx_model_catalog')
        self.assertTrue(kimi['supports_images'])
        self.assertEqual(kimi['credits'], 'x0')
        self.assertEqual(kimi['billing_status'], 'limited_free')
        self.assertEqual(kimi['billing_status_note'], '12月底前限免')
        self.assertIn('限时免费', kimi['tags'])
        self.assertNotIn('hidden', kimi['tags'])
        # can_disable=False 表示强制带思考同时出正文，不能标为 only_reasoning
        self.assertTrue(kimi['supports_reasoning'])
        self.assertFalse(kimi['reasoning_can_disable'])
        self.assertFalse(kimi['only_reasoning'])

        qwen = by_id['sn-qwen3-coder']
        self.assertFalse(qwen['hidden'])
        self.assertTrue(qwen['is_default'])
        self.assertEqual(qwen['native_modality'], 'text')
        self.assertEqual(qwen['native_modality_source'], 'xhx_model_catalog')
        self.assertFalse(qwen['supports_images'])
        self.assertEqual(qwen['credits'], 'x0.25')
        self.assertNotIn('限时免费', qwen['tags'])
        self.assertTrue(qwen['reasoning_can_disable'])
        self.assertFalse(qwen['only_reasoning'])

        hidden_vis = by_id['sn-hidden-first']
        self.assertTrue(hidden_vis['hidden'])
        self.assertEqual(hidden_vis['native_modality'], 'multimodal')
        self.assertIn('hidden', hidden_vis['tags'])
        self.assertNotIn('限时免费', hidden_vis['tags'])
        self.assertFalse(hidden_vis['only_reasoning'])

        hidden_free = by_id['sn-sensenova-hidden-free']
        self.assertTrue(hidden_free['hidden'])
        self.assertEqual(hidden_free['native_modality'], 'text')
        self.assertEqual(hidden_free['billing_status_note'], '内测免费')
        self.assertIn('hidden', hidden_free['tags'])
        self.assertIn('限时免费', hidden_free['tags'])

        office = by_id[xhx.OFFICE_MODEL]
        self.assertFalse(office['hidden'])
        self.assertEqual(office['billing_status_note'], '')
        self.assertEqual(office['native_modality'], 'text')
        self.assertEqual(office['native_modality_source'], 'office_v3')

        # 0.0 / '0' 倍率同样识别为限免，bool False 与 0.2 不得误判
        self.assertIn('限时免费', modelcatalog.decorate({'model_name': 'sn-z1', 'billing_multiplier': 0.0})['tags'])
        self.assertIn('限时免费', modelcatalog.decorate({'model_name': 'sn-z2', 'billing_multiplier': '0'})['tags'])
        self.assertNotIn('限时免费', modelcatalog.decorate({'model_name': 'sn-bool-check', 'billing_multiplier': False})['tags'])
        self.assertNotIn('限时免费', modelcatalog.decorate({'model_name': 'sn-paid', 'billing_multiplier': 0.2})['tags'])

        summary = modelcatalog.summarize(models)
        self.assertEqual(summary['total'], 5)
        self.assertEqual(summary['hidden'], 2)
        self.assertEqual(summary['free'], 2)

    def test_api_model_catalog_and_v1_models_include_hidden_and_visible(self) -> None:
        self._add_account()
        client = TestClient(server_main.app)
        admin_cookie = security.issue_token('admin', 'admin')
        api_key = keysvc.create_key('catalog-e2e')['key']

        with mock.patch.object(xhx, '_call', mock.AsyncMock(return_value=_sample_upstream_catalog())):
            client.cookies.set(config.COOKIE_NAME, admin_cookie)
            r_cat = client.get('/api/model-catalog?force=true')
            self.assertEqual(r_cat.status_code, 200, r_cat.text)
            payload = r_cat.json()
            ids = [m['id'] for m in payload['models']]
            self.assertEqual(
                ids,
                [
                    'sn-kimi-k3-1-pro',
                    'sn-qwen3-coder',
                    'sn-hidden-first',
                    'sn-sensenova-hidden-free',
                    xhx.OFFICE_MODEL,
                ],
            )
            self.assertEqual(payload['summary']['hidden'], 2)
            self.assertEqual(payload['summary']['free'], 2)

            r_v1 = client.get('/v1/models', headers={'Authorization': f'Bearer {api_key}'})
            self.assertEqual(r_v1.status_code, 200, r_v1.text)
            v1_ids = [m['id'] for m in r_v1.json()['data']]
            self.assertIn('sn-kimi-k3-1-pro', v1_ids)
            self.assertIn('sn-hidden-first', v1_ids)
            self.assertIn('sn-sensenova-hidden-free', v1_ids)
            self.assertIn(xhx.OFFICE_MODEL, v1_ids)


if __name__ == '__main__':
    unittest.main()
