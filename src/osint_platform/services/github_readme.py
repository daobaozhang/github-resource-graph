"""GitHub README 按需抓取 + LLM 摘要（带缓存）。

- 抓取：GitHub Contents API /repos/{owner}/{repo}/readme（返回 base64），可选 GITHUB_TOKEN 提额；
- 摘要：站内 LLM（llm_client 的 endpoint/model）提炼「核心功能/技术栈/使用方式/亮点」；
- 缓存：repo_readme 表（full_name 主键），命中直接返回，避免重复抓取/调用；
- 失败：抓取/摘要失败返回 ok=False，不缓存错误结果（下次可重试）。
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any, Optional

import requests

from ..storage import DB
from . import llm_client

_README_URL = "https://api.github.com/repos/{full_name}/readme"
_HEADERS = {"User-Agent": "osint-platform-p1", "Accept": "application/vnd.github+json"}
_MAX_CHARS = 6000  # 送模型前截断


def _token() -> str:
    return os.environ.get("GITHUB_TOKEN", "") or ""


def fetch_readme(full_name: str, timeout: float = 12.0) -> Optional[str]:
    """抓取仓库 README 文本（Contents API，base64 解码）；失败返回 None。"""
    headers = dict(_HEADERS)
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(_README_URL.format(full_name=full_name), headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        content = data.get("content") or ""
        encoding = data.get("encoding") or "base64"
        if encoding == "base64" and content:
            raw = base64.b64decode(content).decode("utf-8", "replace")
        else:
            raw = content
        return raw.strip() or None
    except Exception:  # noqa: BLE001 — 抓取失败返回 None，不抛出
        return None


def summarize_readme(text: str, config_dir: Path) -> Optional[str]:
    """用站内 LLM 提炼 README 重点；失败返回 None。"""
    if not text:
        return None
    cfg = llm_client._llm_cfg(config_dir)
    endpoint = cfg.get("endpoint")
    if not endpoint:
        return None
    api_key = cfg.get("api_key") or os.environ.get("OSINT_LLM_KEY", "")
    model = cfg.get("model", "gpt-4o-mini")
    timeout = float(cfg.get("timeout", 25))
    prompt = ("你是技术情报分析助手。阅读下面的 GitHub 项目 README，用中文提炼该项目的重点，"
              "分「核心功能」「技术栈」「使用方式」「亮点」四部分，每部分 1-3 条短句，"
              "总字数不超过 250 字。只输出要点，不要客套和前缀。\n\nREADME:\n"
              + (text or "")[:_MAX_CHARS])
    try:
        resp = requests.post(
            endpoint.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.2},
            timeout=timeout)
        resp.raise_for_status()
        txt = (resp.json()["choices"][0]["message"]["content"] or "").strip()
        return txt[:1200] or None
    except Exception:  # noqa: BLE001 — 摘要失败返回 None，前端降级
        return None


def get_or_build(db: DB, full_name: str, config_dir: str | Path) -> dict[str, Any]:
    """缓存优先；未命中则抓 README + 摘要并写缓存。返回 {summary, cached, ok}。"""
    hit = db.get_repo_readme(full_name)
    if hit and hit.get("summary"):
        return {"summary": hit["summary"], "cached": True, "ok": True}
    text = fetch_readme(full_name)
    if not text:
        return {"summary": None, "cached": False, "ok": False, "reason": "readme_unavailable"}
    summary = summarize_readme(text, Path(config_dir))
    if not summary:
        return {"summary": None, "cached": False, "ok": False, "reason": "llm_unavailable"}
    try:
        db.set_repo_readme(full_name, summary, len(text))
    except Exception:  # noqa: BLE001 — 缓存失败不影响返回
        pass
    return {"summary": summary, "cached": False, "ok": True}
