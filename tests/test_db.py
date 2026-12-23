"""storage/db.py 测试：schema、source、raw/normalized item、freshness、分类/README。"""
from __future__ import annotations

from osint_platform.storage import DB, now_iso


def test_schema_init(tmp_path):
    """DB 初始化建全部表。"""
    d = DB(str(tmp_path / "t.db"))
    try:
        tables = {r["name"] for r in d.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("source", "raw_item", "normalized_item", "normalized_fts",
                  "item_snapshot", "run_log", "repo_readme", "repo_classification"):
            assert t in tables, f"缺少表 {t}"
    finally:
        d.close()


def test_source_crud(db):
    """source 增改查（upsert_source / get_source / list_sources / update_source_fields）。"""
    assert db.get_source("github") is not None
    assert db.get_source("nope") is None
    srcs = db.list_sources()
    assert [s["id"] for s in srcs] == ["github"]
    assert srcs[0]["enabled"] is True

    db.upsert_source({"id": "github", "name": "GitHub", "type": "github",
                      "enabled": True, "origin": "own"}, overwrite=False)
    # overwrite=False 不覆盖已有（以 DB 为准）
    assert db.get_source("github")["config"]["credentials"]["token_env"] == "GITHUB_TOKEN"

    ok = db.update_source_fields("github", config={"params": {"group_cursor": 2}})
    assert ok is True
    assert db.get_source("github")["config"]["params"]["group_cursor"] == 2


def test_raw_normalized_flow(db, sample_db):
    """raw_item + normalized_item 写入与查询。"""
    row = db.conn.execute(
        "SELECT COUNT(*) c FROM normalized_item WHERE source_id='github'").fetchone()
    assert row["c"] == 3
    # FTS 索引已建（trigram 搜索走 db 直查）
    cnt = db.conn.execute("SELECT COUNT(*) c FROM normalized_fts").fetchone()["c"]
    assert cnt == 3


def test_repo_classification(db, sample_db):
    """repo_classification 写入 / 查询 / 待归类列表。"""
    cls = db.get_repo_classification("netbirdio/netbird")
    assert cls is not None
    assert cls["primary_category"] == "网络安全"
    assert "VPN" in cls["sub_tags"]

    # 已有归类 → 不在待归类列表
    pending = db.items_needing_classification(limit=10)
    assert all(p["title"] != "netbirdio/netbird" for p in pending)


def test_repo_readme(db, sample_db):
    """repo_readme 写入 / 查询。"""
    assert db.get_repo_readme("netbirdio/netbird") is None
    db.set_repo_readme("netbirdio/netbird", "这是一个 README 摘要", 120)
    rm = db.get_repo_readme("netbirdio/netbird")
    assert rm is not None
    assert rm["summary"] == "这是一个 README 摘要"
    assert rm["readme_len"] == 120


def test_freshness(db, sample_db):
    """freshness 按 github 源统计。"""
    fr = db.freshness(source_ids=["github"], hours=24)
    assert fr["last_item_at"] is not None
    assert fr["today_items"] == 3
    assert len(fr["hourly"]) >= 1


def test_health_write_check(db):
    """health_write_check 返回 True（DB 可写）。"""
    assert db.health_write_check() is True


def test_run_log(db):
    """record_run_log 写入 run_log。"""
    db.record_run_log("github", "ok", 3, "测试")
    row = db.conn.execute(
        "SELECT * FROM run_log WHERE source_id='github' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    assert row["state"] == "ok"
    assert row["items_returned"] == 3
