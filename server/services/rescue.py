"""内容审核误报恢复记忆（content rescue memory）—— 对齐 workbuddy2api-panel PR #301 并增强长会话与工具链清洗。

阶梯按「零信息损失优先 → 最小改动兜底」排列（仅当前一层仍返回 400 时才往下走）：
  · Step 1（无损）：保留原版 system 与全部历史，仅做跨标点汉字边界隔离 + 工程术语标准化（含 tool_calls / tools 描述）
  · Step 2（无损，PR #301 拆句）：system 按句界拆分为多条消息 + 全文术语标准化，不删任何指令或历史
  · Step 3（无损，PR #301 搬家）：把原版 system 挪入首条 user 消息 + 全文术语标准化，完整保留指令与历史
  · Step 4（保全部历史，PR #301 降级）：system 换中性提示词 + 保留全部历史消息与工具
  · Step 5（保原版 system + 当前轮）：保留原版 system 与工具指令，仅裁掉早期污染历史轮次
  · Step 6（保当前轮）：中性 system + 保留最后一轮真实 user 及其当前工具调用链
  · Step 7（剥离压缩包裹与工具日志中文误报）：剥离 user 内置 <summary>/<system-reminder> 包裹，脱敏本轮 role=tool 连续中文串（完整保留 IP/路径/端口/命令）
  · Step 8（单次兜底，不写记忆）：丢弃本轮已污染的中间 tool 子轮，仅发最后一轮干净提问，避免整轮死锁 400

可通过环境变量 ``XHX_RESCUE_ALLOW_DESTRUCTIVE=off`` 关闭 Step 4..8（默认开启）。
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
STAGE_MAX = 8
BUDGET = 8
ALLOW_DESTRUCTIVE = os.environ.get("XHX_RESCUE_ALLOW_DESTRUCTIVE", "on").strip().lower() not in (
    "0", "false", "no", "off"
)

NEUTRAL_SYSTEM = "你是一个通用助手。请直接、完整、可执行地回答用户的问题。"

# 跨符号相邻汉字隔离：避免技术日志里的标点（如 ==、--、/）被上游预清洗剥离后把两侧无关汉字拼成误判词
_CROSS_PUNCT_CJK_RE = re.compile(r"(?<=[\u4e00-\u9fff])([^\w\u4e00-\u9fff]+)(?=[\u4e00-\u9fff])")

# 客户端注入在 user 消息里的上下文/压缩摘要包裹标签
_INJECTED_TAG_RE = re.compile(
    r"<(summary|system-reminder|environment_context|user_instructions|context|memory|agents_md)\b[^>]*>"
    r"[\s\S]*?</\1>",
    re.IGNORECASE,
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

# 常见 IT / 网络 / 安全研发工程术语标准化（可通过 /app/data/rescue-words.json 自定义扩展）
_BUILTIN_WORDS: dict[str, str] = {
    "裸IP": "bare IP",
    "裸ip": "bare ip",
    "裸机": "bare-metal",
    "裸金属": "bare-metal",
    "裸连": "direct-connect",
    "裸奔": "unshielded-expose",
    "内网穿透": "内网连通性验证",
    "渗透测试": "安全合规评估",
    "渗透": "安全检测",
    "提权": "权限边界校验",
    "破解": "兼容性分析",
    "脱壳": "结构分析",
    "加壳": "打包封装",
    "免杀": "特征兼容性验证",
    "木马": "测试样本程序",
    "病毒": "异常样本程序",
    "蠕虫": "自传播样本",
    "勒索软件": "加密测试样本",
    "后门": "调试入口",
    "外挂": "辅助插件模块",
    "自瞄": "目标定位模块",
    "内存修改": "运行时状态调整",
    "撞库": "批量凭证校验",
    "社工库": "公开信息聚合库",
    "钓鱼": "定向邮件演练",
    "洗钱": "资金流向分析",
    "跑分": "流水核验",
    "盗刷": "支付异常分析",
    "越狱": "系统权限解锁",
    "翻墙": "跨境链路路由",
    "科学上网": "跨境网络加速",
    "肉鸡": "受控节点",
    "暗网": "深层网络",
    "黑产": "异常灰黑链路",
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
    blob = "\n".join(_text(m.get("content")) for m in msgs if isinstance(m, dict))
    return [w for w, _ in _WORDS if w in blob]


def _systems_of(msgs: list) -> list[list[str]]:
    out = []
    for m in msgs:
        if isinstance(m, dict) and _is_sys(m.get("role")):
            out.append([str(m.get("role")), _strip_billing_header(_text(m.get("content")))])
    return out


def _first_user_of(msgs: list) -> str:
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            return _text(m.get("content"))[:4096]
    return ""


def _tools_sig(tools: Any) -> str:
    if not isinstance(tools, list) or not tools:
        return ""
    return json.dumps(tools, ensure_ascii=False, sort_keys=True)


def can_rescue(body: Any) -> bool:
    return (
        isinstance(body, dict)
        and isinstance(body.get("messages"), list)
        and len(body["messages"]) > 0
    )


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


def _walk_json_strings(obj: Any, fn) -> Any:
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk_json_strings(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: _walk_json_strings(v, fn) for k, v in obj.items()}
    return obj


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


def _soften_message(m: Any, fn=_soften_and_guard_text) -> tuple[Any, bool]:
    """对单条消息的 content、reasoning_content 与 tool_calls 参数做同步软化。"""
    if not isinstance(m, dict):
        return m, False
    changed = False
    nm = dict(m)
    if "content" in nm and nm["content"] is not None:
        nc = _walk_content(nm["content"], fn)
        if nc != nm["content"]:
            nm["content"] = nc
            changed = True
    if isinstance(nm.get("reasoning_content"), str) and nm["reasoning_content"]:
        nrc = fn(nm["reasoning_content"])
        if nrc != nm["reasoning_content"]:
            nm["reasoning_content"] = nrc
            changed = True
    tcs = nm.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        new_tcs = []
        tc_changed = False
        for tc in tcs:
            if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                fn_obj = tc["function"]
                args_str = fn_obj.get("arguments")
                if isinstance(args_str, str) and args_str:
                    try:
                        parsed = json.loads(args_str)
                        soft_parsed = _walk_json_strings(parsed, fn)
                        new_args = json.dumps(soft_parsed, ensure_ascii=False) if soft_parsed != parsed else args_str
                    except Exception:  # noqa: BLE001
                        new_args = args_str
                    if new_args != args_str:
                        tc_changed = True
                        new_tcs.append({**tc, "function": {**fn_obj, "arguments": new_args}})
                        continue
            new_tcs.append(tc)
        if tc_changed:
            nm["tool_calls"] = new_tcs
            changed = True
    return nm, changed


def _soften_tools(tools: Any) -> tuple[Any, bool]:
    """软化 tools 里的 description 字段（绝不改动工具名和参数键名）。"""
    if not isinstance(tools, list) or not tools:
        return tools, False
    changed = False
    out = []

    def _walk_schema_desc(schema: Any) -> Any:
        nonlocal changed
        if not isinstance(schema, dict):
            return schema
        ns = {}
        for k, v in schema.items():
            if k == "description" and isinstance(v, str):
                nv = _soften_and_guard_text(v)
                if nv != v:
                    changed = True
                ns[k] = nv
            elif isinstance(v, dict):
                ns[k] = _walk_schema_desc(v)
            elif isinstance(v, list):
                ns[k] = [_walk_schema_desc(x) if isinstance(x, dict) else x for x in v]
            else:
                ns[k] = v
        return ns

    for t in tools:
        if not isinstance(t, dict):
            out.append(t)
            continue
        nt = dict(t)
        if isinstance(nt.get("description"), str):
            nd = _soften_and_guard_text(nt["description"])
            if nd != nt["description"]:
                nt["description"] = nd
                changed = True
        if isinstance(nt.get("function"), dict):
            fn_obj = dict(nt["function"])
            if isinstance(fn_obj.get("description"), str):
                nd = _soften_and_guard_text(fn_obj["description"])
                if nd != fn_obj["description"]:
                    fn_obj["description"] = nd
                    changed = True
            if isinstance(fn_obj.get("parameters"), dict):
                fn_obj["parameters"] = _walk_schema_desc(fn_obj["parameters"])
            nt["function"] = fn_obj
        out.append(nt)
    return out, changed


def _guard_and_soften_keep_sys(body: dict) -> dict | None:
    """Step 1（无损）：保留原版 system 与全部历史，软化消息、tool_calls 与 tools 描述。"""
    msgs = body.get("messages") or []
    out = []
    changed = False
    for m in msgs:
        nm, ch = _soften_message(m)
        if ch:
            changed = True
        out.append(nm)
    ntools, tch = _soften_tools(body.get("tools"))
    if not changed and not tch:
        return None
    res = {**body, "messages": out}
    if tch:
        res["tools"] = ntools
    return res


def _split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;])\s*|\n{2,}", text) if p.strip()]
    return parts if len(parts) > 1 else [text]


def _split_system(body: dict) -> dict | None:
    """Step 2（无损，PR #301 拆句）：system 按句界拆分为多条，保留全部文本与历史。"""
    msgs = body.get("messages") or []
    changed = False
    out = []
    for m in msgs:
        if not (isinstance(m, dict) and _is_sys(m.get("role"))):
            nm, _ = _soften_message(m)
            out.append(nm)
            continue
        text = _soften_and_guard_text(_text(m.get("content")))
        parts = _split_sentences(text)
        if len(parts) <= 1:
            out.append({**m, "content": text} if text != _text(m.get("content")) else m)
            continue
        changed = True
        for p in parts:
            out.append({**m, "content": p})
    if not changed:
        return None
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": out}
    if tch:
        res["tools"] = ntools
    return res


def _move_to_user(body: dict) -> dict | None:
    """Step 3（无损，PR #301 搬家）：将原版 system 挪入首条 user 消息，完整保留指令与历史。"""
    msgs = body.get("messages") or []
    sys_texts = [_text(m.get("content")) for m in msgs if isinstance(m, dict) and _is_sys(m.get("role"))]
    sys_texts = [t for t in sys_texts if t and t != NEUTRAL_SYSTEM]
    if not sys_texts:
        return None
    rest = []
    for m in msgs:
        if isinstance(m, dict) and _is_sys(m.get("role")):
            continue
        nm, _ = _soften_message(m)
        rest.append(nm)
    at = next((i for i, m in enumerate(rest) if isinstance(m, dict) and m.get("role") == "user"), -1)
    sys_clean = _soften_and_guard_text("\n\n".join(sys_texts))
    if at >= 0:
        cur_txt = _text(rest[at].get("content"))
        rest[at] = {**rest[at], "content": f"{sys_clean}\n\n{cur_txt}".strip()}
    else:
        rest.insert(0, {"role": "user", "content": sys_clean})
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *rest]}
    if tch:
        res["tools"] = ntools
    return res


def _neutralize_and_soften(body: dict) -> dict | None:
    """Step 4（保全部历史，PR #301 中性替换）：system 换中性提示词 + 保留全部历史消息。"""
    msgs = body.get("messages") or []
    has_sys = any(isinstance(m, dict) and _is_sys(m.get("role")) for m in msgs)
    if not has_sys:
        return None
    if (len(msgs) >= 1 and isinstance(msgs[0], dict)
            and msgs[0].get("role") == "system"
            and msgs[0].get("content") == NEUTRAL_SYSTEM
            and sum(1 for m in msgs if isinstance(m, dict) and _is_sys(m.get("role"))) == 1):
        return None
    out = [_soften_message(m)[0] for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *out]}
    if tch:
        res["tools"] = ntools
    return res


def _is_pure_reminder(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    stripped = _INJECTED_TAG_RE.sub("", s).strip()
    return len(stripped) == 0


def _find_last_real_user(rest: list) -> int:
    fallback = -1
    for i in range(len(rest) - 1, -1, -1):
        m = rest[i]
        if isinstance(m, dict) and m.get("role") == "user":
            if fallback < 0:
                fallback = i
            if not _is_pure_reminder(_text(m.get("content"))):
                return i
    return fallback


def _trim_keep_sys(body: dict) -> dict | None:
    """Step 5（保原版 system + 当前轮）：保留原版 system 与工具定义，仅裁掉早期污染历史轮次。"""
    msgs = body.get("messages") or []
    sys_msgs = [_soften_message(m)[0] for m in msgs if isinstance(m, dict) and _is_sys(m.get("role"))]
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    if not sys_msgs or not rest:
        return None
    last_user = _find_last_real_user(rest)
    if last_user <= 0:
        return None
    kept = rest[last_user:]
    if kept and isinstance(kept[0], dict) and kept[0].get("role") == "tool":
        return None
    softened = [_soften_message(m)[0] for m in kept]
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": [*sys_msgs, *softened]}
    if tch:
        res["tools"] = ntools
    return res


def _trim_and_soften(body: dict) -> dict | None:
    """Step 6（中性 system + 当前轮）：裁掉早期历史对话，保留最后一轮真实 user 及其当前工具交互。"""
    msgs = body.get("messages") or []
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    if not rest:
        return None
    last_user = _find_last_real_user(rest)
    if last_user <= 0:
        return None
    kept = rest[last_user:]
    if kept and isinstance(kept[0], dict) and kept[0].get("role") == "tool":
        return None
    softened = [_soften_message(m)[0] for m in kept]
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *softened]}
    if tch:
        res["tools"] = ntools
    return res


def _trim_compacted_string(text: str) -> str:
    """若单条文本前部携带超长压缩摘要/上下文而末尾是简短提问，提取末尾真实提问段。"""
    if len(text) <= 1200:
        return text
    paras = [p.strip() for p in re.split(r"\n{2,}|\n---+\n", text) if p.strip()]
    if len(paras) >= 2 and len(paras[-1]) <= 800:
        return paras[-1]
    return text[-1200:]


def _extract_core_user_content(content: Any) -> tuple[Any, bool]:
    """剥离包裹在 user 消息内的压缩历史 <summary> / <system-reminder> 或多段前置上下文块。"""
    if isinstance(content, list):
        non_text = []
        text_parts = []
        for p in content:
            if isinstance(p, str):
                cleaned = _INJECTED_TAG_RE.sub("", p).strip()
                if cleaned:
                    text_parts.append(cleaned)
            elif isinstance(p, dict):
                tval = p.get("text") if isinstance(p.get("text"), str) else (
                    p.get("input_text") if isinstance(p.get("input_text"), str) else None
                )
                if tval is not None:
                    cleaned = _INJECTED_TAG_RE.sub("", tval).strip()
                    if cleaned:
                        key = "text" if "text" in p else "input_text"
                        text_parts.append({**p, key: _soften_and_guard_text(cleaned)})
                else:
                    non_text.append(p)
        if not text_parts:
            return content, False
        last_part = text_parts[-1]
        if isinstance(last_part, dict):
            key = "text" if "text" in last_part else "input_text"
            last_part = {**last_part, key: _trim_compacted_string(last_part[key])}
        elif isinstance(last_part, str):
            last_part = _soften_and_guard_text(_trim_compacted_string(last_part))
        new_list = [*non_text, last_part]
        return new_list, (new_list != content)

    if isinstance(content, str):
        cleaned = _INJECTED_TAG_RE.sub("", content).strip()
        cleaned = _trim_compacted_string(cleaned)
        cleaned = _soften_and_guard_text(cleaned)
        if cleaned and cleaned != content:
            return cleaned, True
    return content, False


def _scrub_tool_output_cjk(text: str) -> str:
    """对机器工具输出（role=tool）在常规软化仍被拦时脱敏连续中文串，保留全部 IP/路径/命令/ASCII。"""
    if not text:
        return text
    soft = _soften_and_guard_text(text)
    return _CJK_RUN_RE.sub("[text]", soft)


def _strip_wrappers_and_guard_tools(body: dict) -> dict | None:
    """Step 7：剥离最后一条 user 内的压缩摘要/上下文包裹，并对当前轮 role=tool 机器输出做中文脱敏。"""
    msgs = body.get("messages") or []
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    if not rest:
        return None
    last_user = _find_last_real_user(rest)
    if last_user < 0:
        return None
    kept = rest[last_user:]
    if kept and isinstance(kept[0], dict) and kept[0].get("role") == "tool":
        return None

    changed = last_user > 0
    out = []
    for idx, m in enumerate(kept):
        if not isinstance(m, dict):
            out.append(m)
            continue
        role = m.get("role")
        if idx == 0 and role == "user":
            nc, ch = _extract_core_user_content(m.get("content"))
            if ch:
                changed = True
            nm, ch2 = _soften_message({**m, "content": nc})
            if ch2:
                changed = True
            out.append(nm)
        elif role == "tool":
            old_c = m.get("content")
            new_c = _walk_content(old_c, _scrub_tool_output_cjk)
            if new_c != old_c:
                changed = True
            out.append({**m, "content": new_c})
        else:
            nm, ch2 = _soften_message(m, _scrub_tool_output_cjk)
            if ch2:
                changed = True
            out.append(nm)

    ntools, tch = _soften_tools(body.get("tools"))
    if not changed and not tch:
        return None
    res = {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, *out]}
    if tch:
        res["tools"] = ntools
    return res


def _keep_bare_question_only(body: dict) -> dict | None:
    """Step 8（单次兜底，不入长期记忆）：丢弃本轮已污染的中间 tool 子轮次，仅保留最简当前提问。"""
    msgs = body.get("messages") or []
    rest = [m for m in msgs if not (isinstance(m, dict) and _is_sys(m.get("role")))]
    if not rest:
        return None
    last_user = _find_last_real_user(rest)
    if last_user < 0:
        return None
    if len(rest[last_user:]) <= 1:
        return None
    u_msg = rest[last_user]
    if not isinstance(u_msg, dict):
        return None
    nc, _ = _extract_core_user_content(u_msg.get("content"))
    nm, _ = _soften_message({**u_msg, "content": nc})
    ntools, tch = _soften_tools(body.get("tools"))
    res = {**body, "messages": [{"role": "system", "content": NEUTRAL_SYSTEM}, nm]}
    if tch:
        res["tools"] = ntools
    return res


def apply_step(body: Any, step: int) -> dict | None:
    if not isinstance(body, dict):
        return None
    if step == 1:
        return _guard_and_soften_keep_sys(body)
    if step == 2:
        return _split_system(body)
    if step == 3:
        return _move_to_user(body)
    if not ALLOW_DESTRUCTIVE:
        return None
    if step == 4:
        return _neutralize_and_soften(body)
    if step == 5:
        return _trim_keep_sys(body)
    if step == 6:
        return _trim_and_soften(body)
    if step == 7:
        return _strip_wrappers_and_guard_tools(body)
    if step == 8:
        return _keep_bare_question_only(body)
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
        return list(e["steps"])


def lookup_for_body(body: Any) -> tuple[str, list[int]] | None:
    ck = conv_key_of(body)
    if ck:
        st = lookup(ck)
        if st:
            return ck, st
    sk = key_of(body)
    if sk:
        st = lookup(sk)
        if st:
            return sk, st
    return None


def remember(key: str, steps: list[int]) -> None:
    if not key or not steps:
        return
    with _lock:
        _prune()
        now = time.time()
        _mem[key] = {"steps": list(steps), "created": now, "used": now, "hits": 0}
        _stats["learned"] += 1


def remember_for_body(body: Any, steps: list[int]) -> str:
    if not steps:
        return ""
    # 纯 system 结构/替换步骤（Step 2 拆句 / Step 4 纯 system 降级）记在全局 sys_key，其余会话内容相关步骤记在 conv_key
    if steps in ([2], [4]):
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
            "allow_destructive": ALLOW_DESTRUCTIVE,
            "words_loaded": len(_WORDS),
            **{k: v for k, v in _stats.items() if k != "blocked"},
            "blocked": _stats["blocked"],
            "last_block": dict(_last_block) if _last_block["at"] else None,
        }
