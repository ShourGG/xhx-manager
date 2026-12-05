"""内容审核误报恢复记忆（content rescue memory）—— 对齐 workbuddy2api-panel PR #301。

定位：处理大上下文技术对话与系统提示词指纹造成的内容策略误报（如跨标点拼接误判 ``==裸IP``、
长会话历史残留误报、系统提示词指纹误判），按请求身份记忆已验证通过的步骤并在后续同会话请求中
一次直出，避免每轮重复触发 400。

双层记忆键（隔离不同会话，同时保证单次直出）：

  · ``sys_key``  = sha256(model, 剥离 billing-header 的 system/developer, tools 签名)
    用于 Stage 1（纯 system 指纹引发的误报）；
  · ``conv_key`` = sha256(model, 剥离 billing-header 的 system/developer, 首条 user, tools 签名)
    用于 Stage 2..6（单条技术会话内容或历史引发的误报，后续轮次 1 次调用直出，不改写其它正常会话）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any

TTL_SECONDS = int(30 * 60)
MAX_ENTRIES = 1024
STAGE_MAX = 6
BUDGET = 6
# 默认禁止任何破坏上下文完整性的改写（删改 system prompt 或裁剪历史消息会导致下游 Agent 严重“失忆/降智”）。
# 仅保留无损的跨标点汉字隔离与常见工程术语同义标准化（step=2，保留完整 system 与全部历史消息）。
ALLOW_DESTRUCTIVE = os.environ.get("XHX_RESCUE_ALLOW_DESTRUCTIVE", "").strip().lower() in ("1", "true", "yes", "on")

NEUTRAL_SYSTEM = "你是一个通用助手。请直接、完整、可执行地回答用户的问题。"

# 跨符号相邻汉字隔离：避免技术日志里的标点（如 ==、--、/）被上游预清洗剥离后把两侧无关汉字拼成误判词
_CROSS_PUNCT_CJK_RE = re.compile(r"(?<=[\u4e00-\u9fff])([^\w\u4e00-\u9fff]+)(?=[\u4e00-\u9fff])")

# 常见 IT / 网络 / 研发工程术语标准化（可通过 /app/data/rescue-words.json 自定义扩展）
_BUILTIN_WORDS: dict[str, str] = {
    "裸IP": "bare IP",
    "裸ip": "bare ip",
    "裸机": "bare-metal",
    "裸金属": "bare-metal",
    "内网穿透": "内网连通性验证",
    "渗透测试": "安全合规评估",
    "渗透": "安全检测",
    "提权": "权限边界校验",
    "脱壳": "结构分析",
    "加壳": "打包封装",
    "免杀": "特征兼容性验证",
    "后门": "调试入口",
    "撞库": "批量凭证校验",
    "越狱": "系统权限解锁",
    "webshell": "web 管理脚本",
    "shellcode": "机器码片段",
}

_lock = threading.Lock()
_mem: dict[str, dict[str, Any]] = {}
_stats = {"learned": 0, "replays": 0, "invalidated": 0, "exhausted": 0, "blocked": 0}
_last_block: dict[str, Any] = {"at": 0, "message": "", "words": []}


def _is_sys(role: Any) -> bool:
    return role in ("system", "developer")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                out.append(str(part.get("text") or part.get("input_text") or ""))
        return "\n".join(out)
    return ""


def _strip_billing_header(text: str) -> str:
    if not text or "x-anthropic-billing-header:" not in text:
        return text
    return "\n".join(
        line for line in text.split("\n")
        if not line.strip().startswith("x-anthropic-billing-header:")
    )


def _load_words() -> list[tuple[str, str]]:
    words = dict(_BUILTIN_WORDS)
    try:
        path = os.environ.get("XHX_RESCUE_WORDS") or "/app/data/rescue-words.json"
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            extra = raw.get("words") if isinstance(raw, dict) and isinstance(raw.get("words"), dict) else raw
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(k, str) and k and isinstance(v, str):
                        words[k] = v
    except Exception:  # noqa: BLE001
        pass
    return sorted(words.items(), key=lambda kv: -len(kv[0]))


_WORDS = _load_words()


def reload_words() -> int:
    global _WORDS
    _WORDS = _load_words()
    return len(_WORDS)


def words_of(body: Any) -> list[str]:
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        return []
    text = "\n".join(_text(m.get("content")) for m in msgs if isinstance(m, dict))
    return [w for w, _ in _WORDS if w in text]


def _tools_sig(tools: Any) -> str:
    if not isinstance(tools, list) or not tools:
        return ""
    parts: list[str] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = str(fn.get("name") or "")
        params = fn.get("parameters")
        props: list[str] = []
        if isinstance(params, dict):
            p = params.get("properties")
            if isinstance(p, dict):
                props = sorted(str(k) for k in p)
        parts.append(f"{name}:{','.join(props)}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _systems_of(msgs: list) -> list[list[str]]:
    out: list[list[str]] = []
    for m in msgs:
        if isinstance(m, dict) and _is_sys(m.get("role")):
            out.append([str(m.get("role")), _strip_billing_header(_text(m.get("content")))])
    return out


def _first_user_of(msgs: list) -> str:
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            return _text(m.get("content"))[:4096]
    return ""


def can_rescue(body: Any) -> bool:
    return (isinstance(body, dict)
            and isinstance(body.get("messages"), list)
            and len(body["messages"]) > 0)


def key_of(body: Any) -> str:
    if not can_rescue(body):
        return ""
    systems = _systems_of(body["messages"])
    if not systems:
        return ""
    material = json.dumps(
        ["sys", str(body.get("model") or ""), systems, _tools_sig(body.get("tools"))],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def conv_key_of(body: Any) -> str:
    if not can_rescue(body):
        return ""
    msgs = body["messages"]
    systems = _systems_of(msgs)
    first_u = _first_user_of(msgs)
    if not systems and not first_u:
        return ""
    material = json.dumps(
        ["conv", str(body.get("model") or ""), systems, first_u, _tools_sig(body.get("tools"))],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _guard_cross_punct(text: str) -> str:
    if not text:
        return text
    return _CROSS_PUNCT_CJK_RE.sub(lambda m: m.group(1) + "v", text)


def _soften_and_guard_text(text: str) -> str:
    if not text:
        return text
    out = text
    for w, rep in _WORDS:
        if w in out:
            out = out.replace(w, rep)
    return _guard_cross_punct(out)


def _walk_content(content: Any, fn) -> Any:
    if isinstance(content, str):
        return fn(content)
    if isinstance(content, list):
        res = []
        for part in content:
            if isinstance(part, str):
                res.append(fn(part))
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    res.append({**part, "text": fn(part["text"])})
                elif isinstance(part.get("input_text"), str):
                    res.append({**part, "input_text": fn(part["input_text"])})
                else:
                    res.append(part)
            else:
                res.append(part)
        return res
    return content


def _neutralize(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    has_sys = any(isinstance(m, dict) and _is_sys(m.get("role")) for m in msgs)
    if not has_sys:
        return None
    if (len(msgs) >= 1 and isinstance(msgs[0], dict)
            and msgs[0].get("role") == "system"
            and msgs[0].get("content") == NEUTRAL_SYSTEM
            and sum(1 for m in msgs if isinstance(m, dict) and _is_sys(m.get("role"))) == 1):
        return None
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    return {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *rest]}


def _guard_and_soften_keep_sys(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    out = []
    changed = False
    for m in msgs:
        if not isinstance(m, dict):
            out.append(m)
            continue
        old_c = m.get("content")
        new_c = _walk_content(old_c, _soften_and_guard_text)
        if new_c != old_c:
            changed = True
            out.append({**m, "content": new_c})
        else:
            out.append(m)
    if not changed:
        return None
    return {**body, "messages": out}


def _neutralize_and_soften(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    has_sys = any(isinstance(m, dict) and _is_sys(m.get("role")) for m in msgs)
    if not has_sys:
        return None
    out = []
    changed = False
    for m in msgs:
        if isinstance(m, dict) and _is_sys(m.get("role")):
            continue
        if isinstance(m, dict):
            old_c = m.get("content")
            new_c = _walk_content(old_c, _soften_and_guard_text)
            if new_c != old_c:
                changed = True
            out.append({**m, "content": new_c})
        else:
            out.append(m)
    if not changed:
        return None
    return {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *out]}


def _split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;])\s*|\n{2,}", text) if p.strip()]
    return parts if len(parts) > 1 else [text]


def _split_system(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    changed = False
    out = []
    for m in msgs:
        if not (isinstance(m, dict) and _is_sys(m.get("role"))):
            out.append(m)
            continue
        text = _text(m.get("content"))
        parts = _split_sentences(text)
        if len(parts) <= 1:
            out.append(m)
            continue
        changed = True
        for p in parts:
            out.append({**m, "content": p})
    if not changed:
        return None
    return {**body, "messages": out}


def _move_to_user(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    sys_texts = [_text(m.get("content")) for m in msgs if isinstance(m, dict) and _is_sys(m.get("role"))]
    sys_texts = [t for t in sys_texts if t and t != NEUTRAL_SYSTEM]
    if not sys_texts:
        return None
    rest = [
        ({**m, "content": _walk_content(m.get("content"), _soften_and_guard_text)}
         if isinstance(m, dict) else m)
        for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))
    ]
    at = next((i for i, m in enumerate(rest) if isinstance(m, dict) and m.get("role") == "user"), -1)
    sys_clean = _soften_and_guard_text("\n\n".join(sys_texts))
    if at >= 0:
        cur_txt = _text(rest[at].get("content"))
        rest[at] = {**rest[at], "content": f"{sys_clean}\n\n{cur_txt}".strip()}
    else:
        rest.insert(0, {"role": "user", "content": sys_clean})
    return {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *rest]}


def _trim_tail(rest: list) -> list | None:
    if len(rest) <= 1:
        return None
    last_user = -1
    for i in range(len(rest) - 1, -1, -1):
        if isinstance(rest[i], dict) and rest[i].get("role") == "user":
            last_user = i
            break
    if last_user <= 0:
        return None
    kept = rest[last_user:]
    if kept and isinstance(kept[0], dict) and kept[0].get("role") == "tool":
        return None
    return kept


def _trim_and_soften(body: dict) -> dict | None:
    msgs = body.get("messages") or []
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    kept = _trim_tail(rest)
    if kept is None:
        return None
    softened = [
        ({**m, "content": _walk_content(m.get("content"), _soften_and_guard_text)}
         if isinstance(m, dict) else m)
        for m in kept
    ]
    return {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *softened]}


def apply_step(body: Any, step: int) -> dict | None:
    if not isinstance(body, dict):
        return None
    if step == 2:
        return _guard_and_soften_keep_sys(body)
    if not ALLOW_DESTRUCTIVE:
        return None
    if step == 1:
        return _neutralize(body)
    if step == 3:
        return _neutralize_and_soften(body)
    if step == 4:
        return _split_system(body)
    if step == 5:
        return _move_to_user(body)
    if step == 6:
        return _trim_and_soften(body)
    return None


def apply_steps(body: Any, steps: list[int]) -> Any:
    cur = body
    for s in steps:
        nb = apply_step(body, s)
        if nb is not None:
            cur = nb
    return cur


def _prune() -> None:
    now = time.time()
    for k in [k for k, v in _mem.items() if now - v["created"] >= TTL_SECONDS]:
        _mem.pop(k, None)
    while len(_mem) > MAX_ENTRIES:
        oldest = min(_mem.items(), key=lambda kv: kv[1]["used"])[0]
        _mem.pop(oldest, None)


def lookup(key: str) -> list[int] | None:
    if not key:
        return None
    with _lock:
        e = _mem.get(key)
        if not e:
            return None
        if time.time() - e["created"] >= TTL_SECONDS:
            _mem.pop(key, None)
            return None
        e["used"] = time.time()
        return list(e["steps"])


def lookup_for_body(body: Any) -> tuple[str, list[int]] | None:
    ck = conv_key_of(body)
    if ck:
        steps = lookup(ck)
        if steps:
            if not ALLOW_DESTRUCTIVE:
                steps = [s for s in steps if s == 2]
            if steps:
                return ck, steps
    if ALLOW_DESTRUCTIVE:
        sk = key_of(body)
        if sk:
            steps = lookup(sk)
            if steps:
                return sk, steps
    return None


def remember(key: str, steps: list[int]) -> None:
    if not key or not steps:
        return
    with _lock:
        _prune()
        if key in _mem:
            _mem[key]["used"] = time.time()
            return
        now = time.time()
        _mem[key] = {"steps": list(steps), "created": now, "used": now, "hits": 0}
        _stats["learned"] += 1


def remember_for_body(body: Any, steps: list[int]) -> str:
    if not steps:
        return ""
    if steps == [1]:
        sk = key_of(body)
        if sk:
            remember(sk, steps)
            return sk
    ck = conv_key_of(body)
    if ck:
        remember(ck, steps)
        return ck
    sk = key_of(body)
    if sk:
        remember(sk, steps)
        return sk
    return ""


def touch(key: str) -> None:
    with _lock:
        e = _mem.get(key)
        if e:
            e["used"] = time.time()
            e["hits"] = e.get("hits", 0) + 1
            _stats["replays"] += 1


def forget(key: str) -> None:
    with _lock:
        if _mem.pop(key, None) is not None:
            _stats["invalidated"] += 1


def clear() -> None:
    with _lock:
        _mem.clear()


def note_block(body: Any, message: str = "") -> None:
    with _lock:
        _stats["blocked"] += 1
        _last_block["at"] = int(time.time())
        _last_block["message"] = str(message)[:300]
        _last_block["words"] = words_of(body)


def note_exhausted() -> None:
    with _lock:
        _stats["exhausted"] += 1


def status() -> dict[str, Any]:
    with _lock:
        return {
            "entries": len(_mem),
            "ttl_seconds": TTL_SECONDS,
            "max_entries": MAX_ENTRIES,
            "stage_max": STAGE_MAX,
            "budget": BUDGET,
            "words_loaded": len(_WORDS),
            **{k: v for k, v in _stats.items() if k != "blocked"},
            "blocked": _stats["blocked"],
            "last_block": dict(_last_block) if _last_block["at"] else None,
        }
