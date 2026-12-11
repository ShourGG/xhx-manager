"""进程内 OpenAI 兼容上游：把网关的 `/v1/chat/completions` 落到小浣熊账号池上。

为什么是一个 httpx transport：网关（以及 Anthropic / Responses 兼容层、测试台）
都是「按上游 Base URL 拼路径、用 httpx 转发」的写法。默认上游的 Base URL 是
`config.XHX_INTERNAL_BASE`，`config._build_client` 把本 transport 挂在这个地址上，
于是这些转发代码一行不改就能用上小浣熊——请求不出进程、不占端口，流式也是真流式
（返回的响应体是异步迭代器，客户端断开时网关 `aclose()` 会一路传到这里）。

支持的路径：
  GET  /healthz                 存活 + 账号池概况
  GET  /v1/models               模型清单（来自小浣熊模型目录，带上下文 / 输出上限）
  POST /v1/chat/completions     对话（/v2/chat/completions 同义）

流式策略（设置项 `xhx_stream_mode`，默认取 XHX_STREAM_MODE）：
  v1   —— 调 llm/v1 非流式，再在本地切成标准 SSE（默认，无 v2 的 200108 风控记录）；
  auto —— 先试 llm/v2 原生流，拿不到 SSE 就降级为 v1 合成；
  v2   —— 只用 llm/v2 原生流。
模型是 `Office-Raccoon-Default` 时一律走 office/v3（它只在那条通道上，与上面的策略无关），
office 的信封流在这里翻译成标准 OpenAI 流 / 补全。

模型不存在（404）时会换号再试：付费档才有的模型只在部分账号上可用，回过「不存在」的
号一小时内不再接这个模型（见 xhxaccounts.block_model）。

响应头 `x-upstream-account` 带上本次实际使用的账号（网关据此写请求日志的账号列）。
"""
from __future__ import annotations

import asyncio
from collections import deque
import inspect
import json
import logging
import time
import uuid
import weakref
from typing import Any, AsyncIterator

import httpx

from .. import config, db
from . import rescue, xhx, xhxaccounts
from .errtext import err_text

logger = logging.getLogger(__name__)

ACCOUNT_HEADER = 'x-upstream-account'
MODES = ('v1', 'auto', 'v2')
# v1 合成流：先等这么久，期间失败就直接回标准错误响应（状态码准确）；
# 超过这个时间才先回 200 + 心跳，避免客户端首字节超时。
COMMIT_AFTER = float(config.XHX_SYNTH_COMMIT_AFTER)
HEARTBEAT_EVERY = 15.0
REASONING_SLICE = 64
CONTENT_SLICE = 32


def stream_mode() -> str:
    try:
        stored = str(db.get_setting('xhx_stream_mode', '') or '').strip().lower()
    except Exception:  # noqa: BLE001
        stored = ''
    mode = stored or config.XHX_STREAM_MODE
    return mode if mode in MODES else 'v1'


def stream_mode_for_model(model: str | None) -> str:
    mode = stream_mode()
    if mode == 'v1' and model:
        model_l = model.strip().lower()
        if model_l:
            raw_patterns = str(getattr(config, 'XHX_AUTO_STREAM_MODELS', '') or '')
            for pat in raw_patterns.split(','):
                p = pat.strip().lower()
                if p and p in model_l:
                    return 'auto'
    return mode


# ── 响应构造 ─────────────────────────────────────────────────────────

def _json_response(status: int, payload: Any, account: str = '') -> httpx.Response:
    hdrs = [('content-type', 'application/json; charset=utf-8')]
    if account:
        hdrs.append((ACCOUNT_HEADER, _header_safe(account)))
    return httpx.Response(status, headers=hdrs,
                          content=json.dumps(payload, ensure_ascii=False).encode('utf-8'))


def _header_safe(value: str) -> str:
    # 头部只能是 latin-1：中文昵称做百分号编码，网关侧再解码
    from urllib.parse import quote

    return quote(value, safe='()-_.~ ')


def _oai_error(status: int, message: str, code: str = 'upstream_error',
               err_type: str = 'api_error', upstream: Any = None) -> dict:
    err: dict = {'message': message, 'type': err_type, 'code': code}
    if upstream is not None:
        err['upstream'] = upstream
    return {'error': err}


_SENSITIVE_CODES = frozenset({
    '100041', '11128', '11', '128',
    'content_blocked', 'content_filter', 'data_inspection_failed', 'inappropriate_content',
})
_SENSITIVE_HINTS = (
    'sensitive_words', 'content_filter', 'content_blocked', 'blocked by security policy',
    'inappropriate content', 'data_inspection_failed',
    '内容审核', '审核未通过', '敏感词', '敏感内容', '违规内容',
)
_CONTEXT_LENGTH_HINTS = (
    'range of input length should be',
    'input tokens exceed',
    'input token length too long',
    'contextwindowexceedederror',
    'context_length_exceeded',
    'maximum context length',
    'prompt is too long',
    'request_too_large',
    'string_above_max_length',
)


def _error_msg_lower(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ''
    err = payload.get('error') if isinstance(payload.get('error'), dict) else payload
    return ' '.join(str(x or '') for x in (
        err.get('message'), err.get('msg'), err.get('details'), err.get('code'),
        payload.get('message'), payload.get('msg'), payload.get('code'),
    )).lower()


def _is_sensitive(payload: Any, status: int = 400) -> bool:
    """上游内容审核拦截（含 100041 / 11128 / 阿里百炼英文审核 / 无 code 纯中文审核文案）。"""
    if not isinstance(payload, dict):
        return False
    err = payload.get('error') if isinstance(payload.get('error'), dict) else payload
    st_obj = payload.get('status') if isinstance(payload.get('status'), dict) else {}
    for c in (err.get('code'), payload.get('code'), st_obj.get('code')):
        if c is not None and str(c).lower() in _SENSITIVE_CODES:
            return True
    biz = str(err.get('biz_code') or payload.get('biz_code') or '').upper()
    if 'SENSITIVE' in biz or 'CONTENT_FILTER' in biz or 'DATA_INSPECTION' in biz:
        return True
    if status in (400, 403, 422, 502):
        msg = _error_msg_lower(payload)
        if any(h in msg for h in _SENSITIVE_HINTS):
            return True
    return False


def _is_context_length_exceeded(payload: Any, status: int = 400) -> bool:
    """识别各家模型（Qwen / DeepSeek / Kimi）非标准的上下文超限错误文案。"""
    if status not in (400, 413, 422) or not isinstance(payload, dict):
        return False
    msg = _error_msg_lower(payload)
    return any(h in msg for h in _CONTEXT_LENGTH_HINTS)


def _upstream_error(status: int, payload: Any) -> dict:
    # 返回给客户端的文案**不带上游品牌名**（下游可能是别人的中转 / 面板）。
    if _is_sensitive(payload, status):
        return _oai_error(status, '请求内容触发了上游内容审核（敏感词），请修改后重试',
                          'content_filter', 'invalid_request_error', payload)
    if _is_context_length_exceeded(payload, status):
        return _oai_error(
            status,
            f"This model's maximum context length is exceeded (prompt is too long): 上游：{xhx.error_message(status, payload)}",
            'context_length_exceeded',
            'invalid_request_error',
            payload,
        )
    kind = xhx.classify_failure(status, payload)
    default_type = 'invalid_request_error' if status in (400, 422) else 'api_error'
    err_type = {'auth': 'authentication_error', 'rate': 'rate_limit_error',
                'quota': 'insufficient_quota', 'model': 'invalid_request_error'}.get(kind, default_type)
    code = {'model': 'model_not_found', 'rate': 'rate_limit_exceeded',
            'quota': 'insufficient_quota', 'auth': 'upstream_auth_failed'}.get(kind, 'upstream_error')
    return _oai_error(status, f'上游：{xhx.error_message(status, payload)}', code, err_type, payload)


class _GenStream(httpx.AsyncByteStream):
    """把异步生成器包成 httpx 的响应体；aclose 会关掉生成器并执行幂等的 on_close 钩子。"""

    def __init__(self, agen: AsyncIterator[bytes], on_close=None) -> None:
        self._agen = agen
        self._on_close = on_close
        self._closed = False

    async def _run_on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            with config.shield_cancel():
                res = self._on_close()
                if inspect.isawaitable(res):
                    await res

    async def __aiter__(self):  # noqa: ANN204
        try:
            async for chunk in self._agen:
                yield chunk
        finally:
            with config.shield_cancel():
                try:
                    aclose_fn = getattr(self._agen, 'aclose', None)
                    if aclose_fn is not None:
                        await aclose_fn()
                except RuntimeError:
                    pass
                finally:
                    await self._run_on_close()

    async def aclose(self) -> None:
        with config.shield_cancel():
            try:
                aclose_fn = getattr(self._agen, 'aclose', None)
                if aclose_fn is not None:
                    await aclose_fn()
            except RuntimeError:
                pass
            finally:
                await self._run_on_close()


def _sse_response(agen: AsyncIterator[bytes], account: str = '',
                  *, on_close=None) -> httpx.Response:
    hdrs = [('content-type', 'text/event-stream; charset=utf-8'), ('cache-control', 'no-cache')]
    if account:
        hdrs.append((ACCOUNT_HEADER, _header_safe(account)))
    return httpx.Response(200, headers=hdrs, stream=_GenStream(agen, on_close=on_close))


def _frame(obj: Any) -> bytes:
    return f'data: {json.dumps(obj, ensure_ascii=False)}\n\n'.encode('utf-8')


DONE = b'data: [DONE]\n\n'


async def _rescue_v1_climb(body: dict, token: str, label: str,
                           block_msg: str = '', *, allow_learn: bool = True) -> tuple[str, int, Any, str]:
    """内容审核拦截后按阶梯 1..6 爬坡重跑（同账号，独立预算，不占换号名额）。"""
    if not rescue.can_rescue(body):
        return 'exhausted', 400, None, label
    rescue.note_block(body, block_msg)
    last_st, last_pl = 400, None
    attempts = 0
    for step in range(1, rescue.STAGE_MAX + 1):
        if attempts >= rescue.BUDGET:
            break
        candidate = rescue.apply_step(body, step)
        if candidate is None:
            continue
        attempts += 1
        try:
            st, pl = await xhx.chat_v1(token, candidate)
        except Exception as exc:  # noqa: BLE001
            logger.warning('content rescue: v1 step=%d 请求失败（%s）', step, err_text(exc))
            return 'non_block', 502, _oai_error(502, f'上游不可达：{err_text(exc)}', 'upstream_unavailable'), label
        if st == 200 and isinstance(pl, dict) and isinstance(pl.get('choices'), list):
            if allow_learn and step <= 7:
                rescue.remember_for_body(body, [step])
            logger.info('content rescue: v1 learned step=%d', step)
            return 'ok', 200, _clean_completion(pl), label
        if st == 200:
            st = 502
        if not _is_sensitive(pl, st):
            return 'non_block', st, pl, label
        last_st, last_pl = st, pl
    rescue.note_exhausted()
    logger.warning('content rescue: v1 阶梯耗尽，回原始错误')
    return 'exhausted', last_st, last_pl, label


# ── v1 模型级并发舱壁 + 非流式调用（带事前记忆直出 + 换号重试）──────

class _ModelBulkhead:
    """单线程事件循环下零竞态、取消/超时 100% 不漏槽位的模型级并发控制器。

    标准库 `asyncio.wait_for(sem.acquire(), timeout)` 在 `sem.release()` 唤醒 waiter
    的同一事件循环 tick 内若恰逢外层 `task.cancel()` 或超时触发，会在返回给调用方置位
    `acquired = True` 之前抛出 `CancelledError` / `TimeoutError`，导致高并发下永久漏槽位。
    本类通过显式所有权移交与异常分支回退守卫彻底消除该竞态。
    """

    def __init__(self, limit: int) -> None:
        if limit <= 0:
            raise ValueError('limit must be > 0')
        self._limit = int(limit)
        self._active = 0
        self._waiters: deque[asyncio.Future[bool]] = deque()

    def locked(self) -> bool:
        return self._active >= self._limit or any(not w.done() for w in self._waiters)

    async def acquire(self, timeout: float) -> None:
        while self._waiters and self._waiters[0].done():
            self._waiters.popleft()
        if self._active < self._limit and not self._waiters:
            self._active += 1
            return

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._waiters.append(fut)

        def _on_timeout() -> None:
            if not fut.done():
                fut.set_exception(TimeoutError())

        timer = loop.call_later(timeout, _on_timeout)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                self.release()
            raise
        finally:
            timer.cancel()
            if not fut.done():
                fut.cancel()

    def release(self) -> None:
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(True)
                return
        self._active = max(0, self._active - 1)


_MODEL_BULKHEADS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    tuple[str, tuple[tuple[str, int], ...], dict[int, _ModelBulkhead]],
] = weakref.WeakKeyDictionary()


def _parse_model_concurrency(raw: str) -> tuple[tuple[str, int], ...]:
    rules: list[tuple[str, int]] = []
    for item in (raw or '').split(','):
        item = item.strip()
        if not item or ':' not in item:
            continue
        pat, lim_str = item.rsplit(':', 1)
        pat_l = pat.strip().lower()
        if not pat_l:
            continue
        try:
            lim = int(lim_str.strip())
        except ValueError:
            continue
        if lim > 0:
            rules.append((pat_l, lim))
    return tuple(rules)


def _get_model_v1_bulkhead(model: str) -> _ModelBulkhead | None:
    """按当前事件循环与 XHX_MODEL_CONCURRENCY 获取匹配的模型级 v1 并发舱壁控制器。"""
    raw = str(getattr(config, 'XHX_MODEL_CONCURRENCY', '') or '').strip()
    if not raw or not model:
        return None
    model_l = model.strip().lower()
    if not model_l:
        return None
    loop = asyncio.get_running_loop()
    entry = _MODEL_BULKHEADS.get(loop)
    if entry is None or entry[0] != raw:
        rules = _parse_model_concurrency(raw)
        bulkheads = {idx: _ModelBulkhead(lim) for idx, (_pat, lim) in enumerate(rules)}
        entry = (raw, rules, bulkheads)
        _MODEL_BULKHEADS[loop] = entry
    _, rules, bulkheads = entry
    for idx, (pat_l, _lim) in enumerate(rules):
        if pat_l in model_l:
            return bulkheads[idx]
    return None


_get_model_v1_semaphore = _get_model_v1_bulkhead


def _has_history(body: dict) -> bool:
    """是否为多轮对话续轮（含历史 assistant / tool 消息）：续轮优先复用同一账号以命中上游 KV 缓存。"""
    msgs = body.get('messages')
    if not isinstance(msgs, list):
        return False
    return any(isinstance(m, dict) and m.get('role') in ('assistant', 'tool', 'function') for m in msgs)


async def _v1_call(body: dict, track: dict | None = None) -> tuple[int, Any, str]:
    """调 llm/v1：命中抢救记忆时出站前直接套用（1 次调用直出），账号问题换号重试。"""
    model = str(body.get('model') or '')
    if xhxaccounts.model_unavailable_everywhere(model):
        return 404, _model_missing(model), ''

    bulkhead = _get_model_v1_bulkhead(model)
    acquired = False
    if bulkhead is not None:
        raw_q_timeout = getattr(config, 'XHX_MODEL_QUEUE_TIMEOUT', 35)
        q_timeout = max(0.001, float(35 if raw_q_timeout is None else raw_q_timeout))
        try:
            await bulkhead.acquire(q_timeout)
            acquired = True
        except (asyncio.TimeoutError, TimeoutError):
            return (
                429,
                _oai_error(
                    429,
                    f'模型 {model} 当前排队请求过多，请稍后重试',
                    'rate_limit_exceeded',
                    'rate_limit_error',
                ),
                '',
            )

    try:
        hit = rescue.lookup_for_body(body)
        send_body = rescue.apply_steps(body, hit[1]) if hit else body
        invalidated = False
        sticky_key = rescue.conv_key_of(body)
        prefer_sticky = _has_history(body)

        tried: set[int] = set()
        last: tuple[int, Any, str] = (
            503, _oai_error(503, '没有可用的上游账号（全部停用 / 失效 / 冷却中）',
                            'no_available_account'), '')
        for _ in range(config.XHX_MAX_ATTEMPTS):
            acct = xhxaccounts.pick(tried, model, sticky_key=sticky_key, prefer_sticky=prefer_sticky)
            if acct is None:
                break
            tried.add(acct['id'])
            label = xhxaccounts.label(acct)
            if track is not None:
                track['label'] = label
                resp_ref = track.get('resp')
                if isinstance(resp_ref, httpx.Response) and label:
                    resp_ref.headers[ACCOUNT_HEADER] = _header_safe(label)
            try:
                status, payload = await xhx.chat_v1(acct['token'], send_body)
                if status == 200 and isinstance(payload, dict) and isinstance(payload.get('choices'), list):
                    if hit is not None:
                        rescue.touch(hit[0])
                        logger.info('content rescue: v1 replaying confirmed steps=%s', hit[1])
                    return 200, _clean_completion(payload), label
                if status == 200:
                    status = 502

                if hit is not None and _is_sensitive(payload, status):
                    rescue.forget(hit[0])
                    logger.warning('content rescue: v1 记忆失效（steps=%s），作废并回试原文', hit[1])
                    hit = None
                    send_body = body
                    invalidated = True
                    status, payload = await xhx.chat_v1(acct['token'], body)
                    if status == 200 and isinstance(payload, dict) and isinstance(payload.get('choices'), list):
                        return 200, _clean_completion(payload), label
                    if status == 200:
                        status = 502

                if _is_sensitive(payload, status):
                    if track is not None:
                        track['rescuing'] = '1'
                    outcome, r_st, r_pl, r_lab = await _rescue_v1_climb(
                        body, acct['token'], label, xhx.error_message(status, payload),
                        allow_learn=not invalidated)
                    if outcome == 'ok':
                        return 200, r_pl, r_lab
                    if outcome == 'non_block' and r_pl is not None:
                        if r_st == 502 and isinstance(r_pl, dict) and 'error' in r_pl:
                            return 502, r_pl, r_lab
                        status, payload = r_st, r_pl
                    else:
                        return status, _upstream_error(status, payload), label
            except Exception as exc:  # noqa: BLE001
                err_payload = _oai_error(502, f'上游不可达：{err_text(exc)}', 'upstream_unavailable')
                last = (502, err_payload, label)
                if (isinstance(exc, httpx.TransportError)
                        and not isinstance(exc, (httpx.ReadTimeout, httpx.PoolTimeout))
                        and len(tried) < 3):
                    logger.warning('llm/v1 传输波动（%s），换账号重试（第 %d 次）', err_text(exc), len(tried))
                    continue
                return 502, err_payload, label
            finally:
                xhxaccounts.release(acct['id'])

            kind = xhx.classify_failure(status, payload)
            last = (status, _upstream_error(status, payload), label)
            if kind in ('auth', 'rate', 'quota'):
                xhxaccounts.mark_failure(acct['id'], kind, xhx.error_message(status, payload))
                continue
            if kind == 'model':
                xhxaccounts.block_model(acct['id'], model)
                continue
            if status in (502, 503, 504) and len(tried) < 3:
                logger.warning('llm/v1 上游瞬时 %d（%s），换账号重试（第 %d 次）', status, label, len(tried))
                continue
            break
        return last
    finally:
        if acquired and bulkhead is not None:
            bulkhead.release()


def _model_missing(model: str) -> dict:
    return _oai_error(404, f'模型 {model} 不存在或当前账号都无权使用（可用模型见 /v1/models）',
                      'model_not_found', 'invalid_request_error')


def _clean_completion(payload: dict) -> dict:
    """去掉小浣熊私有的 provider_specific_fields，其余保持 OpenAI 原样。"""
    out = dict(payload)
    out.pop('provider_specific_fields', None)
    choices = []
    for ch in payload.get('choices') or []:
        if not isinstance(ch, dict):
            continue
        ch = dict(ch)
        ch.pop('provider_specific_fields', None)
        msg = ch.get('message')
        if isinstance(msg, dict):
            msg = dict(msg)
            psf = msg.pop('provider_specific_fields', None)
            if not msg.get('reasoning_content') and isinstance(psf, dict) and psf.get('reasoning'):
                msg['reasoning_content'] = psf.get('reasoning')
            ch['message'] = msg
        choices.append(ch)
    out['choices'] = choices
    out.setdefault('object', 'chat.completion')
    return out


# ── v1 → 合成 SSE ────────────────────────────────────────────────────

def _slices(text: str, n: int):
    for i in range(0, len(text), n):
        yield text[i:i + n]


def _content_slice_size(length: int) -> int:
    """短回复细粒度切片（避免短文本只生成唯一单个 delta.content 帧），长文本放大步长减少序列化开销。"""
    if 4 <= length <= 96:
        return max(1, min(CONTENT_SLICE, (length + 3) // 4))
    if 1 < length < 4:
        return 1
    if length > 8192:
        return 128
    return CONTENT_SLICE


def synth_frames(completion: dict, model: str, include_usage: bool,
                 *, with_role: bool = True) -> list[bytes]:
    """把一次完整的补全结果切成标准 OpenAI 流式帧（含 [DONE]）。"""
    cid = str(completion.get('id') or f'chatcmpl-{uuid.uuid4().hex[:24]}')
    created = int(completion.get('created') or time.time())
    model = str(completion.get('model') or model or '')

    def chunk(delta: dict, finish: str | None = None) -> bytes:
        return _frame({'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                       'model': model,
                       'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})

    choice = (completion.get('choices') or [{}])[0] or {}
    msg = choice.get('message') or {}
    out: list[bytes] = []
    if with_role:
        out.append(chunk({'role': 'assistant', 'content': ''}))
    reasoning = msg.get('reasoning_content') or ''
    if isinstance(reasoning, str) and reasoning:
        out.extend(chunk({'reasoning_content': p}) for p in _slices(reasoning, REASONING_SLICE))
    content = msg.get('content') or ''
    if isinstance(content, str) and content:
        slice_n = _content_slice_size(len(content))
        out.extend(chunk({'content': p}) for p in _slices(content, slice_n))
    for i, call in enumerate(msg.get('tool_calls') or []):
        if not isinstance(call, dict):
            continue
        fn = call.get('function') or {}
        out.append(chunk({'tool_calls': [{
            'index': i, 'id': call.get('id') or f'call_{uuid.uuid4().hex[:24]}',
            'type': call.get('type') or 'function',
            'function': {'name': fn.get('name') or '', 'arguments': fn.get('arguments') or ''},
        }]}))
    out.append(chunk({}, str(choice.get('finish_reason') or 'stop')))
    if include_usage and isinstance(completion.get('usage'), dict):
        out.append(_frame({'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                           'model': model, 'choices': [], 'usage': completion['usage']}))
    out.append(DONE)
    return out


async def _synth_stream(body: dict) -> httpx.Response:
    model = str(body.get('model') or '')
    opts = body.get('stream_options')
    include_usage = isinstance(opts, dict) and opts.get('include_usage') is True
    track: dict[str, Any] = {}
    task = config.spawn_detached_task(_v1_call(body, track))
    try:
        done, _pending = await asyncio.wait({task}, timeout=COMMIT_AFTER)
        if not done and track.get('rescuing'):
            done, _pending = await asyncio.wait({task}, timeout=20.0)
    except BaseException:
        if not task.done():
            task.cancel()
        with config.shield_cancel():
            try:
                await task
            except (BaseException, asyncio.CancelledError):
                pass
        raise
    if done:
        status, payload, label = task.result()
        if status != 200:
            return _json_response(status, payload, label)
        return _sse_response(_paced_iter(synth_frames(payload, model, include_usage)), label)

    # 还没结束：先回 200 + 心跳，结果出来再分批平滑切片发出
    cid = f'chatcmpl-{uuid.uuid4().hex[:24]}'
    created = int(time.time())
    cleaned = False

    async def cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if not task.done():
            task.cancel()
        with config.shield_cancel():
            try:
                await task
            except (BaseException, asyncio.CancelledError):
                pass

    def beat(delta: dict) -> bytes:
        return _frame({'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                       'model': model, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})

    async def gen():
        try:
            yield beat({'role': 'assistant', 'content': ''})
            while True:
                finished, _ = await asyncio.wait({task}, timeout=HEARTBEAT_EVERY)
                if finished:
                    break
                # 空 delta 的数据帧：保持连接与网关空闲看门狗，客户端不会显示任何内容
                yield beat({})
            status, payload, final_label = task.result()
            if final_label:
                resp.headers[ACCOUNT_HEADER] = _header_safe(final_label)
            if status != 200:
                yield _frame(payload if isinstance(payload, dict) else _oai_error(status, str(payload)))
                yield DONE
                return
            async for frame in _paced_iter(synth_frames(payload, model, include_usage, with_role=False)):
                yield frame
        finally:
            await cleanup()

    resp = _sse_response(gen(), track.get('label', ''), on_close=cleanup)
    track['resp'] = resp
    return resp


async def _iter(frames: list[bytes]):
    for f in frames:
        yield f


async def _paced_iter(frames: list[bytes]):
    if not frames:
        return
    raw_pace = getattr(config, 'XHX_SYNTH_PACE_MS', 2)
    pace_ms = max(0, int(2 if raw_pace is None else raw_pace))
    raw_batches = getattr(config, 'XHX_SYNTH_MAX_BATCHES', 3)
    max_batches = max(1, int(3 if raw_batches is None else raw_batches))
    if pace_ms <= 0 or len(frames) <= 2:
        for f in frames:
            yield f
        return
    yield frames[0]
    mid = frames[1:-1]
    batch_size = max(1, (len(mid) + max_batches - 1) // max_batches)
    delay = pace_ms / 1000.0
    for i in range(0, len(mid), batch_size):
        await asyncio.sleep(delay)
        for f in mid[i:i + batch_size]:
            yield f
    yield frames[-1]


# ── v2 原生流 ────────────────────────────────────────────────────────

def _wrap_v2_sse(resp: httpx.Response, account_id: int, label: str,
                 *, on_clean_finish=None) -> httpx.Response:
    cleaned = False
    next_task: asyncio.Task | None = None
    aiter: Any = None

    async def cleanup() -> None:
        nonlocal cleaned, next_task, aiter
        t = next_task
        next_task = None
        if t is not None and not t.done():
            t.cancel()
        if cleaned and t is None:
            return
        first_clean = not cleaned
        cleaned = True
        aiter_ref = aiter
        aiter = None
        with config.shield_cancel():
            if t is not None:
                try:
                    await t
                except (BaseException, asyncio.CancelledError):
                    pass
            aclose_fn = getattr(aiter_ref, 'aclose', None)
            if aclose_fn is not None:
                try:
                    await aclose_fn()
                except RuntimeError:
                    pass
            if first_clean:
                try:
                    await resp.aclose()
                finally:
                    xhxaccounts.release(account_id)

    async def gen():
        nonlocal next_task, aiter
        clean = False
        aiter = resp.aiter_raw().__aiter__()
        at_line_start = True
        try:
            while True:
                if next_task is None:
                    next_task = config.spawn_detached_task(aiter.__anext__())
                done, _ = await asyncio.wait({next_task}, timeout=HEARTBEAT_EVERY)
                if not done:
                    if at_line_start:
                        yield b': keep-alive\n\n'
                    continue
                t = next_task
                next_task = None
                try:
                    chunk = t.result()
                except StopAsyncIteration:
                    break
                if chunk:
                    at_line_start = chunk.endswith(b'\n')
                    yield chunk
            clean = True
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
            with config.shield_cancel():
                if next_task is not None:
                    t = next_task
                    next_task = None
                    try:
                        await t
                    except (BaseException, asyncio.CancelledError):
                        pass
                await cleanup()
            if clean and on_clean_finish is not None:
                try:
                    on_clean_finish()
                except Exception:  # noqa: BLE001
                    pass

    return _sse_response(gen(), label, on_close=cleanup)


async def _read_v2_error(resp: httpx.Response) -> tuple[int, Any]:
    try:
        raw = await resp.aread()
    finally:
        with config.shield_cancel():
            await resp.aclose()
    try:
        payload: Any = json.loads(raw.decode('utf-8', errors='replace'))
    except Exception:  # noqa: BLE001
        payload = {'raw': raw[:400].decode('utf-8', errors='replace')}
    status = resp.status_code if resp.status_code >= 400 else 502
    return status, payload


async def _v2_stream(body: dict, *, fallback: bool) -> httpx.Response:
    model = str(body.get('model') or '')
    if xhxaccounts.model_unavailable_everywhere(model):
        return _json_response(404, _model_missing(model))
    hit = rescue.lookup_for_body(body)
    send_body = rescue.apply_steps(body, hit[1]) if hit else body
    invalidated = False
    sticky_key = rescue.conv_key_of(body)
    prefer_sticky = _has_history(body)

    tried: set[int] = set()
    last: tuple[int, Any, str] = (503, _oai_error(503, '没有可用的上游账号', 'no_available_account'), '')
    v2_budget = max(config.XHX_MAX_ATTEMPTS, getattr(config, 'XHX_V2_MAX_ATTEMPTS', 8))
    v2_in_flight = getattr(config, 'XHX_V2_MAX_IN_FLIGHT', 1)
    for _ in range(v2_budget):
        acct = xhxaccounts.pick(tried, model, skip_v2_blocked=True,
                                sticky_key=sticky_key, prefer_sticky=prefer_sticky,
                                max_in_flight=v2_in_flight)
        if acct is None and not fallback and not tried:
            acct = xhxaccounts.pick(tried, model, skip_v2_blocked=False,
                                    sticky_key=sticky_key, prefer_sticky=prefer_sticky)
        if acct is None:
            break
        tried.add(acct['id'])
        account_id = acct['id']
        label = xhxaccounts.label(acct)
        handed_off = False
        try:
            try:
                resp = await xhx.chat_v2_open(acct['token'], send_body)
            except Exception as exc:  # noqa: BLE001
                last = (502, _oai_error(502, f'上游不可达：{err_text(exc)}', 'upstream_unavailable'), label)
                if (isinstance(exc, httpx.TransportError)
                        and not isinstance(exc, (httpx.ReadTimeout, httpx.PoolTimeout))
                        and len(tried) < 2):
                    logger.warning('llm/v2 传输波动（%s），换连接重试一次', err_text(exc))
                    continue
                logger.warning('llm/v2 请求失败（%s）%s', err_text(exc), '，降级为 v1 合成流' if fallback else '')
                break

            ctype = (resp.headers.get('content-type') or '').lower()
            if resp.status_code == 200 and 'event-stream' in ctype:
                if hit is not None:
                    rescue.touch(hit[0])
                    logger.info('content rescue: v2 replaying confirmed steps=%s', hit[1])
                handed_off = True
                return _wrap_v2_sse(resp, account_id, label)

            status, payload = await _read_v2_error(resp)

            if hit is not None and _is_sensitive(payload, status):
                rescue.forget(hit[0])
                logger.warning('content rescue: v2 记忆失效（steps=%s），作废并回试原文', hit[1])
                hit = None
                send_body = body
                invalidated = True
                try:
                    resp0 = await xhx.chat_v2_open(acct['token'], body)
                except Exception as exc:  # noqa: BLE001
                    last = (502, _oai_error(502, f'上游不可达：{err_text(exc)}', 'upstream_unavailable'), label)
                    break
                if resp0.status_code == 200 and 'event-stream' in (resp0.headers.get('content-type') or '').lower():
                    handed_off = True
                    return _wrap_v2_sse(resp0, account_id, label)
                status, payload = await _read_v2_error(resp0)

            if _is_sensitive(payload, status) and rescue.can_rescue(body):
                rescue.note_block(body, xhx.error_message(status, payload))
                attempts = 0
                aborted_for_channel = False
                for step in range(1, rescue.STAGE_MAX + 1):
                    if attempts >= rescue.BUDGET:
                        break
                    cand = rescue.apply_step(body, step)
                    if cand is None:
                        continue
                    attempts += 1
                    try:
                        r_step = await xhx.chat_v2_open(acct['token'], cand)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning('content rescue: v2 step=%d 请求失败（%s）', step, err_text(exc))
                        status = 502
                        payload = _oai_error(502, f'上游不可达：{err_text(exc)}', 'upstream_unavailable')
                        aborted_for_channel = True
                        break
                    if r_step.status_code == 200 and 'event-stream' in (r_step.headers.get('content-type') or '').lower():
                        learned_step = step
                        can_learn = (not invalidated) and (learned_step <= 7)
                        logger.info('content rescue: v2 rescued at step=%d', learned_step)
                        handed_off = True
                        return _wrap_v2_sse(
                            r_step, account_id, label,
                            on_clean_finish=(lambda s=learned_step: rescue.remember_for_body(body, [s])) if can_learn else None,
                        )
                    st_s, pl_s = await _read_v2_error(r_step)
                    if not _is_sensitive(pl_s, st_s):
                        status, payload = st_s, pl_s
                        aborted_for_channel = True
                        break
                    status, payload = st_s, pl_s
                if not aborted_for_channel:
                    rescue.note_exhausted()
                    logger.warning('content rescue: v2 阶梯耗尽，回原始错误')
                    return _json_response(status, _upstream_error(status, payload), label)
        finally:
            if not handed_off:
                xhxaccounts.release(account_id)
        v2_ttl = xhx.v2_restriction_ttl(status, payload)
        if v2_ttl > 0:
            xhxaccounts.block_v2(acct['uid'], ttl=v2_ttl)
            last = (status, _upstream_error(status, payload), label)
            logger.warning('llm/v2 账号 %s 受限 %.0fs（%s），换其它 v2 账号重试', label, v2_ttl,
                           xhx.error_message(status, payload))
            continue
        kind = xhx.classify_failure(status, payload)
        last = (status, _upstream_error(status, payload), label)
        if kind == 'auth':
            xhxaccounts.mark_failure(acct['id'], kind, xhx.error_message(status, payload))
            continue
        if kind == 'model':
            xhxaccounts.block_model(acct['id'], model)
            continue
        if kind in ('rate', 'quota'):
            xhxaccounts.mark_failure(acct['id'], kind, xhx.error_message(status, payload))
            continue
        if fallback:
            logger.warning('llm/v2 不可用（%s），降级为 v1 合成流', xhx.error_message(status, payload))
            return await _synth_stream(body)
        break
    if fallback:
        if last[0] != 503 or xhxaccounts.candidates():
            if tried:
                logger.warning('候选账号 llm/v2 均受限或不可用，降级为 v1 合成流')
            else:
                logger.debug('候选账号 llm/v2 均在静默或并发满载，直走 v1 合成流')
            return await _synth_stream(body)
    return _json_response(*last)


# ── office/v3（Office-Raccoon-Default）────────────────────────────────

def is_office_model(model: object) -> bool:
    return str(model or '').strip().lower() == xhx.OFFICE_MODEL.lower()


def _office_usage(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    pt = int(raw.get('prompt_tokens') or 0)
    ct = int(raw.get('completion_tokens') or 0)
    return {'prompt_tokens': pt, 'completion_tokens': ct,
            'total_tokens': int(raw.get('total_tokens') or (pt + ct))}


async def _office_events(resp: httpx.Response):
    """解析 office/v3 的信封流，产出 {'delta'} / {'finish','usage'} / {'error'} 事件。

    信封形如 `data:{"data":{"usage":{…},"choices":[{"delta":"文本","finish_reason":""}]},
    "status":{"code":0},"is_heartbeat":false}`；中间帧的 usage 是占位值，只认结束帧的。
    """
    buf = ''
    async for piece in resp.aiter_text():
        buf += piece
        while '\n' in buf:
            line, buf = buf.split('\n', 1)
            line = line.strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if not data or data == '[DONE]':
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get('is_heartbeat'):
                continue
            st = obj.get('status')
            if isinstance(st, dict) and st.get('code') not in (None, 0):
                yield {'error': f"上游：{st.get('message') or ''} code={st.get('code')}"}
                return
            d = obj.get('data') if isinstance(obj.get('data'), dict) else {}
            choices = d.get('choices') if isinstance(d.get('choices'), list) else []
            ch = choices[0] if choices and isinstance(choices[0], dict) else {}
            delta = ch.get('delta')
            if isinstance(delta, str) and delta:
                yield {'delta': delta}
            if ch.get('finish_reason'):
                yield {'finish': str(ch['finish_reason']), 'usage': _office_usage(d.get('usage'))}
                return


async def _office(body: dict) -> httpx.Response:
    model = xhx.OFFICE_MODEL
    stream = bool(body.get('stream'))
    opts = body.get('stream_options')
    include_usage = isinstance(opts, dict) and opts.get('include_usage') is True
    tried: set[int] = set()
    last: tuple[int, Any, str] = (503, _oai_error(503, '没有可用的上游账号', 'no_available_account'), '')
    for _ in range(config.XHX_MAX_ATTEMPTS):
        acct = xhxaccounts.pick(tried)
        if acct is None:
            break
        tried.add(acct['id'])
        label = xhxaccounts.label(acct)
        account_id = acct['id']
        try:
            resp = await xhx.office_open(acct['token'], body)
        except Exception as exc:  # noqa: BLE001
            xhxaccounts.release(account_id)
            return _json_response(502, _oai_error(502, f'上游不可达：{err_text(exc)}',
                                                  'upstream_unavailable'), label)
        except BaseException:
            xhxaccounts.release(account_id)
            raise
        ctype = (resp.headers.get('content-type') or '').lower()
        if resp.status_code == 200 and 'event-stream' in ctype:
            cid = f'chatcmpl-{uuid.uuid4().hex[:24]}'
            created = int(time.time())

            if stream:
                cleaned = False

                async def cleanup(resp=resp, account_id=account_id) -> None:
                    nonlocal cleaned
                    if cleaned:
                        return
                    cleaned = True
                    with config.shield_cancel():
                        try:
                            await resp.aclose()
                        finally:
                            xhxaccounts.release(account_id)

                def chunk(delta: dict, finish: str | None = None) -> bytes:
                    return _frame({'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                                   'model': model,
                                   'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})

                async def frames(resp=resp):
                    finished = False
                    usage = None
                    try:
                        yield chunk({'role': 'assistant', 'content': ''})
                        async for ev in _office_events(resp):
                            if 'error' in ev:
                                yield _frame(_oai_error(502, ev['error'], 'upstream_error'))
                                break
                            if 'delta' in ev:
                                yield chunk({'content': ev['delta']})
                            if 'finish' in ev:
                                finished = True
                                usage = ev.get('usage')
                                yield chunk({}, ev['finish'])
                        if not finished:
                            yield chunk({}, 'stop')
                        if include_usage and usage:
                            yield _frame({'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                                          'model': model, 'choices': [], 'usage': usage})
                        yield DONE
                    finally:
                        await cleanup()

                return _sse_response(frames(), label, on_close=cleanup)
            # 非流式：office 只有流，在这里把整段收齐再拼成一个补全
            text: list[str] = []
            finish = 'stop'
            usage = None
            error = ''
            try:
                async for ev in _office_events(resp):
                    if 'error' in ev:
                        error = ev['error']
                        break
                    if 'delta' in ev:
                        text.append(ev['delta'])
                    if 'finish' in ev:
                        finish = ev['finish']
                        usage = ev.get('usage')
            finally:
                with config.shield_cancel():
                    try:
                        await resp.aclose()
                    finally:
                        xhxaccounts.release(account_id)
            if error:
                return _json_response(502, _oai_error(502, error, 'upstream_error'), label)
            completion = {
                'id': cid, 'object': 'chat.completion', 'created': created, 'model': model,
                'choices': [{'index': 0, 'finish_reason': finish,
                             'message': {'role': 'assistant', 'content': ''.join(text)}}],
            }
            if usage:
                completion['usage'] = usage
            return _json_response(200, completion, label)
        try:
            raw = await resp.aread()
        finally:
            with config.shield_cancel():
                try:
                    await resp.aclose()
                finally:
                    xhxaccounts.release(acct['id'])
        try:
            payload: Any = json.loads(raw.decode('utf-8', errors='replace'))
        except Exception:  # noqa: BLE001
            payload = {'raw': raw[:400].decode('utf-8', errors='replace')}
        status = resp.status_code if resp.status_code >= 400 else 502
        kind = xhx.classify_failure(status, payload)
        last = (status, _upstream_error(status, payload), label)
        if kind in ('auth', 'rate', 'quota'):
            xhxaccounts.mark_failure(acct['id'], kind, xhx.error_message(status, payload))
            continue
        break
    return _json_response(*last)


# ── 入口 ─────────────────────────────────────────────────────────────

def _lift_max_tokens(body: dict) -> None:
    """把明显偏小的 max_tokens 抬到下限。

    实测 sn-deepseek-v4-1-flash-1017 这类模型会先产出 reasoning，
    max_tokens=8 时正文为空（finish_reason=length），客户端会误判为转发故障。
    只处理"显式给了且太小"的情况；没给就交给上游默认。
    """
    floor = getattr(config, 'XHX_MIN_MAX_TOKENS', 0)
    if floor <= 0:
        return
    for key in ('max_tokens', 'max_completion_tokens'):
        val = body.get(key)
        if isinstance(val, int) and 0 < val < floor:
            body[key] = floor



_KIMI_K3_EFFORT_MAP = {
    'minimal': 'low',
    'low': 'low',
    'medium': 'high',
    'high': 'high',
    'xhigh': 'max',
    'max': 'max',
}


def _sanitize_model_params(body: dict) -> None:
    """对上游模型组存在硬性采样参数与思考档位限制的模型做兼容归一，避免下游客户端自定义参数直接吃 400。

    实测 sn-kimi-k3-1-pro 上游 LiteLLM 模型组强制要求 temperature=1、top_p=0.95、
    frequency_penalty=0、presence_penalty=0，且 reasoning_effort 仅支持 low / high / max
    （传 OpenAI 默认的 medium / minimal / xhigh / none 会直接报 400）。
    """
    model_l = str(body.get('model') or '').strip().lower()
    if 'kimi-k3' in model_l:
        if 'temperature' in body and body['temperature'] is not None and body['temperature'] != 1:
            body['temperature'] = 1
        if 'top_p' in body and body['top_p'] is not None and body['top_p'] != 0.95:
            body['top_p'] = 0.95
        if 'frequency_penalty' in body and body['frequency_penalty'] not in (None, 0, 0.0):
            body['frequency_penalty'] = 0
        if 'presence_penalty' in body and body['presence_penalty'] not in (None, 0, 0.0):
            body['presence_penalty'] = 0
        if 'reasoning_effort' in body and body['reasoning_effort'] is not None:
            effort = str(body['reasoning_effort']).strip().lower()
            if effort == 'none':
                body.pop('reasoning_effort', None)
                if 'thinking' not in body or body['thinking'] is None:
                    body['thinking'] = {'type': 'disabled'}
            elif effort in _KIMI_K3_EFFORT_MAP:
                body['reasoning_effort'] = _KIMI_K3_EFFORT_MAP[effort]


def _extract_part_image_url(part: dict) -> str:
    kind = part.get('type')
    if kind == 'image_url':
        iu = part.get('image_url')
        if isinstance(iu, dict):
            return str(iu.get('url') or '')
        if isinstance(iu, str):
            return iu
    elif kind == 'input_image':
        iu = part.get('image_url')
        if isinstance(iu, dict):
            return str(iu.get('url') or '')
        if isinstance(iu, str):
            return iu
        return str(part.get('url') or '')
    return ''


def _sanitize_messages(body: dict) -> None:
    """小浣熊出站前的消息级兼容兜底（不改网关透传层，仅在小浣熊适配层生效）：

    1. 伪图片引用降级：部分下游客户端会把历史图片剥成 `blobref:image/png;<sha256>` 内部哈希，
       不含真实图片字节，直发上游必吃 400（unsupported image url），并导致该会话后续每轮都报 400；
       将其降级为 `[image omitted: ...]` 文本块以保住多轮会话。
    2. 多模态分块兼容：将 Responses 风格的 `input_text` 分块无损归一为标准 `text` 分块；
       当单条消息包含多个分块时，剔除其中夹杂的纯空文本块（`text == ""`），避免 Kimi 多模态接口报
       `Invalid request: text content is empty`（若全部为空则至少保留首块，不删成空数组）。
    3. `/v1/chat/completions` 直通时的 `reasoning_content` 补位：DeepSeek / Kimi 思考模式下要求
       带 `tool_calls`（或当前轮工具循环内）的 `assistant` 消息必须回传非空 `reasoning_content`
       （上游校验 `len > 0` 且不 trim）。若客户端改用 `reasoning` 字段则无损复制，若完全漏传则补单空格 `' '`；
       普通非工具对话与显式关闭思考的请求保持原样不注入。
    """
    msgs = body.get('messages')
    if not isinstance(msgs, list) or not msgs:
        return

    thinking = body.get('thinking')
    thinking_disabled = (
        (isinstance(thinking, dict) and str(thinking.get('type') or '').strip().lower() == 'disabled')
        or str(body.get('reasoning_effort') or '').strip().lower() == 'none'
    )

    last_user_idx = -1
    for idx, m in enumerate(msgs):
        if isinstance(m, dict) and m.get('role') == 'user':
            last_user_idx = idx

    changed = False
    new_msgs: list[Any] = []
    for idx, m in enumerate(msgs):
        if not isinstance(m, dict):
            new_msgs.append(m)
            continue
        cur = m
        content = cur.get('content')
        if isinstance(content, list):
            content_changed = False
            new_parts: list[Any] = []
            for part in content:
                if isinstance(part, dict):
                    raw_url = _extract_part_image_url(part).strip()
                    if raw_url.lower().startswith('blobref:'):
                        new_parts.append({'type': 'text', 'text': f'[image omitted: {raw_url}]'})
                        content_changed = True
                        continue
                    if part.get('type') == 'input_text' and 'text' in part:
                        new_parts.append({'type': 'text', 'text': str(part.get('text') or '')})
                        content_changed = True
                        continue
                new_parts.append(part)
            if len(new_parts) > 1:
                filtered = [
                    p for p in new_parts
                    if not (isinstance(p, dict) and p.get('type') == 'text' and str(p.get('text') or '') == '')
                ]
                if len(filtered) != len(new_parts):
                    new_parts = filtered if filtered else [new_parts[0]]
                    content_changed = True
            if content_changed:
                cur = dict(cur)
                cur['content'] = new_parts
                changed = True

        if cur.get('role') == 'assistant':
            rc = cur.get('reasoning_content')
            has_rc = isinstance(rc, str) and len(rc) > 0
            if not has_rc:
                r_alt = cur.get('reasoning')
                if isinstance(r_alt, str) and len(r_alt) > 0:
                    if cur is m:
                        cur = dict(cur)
                    cur['reasoning_content'] = r_alt
                    changed = True
                elif (not thinking_disabled) and (
                    bool(cur.get('tool_calls')) or (last_user_idx >= 0 and idx > last_user_idx)
                ):
                    if cur is m:
                        cur = dict(cur)
                    cur['reasoning_content'] = ' '
                    changed = True

        new_msgs.append(cur)

    if changed:
        body['messages'] = new_msgs


async def chat(body: Any) -> httpx.Response:
    if not isinstance(body, dict):
        return _json_response(400, _oai_error(400, '请求体必须是 JSON 对象', 'invalid_request',
                                              'invalid_request_error'))
    if not isinstance(body.get('model'), str) or not body['model'].strip():
        return _json_response(400, _oai_error(400, '缺少 model', 'invalid_model',
                                              'invalid_request_error'))
    if not isinstance(body.get('messages'), list) or not body['messages']:
        return _json_response(400, _oai_error(400, 'messages 不能为空', 'invalid_request',
                                              'invalid_request_error'))
    body = dict(body)
    _lift_max_tokens(body)
    _sanitize_model_params(body)
    _sanitize_messages(body)
    if is_office_model(body.get('model')):
        return await _office({**body, 'model': xhx.OFFICE_MODEL})
    if not body.get('stream'):
        status, payload, label = await _v1_call(body)
        return _json_response(status, payload, label)
    mode = stream_mode_for_model(body.get('model'))
    if mode == 'v1':
        return await _synth_stream(body)
    return await _v2_stream(body, fallback=(mode == 'auto'))


async def models_payload() -> dict:
    from . import modelcatalog

    cat = await modelcatalog.catalog()
    data = []
    for m in cat.get('models') or []:
        entry = {
            'id': m['id'],
            'object': 'model',
            'created': 0,
            'owned_by': 'xiaohuanxiong',
            'name': m.get('name') or m['id'],
            'description': m.get('description') or '',
            'context_length': m.get('context_length') or 0,
            'max_output_tokens': m.get('max_output_tokens') or 0,
            'supports_images': m.get('supports_images'),
            'supports_reasoning': bool(m.get('supports_reasoning')),
        }
        data.append(entry)
    return {'object': 'list', 'data': data}


class XhxTransport(httpx.AsyncBaseTransport):
    """挂在 `config.XHX_INTERNAL_BASE` 上的进程内上游。"""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip('/') or '/'
        method = request.method.upper()
        try:
            if method == 'GET' and path == '/healthz':
                s = xhxaccounts.summary()
                return _json_response(200, {'status': 'ok', 'accounts': s['total'],
                                             'healthy': s['healthy']})
            if method == 'GET' and path in ('/v1/models', '/models'):
                return _json_response(200, await models_payload())
            if method == 'GET' and path == '/status':
                return _json_response(200, xhxaccounts.pool_status())
            if method == 'POST' and path in ('/v1/chat/completions', '/v2/chat/completions',
                                             '/chat/completions'):
                raw = await request.aread()
                try:
                    body = json.loads(raw.decode('utf-8') or '{}')
                except Exception:  # noqa: BLE001
                    return _json_response(400, _oai_error(400, '请求体不是合法 JSON',
                                                          'invalid_json', 'invalid_request_error'))
                return await chat(body)
        except Exception as exc:  # noqa: BLE001 —— 适配层自身的异常也要回成 OpenAI 错误
            logger.exception('小浣熊适配层异常')
            return _json_response(500, _oai_error(500, f'适配层异常：{err_text(exc)}', 'internal_error'))
        return _json_response(404, _oai_error(404, f'未知路径 {method} {path}', 'not_found',
                                              'invalid_request_error'))
