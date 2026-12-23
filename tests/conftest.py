"""pytest 共享 fixtures：临时 SQLite 数据库 + 构造 GitHub 仓库数据。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# 让 src 可导入（pytest 运行于项目根）
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("OSINT_DB_BACKEND", "sqlite")

from osint_platform.storage import DB, now_iso  # noqa: E402


def _seed_source(db: DB) -> None:
    db.upsert_source({
        "id": "github", "name": "GitHub", "type": "github",
        "enabled": True, "origin": "own",
        "credentials": {"token_env": "GITHUB_TOKEN"},
    }, overwrite=True)


def add_repo(db: DB, full_name: str, stars: int, topics: list, desc: str,
             lang: str, primary: str, subtags: list) -> int:
    """插入一条 github 仓库（normalized_item + repo_classification），返回 normalized_item id。"""
    rid = db.upsert_raw_item("github", full_name, {"k": 1})
    meta = {
        "description": desc,
        "topics": topics,
        "language": lang,
        "stars": stars,          # 与 github.py 入库一致（repo.get('stargazers_count')）
        "forks": 500,
        "open_issues": 10,
        "pushed_at": now_iso(),
        "license": "mit",
    }
    nid = db.upsert_normalized_item(
        raw_item_id=rid, source_id="github", title=full_name, body="",
        url=f"https://github.com/{full_name}",
        canonical_url=None, content_hash=full_name, author=full_name.split("/")[0],
        published_at=now_iso(), engagement=None, metadata=meta)
    db.set_repo_classification(full_name, primary, subtags,
                               "测试项目 " + full_name, "v1")
    return nid


@pytest.fixture
def db(tmp_path):
    """临时 SQLite 数据库，预置 github 源。"""
    d = DB(str(tmp_path / "test.db"))
    _seed_source(d)
    yield d
    try:
        d.close()
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture
def sample_db(db):
    """预置 3 条 github 仓库数据。"""
    add_repo(db, "netbirdio/netbird", 10000,
             ["vpn", "networking", "security"], "Network security client",
             "Go", "网络安全", ["VPN", "内网穿透"])
    add_repo(db, "projectcalico/calico", 8000,
             ["networking", "kubernetes", "vpn"], "Container networking",
             "Go", "网络安全", ["容器网络", "Kubernetes"])
    add_repo(db, "zaproxy/zaproxy", 5000,
             ["security", "scanner", "penetration-testing"], "Web app scanner",
             "Java", "安全测试", ["漏洞扫描", "Web安全"])
    return db
