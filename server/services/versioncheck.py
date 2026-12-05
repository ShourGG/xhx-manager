"""GitHub 版本与主分支提交同步检测（带内存 TTL 缓存与防刷节流）。

同时覆盖两类上游更新：
  1. 新语义化版本标签（如 ``v1.2.1`` > ``1.2.0``）；
  2. ``main`` 分支合并了新 PR 提交（``remote_sha`` 领先当前部署 ``local_sha`` 或当前版本标签对应的 commit）。

所有出站请求走 ``config.http_client``，自动复用面板配置的全局出口代理。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any

from .. import config
from .errtext import err_text

logger = logging.getLogger(__name__)

CACHE_TTL = 15 * 60
ERROR_TTL = 2 * 60
FORCE_COOLDOWN = 10.0

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")

_cache: dict[str, Any] | None = None
_cache_at: float = 0.0
_last_fetch_at: float = 0.0
_locks: dict[int, asyncio.Lock] = {}


def _loop_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    lk = _locks.get(lid)
    if lk is None:
        if len(_locks) > 16:
            _locks.clear()
        lk = asyncio.Lock()
        _locks[lid] = lk
    return lk


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = _SEMVER_RE.match(str(raw).strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def local_commit() -> str:
    """读取当前部署对应的 Git commit SHA（环境变量 -> .git_sha -> .git 目录）。"""
    env_sha = getattr(config, "GIT_SHA", "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", env_sha):
        return env_sha.lower()
    sha_file = config.ROOT / ".git_sha"
    try:
        if sha_file.is_file():
            val = sha_file.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", val):
                return val.lower()
    except OSError:
        pass
    git_dir = config.ROOT / ".git"
    try:
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head = head_file.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", head):
            return head.lower()
        if head.startswith("ref:"):
            ref = head.split(":", 1)[1].strip()
            ref_path = git_dir / ref
            if ref_path.is_file():
                val = ref_path.read_text(encoding="utf-8").strip()
                if re.fullmatch(r"[0-9a-fA-F]{40}", val):
                    return val.lower()
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.startswith("#") or " " not in line:
                        continue
                    sha, rname = line.split(" ", 1)
                    if rname.strip() == ref and re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                        return sha.lower()
    except OSError:
        pass
    return ""


def reset_cache() -> None:
    global _cache, _cache_at, _last_fetch_at
    _cache = None
    _cache_at = 0.0
    _last_fetch_at = 0.0


def _base_payload() -> dict[str, Any]:
    repo = getattr(config, "GITHUB_REPO", "ShourGG/xhx-manager").strip("/")
    repo_url = f"https://github.com/{repo}"
    cur_ver = str(config.APP_VERSION)
    cur_sha = local_commit()
    return {
        "current_version": cur_ver,
        "current_commit": cur_sha[:7] if cur_sha else "",
        "latest_version": cur_ver,
        "latest_tag": f"v{cur_ver}",
        "latest_commit": "",
        "commit_message": "",
        "commit_at": "",
        "has_update": False,
        "update_kind": None,
        "repo": repo,
        "repo_url": repo_url,
        "release_url": f"{repo_url}/commits/main",
        "checked": False,
        "checked_at": 0,
        "error": "",
    }


async def _fetch_github(repo: str) -> tuple[list[dict], dict]:
    api_base = getattr(config, "GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    hdrs = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"xhx-manager/{config.APP_VERSION}",
    }
    async with config.http_client(10, connect=5, lane="version-check") as client:
        tags_resp, main_resp = await asyncio.gather(
            client.get(f"{api_base}/repos/{repo}/tags?per_page=20", headers=hdrs),
            client.get(f"{api_base}/repos/{repo}/commits/main", headers=hdrs),
        )
    if tags_resp.status_code >= 400:
        raise RuntimeError(f"GitHub tags HTTP {tags_resp.status_code}")
    if main_resp.status_code >= 400:
        raise RuntimeError(f"GitHub commits HTTP {main_resp.status_code}")
    tags = tags_resp.json()
    main_commit = main_resp.json()
    return (tags if isinstance(tags, list) else []), (main_commit if isinstance(main_commit, dict) else {})


def evaluate_update(
    current_version: str,
    local_sha: str,
    tags: list[dict],
    main_commit: dict,
    repo: str,
) -> dict[str, Any]:
    res = _base_payload()
    res["repo"] = repo
    res["repo_url"] = f"https://github.com/{repo}"
    res["current_version"] = current_version
    res["current_commit"] = local_sha[:7] if local_sha else ""

    cur_sem = parse_semver(current_version)
    best_sem: tuple[int, int, int] | None = cur_sem
    best_tag = f"v{current_version}"
    cur_tag_sha = ""

    for item in tags:
        if not isinstance(item, dict):
            continue
        tname = str(item.get("name") or "").strip()
        tsha = str((item.get("commit") or {}).get("sha") or "").strip().lower()
        sem = parse_semver(tname)
        if sem is None:
            continue
        if cur_sem is not None and sem == cur_sem and not cur_tag_sha:
            cur_tag_sha = tsha
        if best_sem is None or sem > best_sem:
            best_sem = sem
            best_tag = tname

    remote_sha = str(main_commit.get("sha") or "").strip().lower()
    commit_info = main_commit.get("commit") if isinstance(main_commit.get("commit"), dict) else {}
    raw_msg = str(commit_info.get("message") or "").strip()
    first_line = raw_msg.splitlines()[0].strip()[:140] if raw_msg else ""
    committer = commit_info.get("committer") if isinstance(commit_info.get("committer"), dict) else {}
    commit_at = str(committer.get("date") or "").strip()
    html_url = str(main_commit.get("html_url") or f"https://github.com/{repo}/commits/main")

    res["latest_tag"] = best_tag
    res["latest_version"] = best_tag.lstrip("vV")
    res["latest_commit"] = remote_sha[:7] if remote_sha else ""
    res["commit_message"] = first_line
    res["commit_at"] = commit_at
    res["checked"] = True
    res["checked_at"] = int(time.time())

    if cur_sem is not None and best_sem is not None and best_sem > cur_sem:
        res["has_update"] = True
        res["update_kind"] = "version"
        res["release_url"] = f"https://github.com/{repo}/releases/tag/{best_tag}"
        return res

    baseline_sha = local_sha or cur_tag_sha
    if remote_sha and baseline_sha and not remote_sha.startswith(baseline_sha) and not baseline_sha.startswith(remote_sha):
        res["has_update"] = True
        res["update_kind"] = "commit"
        res["release_url"] = html_url
        return res

    res["release_url"] = f"https://github.com/{repo}"
    return res


async def check(*, force: bool = False) -> dict[str, Any]:
    global _cache, _cache_at, _last_fetch_at
    now = time.monotonic()
    if _cache is not None:
        ttl = CACHE_TTL if _cache.get("checked") else ERROR_TTL
        if not force and (now - _cache_at) < ttl:
            return dict(_cache)
        if force and (now - _last_fetch_at) < FORCE_COOLDOWN:
            return dict(_cache)

    async with _loop_lock():
        now = time.monotonic()
        if _cache is not None:
            ttl = CACHE_TTL if _cache.get("checked") else ERROR_TTL
            if not force and (now - _cache_at) < ttl:
                return dict(_cache)
            if force and (now - _last_fetch_at) < FORCE_COOLDOWN:
                return dict(_cache)

        repo = getattr(config, "GITHUB_REPO", "ShourGG/xhx-manager").strip("/")
        _last_fetch_at = now
        try:
            tags, main_commit = await _fetch_github(repo)
            result = evaluate_update(
                str(config.APP_VERSION),
                local_commit(),
                tags,
                main_commit,
                repo,
            )
        except Exception as exc:  # noqa: BLE001
            msg = err_text(exc)
            logger.debug("GitHub 版本检查失败: %s", msg)
            result = _base_payload()
            result["checked"] = False
            result["checked_at"] = int(time.time())
            result["error"] = msg[:160]

        _cache = result
        _cache_at = time.monotonic()
        return dict(result)
