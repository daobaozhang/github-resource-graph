"""按 owner/repo 手动添加入库（不依赖搜索命中）+ 立即中文概要 + 主功能归类。

用于把搜索关键词覆盖不到的知名项目（如 D4Vinci/Scrapling、sst/opencode）直接补进库。
"""
from __future__ import annotations

import os
from typing import Any, Optional

import requests

from ..storage import DB
from ..adapters.github import GitHubAdapter, _BASE_HEADERS
from . import github_classify as gc
from . import llm_client


def _headers() -> dict:
    h = dict(_BASE_HEADERS)
    tok = os.environ.get("GITHUB_TOKEN", "")
    if tok:
        h["Authorization"] = "Bearer " + tok
    return h


def add_repo(db: DB, full_name: str, config_dir) -> dict[str, Any]:
    """抓取单个 GitHub 仓库 → 入库(normalized_item) → 中文概要 → 主功能归类。"""
    full_name = (full_name or "").strip().strip("/")
    if full_name.count("/") != 1:
        return {"ok": False, "reason": "bad_path（应为 owner/repo）", "full_name": full_name}
    try:
        resp = requests.get("https://api.github.com/repos/" + full_name, headers=_headers(), timeout=20)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": "network: " + str(e)[:120], "full_name": full_name}
    if resp.status_code != 200:
        return {"ok": False, "reason": "http_%d" % resp.status_code, "full_name": full_name}
    repo = resp.json()
    item = GitHubAdapter()._repo_to_item(repo, {"route": "manual", "sort": "manual"})
    meta = item.metadata or {}
    raw_id = db.upsert_raw_item("github", item.item_key, item.raw_payload)
    nid = db.upsert_normalized_item(
        raw_item_id=raw_id, source_id="github", title=item.title, body=item.body,
        url=item.url, canonical_url=getattr(item, "canonical_url", None) or item.url,
        content_hash=getattr(item, "content_hash", "") or "",
        author=item.author, published_at=item.published_at,
        engagement=item.engagement, metadata=meta)
    row = db.conn.execute("SELECT summary FROM normalized_item WHERE id=?", (nid,)).fetchone()
    summary = (row["summary"] if row else "") or ""
    if not summary:
        summary = llm_client.summarize(config_dir, item.title or "", item.body or "") or ""
        if summary:
            db.set_item_summary(nid, summary)
    res = gc.get_or_build(db, item.title, item.title, meta.get("description") or "",
                          summary, meta.get("topics") or [], config_dir)
    return {"ok": True, "full_name": item.title, "nid": nid,
            "primary_category": (res or {}).get("primary_category") if res else None}
