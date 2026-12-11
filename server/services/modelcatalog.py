"""模型目录：小浣熊的模型清单（带显示名、上下文、最大输出、思考档位）。

数据来源：`/api/web/llm/v2/model_catalog`（用池里任一可用账号查询）。
缓存 5 分钟；失败时负缓存 60 秒，避免账号全失效时反复打上游。

对外接口保持与原实现一致（`catalog / cached_ids / fetch_ids_blocking /
summarize / invalidate / series_of`），网关、密钥页、模型中心直接复用。
`realm` 参数保留只为兼容旧调用点：小浣熊只有一个版本，一律按 cn 处理。
"""
from __future__ import annotations

import asyncio
import time

from .errtext import err_text
from . import xhx, xhxaccounts

_TTL_OK = 300
_TTL_FAIL = 60
SOURCE = 'xhx'

# 缓存按「版本」分槽是旧接口的形状（测试与调用方都按 _cache['cn'] 读）；
# 小浣熊只有一个版本，统一落在 'cn' 槽。
_cache: dict[str, dict] = {}


def _slot() -> dict:
    return _cache.setdefault('cn', {'at': 0.0, 'ttl': 0, 'payload': None})

_SERIES_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (('sensenova',), '商汤 SenseNova'),
    (('glm',), '智谱 GLM'),
    (('qwen',), '通义千问 Qwen'),
    (('deepseek',), 'DeepSeek'),
    (('kimi', 'moonshot'), 'Kimi'),
    (('minimax',), 'MiniMax'),
    (('raccoon', 'office'), '小浣熊'),
)

_LEVEL_LABEL = {'level_1': 'minimal', 'level_2': 'low', 'level_3': 'medium',
                'level_4': 'high', 'level_5': 'max'}


def series_of(model_id: str) -> str:
    mid = (model_id or '').lower()
    if mid.startswith('sn-'):
        mid = mid[3:]
    for prefixes, label in _SERIES_RULES:
        if mid.startswith(prefixes):
            return label
    return '其他'


def _int(v: object) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def office_entry() -> dict:
    """网页端办公模型：不在 llm 目录里，只能走 office/v3（纯文本），单独补进清单。"""
    return {
        'id': xhx.OFFICE_MODEL,
        'name': '小浣熊办公（office/v3）',
        'context_length': 0,
        'max_output_tokens': 0,
        'efforts': [],
        'default_effort': '',
        'series': series_of(xhx.OFFICE_MODEL),
        'description': '网页端办公文档模型，走 office/v3 原生流；只收纯文本，不支持图片与工具调用',
        'credits': '',
        'billing_category': '',
        'billing_status': '',
        'billing_status_note': '',
        'hidden': False,
        'vendor': '小浣熊',
        'tags': ['office'],
        'is_default': False,
        'supports_images': False,
        'native_modality': 'text',
        'native_modality_source': 'office_v3',
        'image_input_conflict': False,
        'image_input_sources': {},
        'supports_reasoning': False,
        'reasoning_can_disable': False,
        'supports_tool_call': False,
        'only_reasoning': False,
        'reasoning_summary': '',
    }


def decorate(raw: dict) -> dict:
    """小浣熊目录条目 → 模型中心统一形状。"""
    mid = str(raw.get('model_name') or '')
    params = raw.get('params') if isinstance(raw.get('params'), dict) else {}
    thinking = params.get('raccoon_thinking') if isinstance(params.get('raccoon_thinking'), dict) else {}
    levels = [lv for lv in (thinking.get('display_levels') or []) if isinstance(lv, dict)]
    efforts = []
    for lv in levels:
        name = _LEVEL_LABEL.get(str(lv.get('value') or ''), str(lv.get('label') or '').lower())
        if name and name not in efforts:
            efforts.append(name)
    default = _LEVEL_LABEL.get(str(thinking.get('default_level') or ''), '')
    is_hidden = raw.get('visible') is False
    raw_tags = [str(t) for t in (raw.get('tags') or []) if t]
    has_vision = 'vision' in raw_tags
    mult = raw.get('billing_effective_multiplier', raw.get('billing_multiplier'))
    credits = f'x{mult}' if mult not in (None, '') else ''
    billing_status = str(raw.get('billing_status') or '')
    is_free = (billing_status == 'limited_free') or (mult in (0, 0.0, '0') and not isinstance(mult, bool))
    tag_set = set(raw_tags)
    if is_free:
        tag_set.add('限时免费')
    if is_hidden:
        tag_set.add('hidden')
    return {
        'id': mid,
        'name': str(raw.get('description') or raw.get('name') or mid),
        'context_length': _int(params.get('context_window')),
        'max_output_tokens': _int(params.get('max_tokens')),
        'efforts': efforts,
        'default_effort': default if default in efforts else '',
        'series': series_of(mid),
        'description': str(raw.get('display_description') or ''),
        'credits': credits,
        'billing_category': str(raw.get('billing_category') or ''),
        'billing_status': billing_status,
        'billing_status_note': str(raw.get('billing_status_note') or ''),
        'hidden': is_hidden,
        'vendor': series_of(mid),
        'tags': sorted(tag_set),
        'is_default': bool(raw.get('is_default')),
        'supports_images': has_vision,
        'native_modality': 'multimodal' if has_vision else 'text',
        'native_modality_source': 'xhx_model_catalog',
        'image_input_conflict': False,
        'image_input_sources': {'xhx_tags': has_vision},
        'supports_reasoning': bool(thinking.get('supported')),
        'reasoning_can_disable': bool(thinking.get('can_disable')),
        'supports_tool_call': True,
        'only_reasoning': False,
        'reasoning_summary': '',
    }


async def catalog(realm: str = 'cn', force: bool = False) -> dict:
    now = time.time()
    slot = _slot()
    if not force and slot['payload'] is not None and now - slot['at'] < slot['ttl']:
        out = dict(slot['payload'])
        out['cached'] = True
        out['cache_age'] = int(now - slot['at'])
        return out
    result = await _build()
    slot.update({'at': now, 'ttl': _TTL_OK if result.get('source') == SOURCE else _TTL_FAIL,
                 'payload': result})
    return dict(result, cached=False, cache_age=0)


async def _build() -> dict:
    errors: list[str] = []
    try:
        accounts = xhxaccounts.candidates()
    except Exception as exc:  # noqa: BLE001
        accounts = []
        errors.append(f'读取账号失败: {err_text(exc)}')
    if not accounts:
        errors.append('没有可用的小浣熊账号')
    for acct in accounts[:3]:
        try:
            items = await xhx.model_catalog(acct['token'])
        except Exception as exc:  # noqa: BLE001
            errors.append(f'{xhxaccounts.label(acct)}: {err_text(exc)}')
            if isinstance(exc, xhx.XhxError):
                kind = xhx.classify_failure(exc.status, exc.payload)
                if kind == 'auth':
                    xhxaccounts.mark_failure(acct['id'], kind, str(exc))
            continue
        models = [decorate(m) for m in items if m.get('model_name')]
        if models:
            models.sort(key=lambda m: 1 if m.get('hidden') else 0)
            models.append(office_entry())
            return {'models': models, 'source': SOURCE,
                    'source_label': '小浣熊模型目录', 'via': xhxaccounts.label(acct),
                    'errors': errors}
        errors.append(f'{xhxaccounts.label(acct)}: 模型目录为空')
    return {'models': [], 'source': 'none', 'source_label': '暂无可用的模型数据来源',
            'via': '', 'errors': errors}


def invalidate(realm: str | None = None) -> None:
    _cache.clear()


def cached_ids(realm: str = 'cn') -> set[str] | None:
    """缓存里的模型 id；没有可用缓存时返回 None（只读缓存，不发网络请求）。"""
    payload = (_cache.get('cn') or {}).get('payload')
    models = (payload or {}).get('models') if isinstance(payload, dict) else None
    if not models:
        return None
    return {str(m.get('id') or '') for m in models if isinstance(m, dict) and m.get('id')}


def fetch_ids_blocking(realm: str = 'cn') -> dict:
    """同步桥：给跑在线程池里的同步路由用（见原实现说明）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return {'models': [], 'source': 'none', 'source_label': '', 'via': '',
                'errors': ['当前上下文已有事件循环，未实时拉取模型清单']}
    return asyncio.run(catalog(realm))


def summarize(models: list[dict]) -> dict:
    ids = [m.get('id', '') for m in models]
    reasoning = [m for m in models if m.get('efforts')]
    large = [m for m in models if (m.get('context_length') or 0) >= 131072]
    max_ctx = max((m.get('context_length') or 0 for m in models), default=0)
    series = sorted({m.get('series') or series_of(str(m.get('id') or '')) for m in models})
    return {
        'total': len(models),
        'reasoning': len(reasoning),
        'large_context': len(large),
        'max_context': max_ctx,
        'series': series,
        'unique_ids': len(set(ids)),
        'hidden': sum(1 for m in models if m.get('hidden')),
        'free': sum(1 for m in models if m.get('billing_status') == 'limited_free' or m.get('credits') == 'x0'),
    }
