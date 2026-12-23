"""services/github_graph.py 测试：分类 / 指标 / 图谱 / 对比 / 搜索。"""
from __future__ import annotations

from osint_platform.services import github_graph as ghg


# ---------- 纯函数 ----------
def test_classify():
    assert ghg.classify(["vpn", "networking", "security"]) == "cybersecurity"
    assert ghg.classify(["osint", "intelligence"]) == "osint"
    # 无匹配 → 默认类
    assert ghg.classify([]) == "综合/其他" or ghg.classify([]) == "other"


def test_license_class():
    assert ghg.license_class("mit") == "permissive"
    assert ghg.license_class("apache-2.0") == "permissive"
    assert ghg.license_class("gpl-3.0") == "copyleft"
    assert ghg.license_class("noassertion") == "unknown"
    assert ghg.license_class(None) == "unknown"


def test_use_case_and_keywords():
    uc = ghg.use_case("osint", ["cli", "api"], "OSINT tool")
    assert "开源情报" in uc
    kw = ghg.keywords_of({"topics": ["osint", "mcp", "cli"]}, "开源情报工具")
    assert "开源情报" in kw
    assert "命令行" in kw


# ---------- 图谱数据 ----------
def test_load_repos(sample_db):
    repos = ghg.load_repos(sample_db)
    names = {r["full_name"] for r in repos}
    assert {"netbirdio/netbird", "projectcalico/calico", "zaproxy/zaproxy"} == names
    valid_cats = {r[0] for r in ghg._CATEGORY_RULES} | {ghg._DEFAULT_CATEGORY,
                                                        "网络安全", "安全测试"}
    for r in repos:
        assert r["category"] in valid_cats, f"非法类别 {r['category']}"
        assert "stars" in r["metrics"]
        assert r["metrics"]["stars"] in (5000, 8000, 10000)


def test_counts(sample_db):
    counts = ghg.primary_counts(sample_db)
    # conftest 里 primary 用中文，故按中文统计
    assert counts.get("网络安全") == 2
    assert counts.get("安全测试") == 1
    kw = ghg.keyword_counts(sample_db)
    assert len(kw) >= 1


def test_search_repos(sample_db):
    res = ghg.search_repos(sample_db, "netbird", limit=5)
    assert any(r["full_name"] == "netbirdio/netbird" for r in res)
    res2 = ghg.search_repos(sample_db, "scanner", limit=5)
    assert any(r["full_name"] == "zaproxy/zaproxy" for r in res2)


def test_repos_by_primary_and_tag(sample_db):
    net = ghg.repos_by_primary(sample_db, "网络安全")
    assert len(net) == 2
    vpn = ghg.repos_by_tag(sample_db, "VPN", limit=10)
    assert any(r["full_name"] == "netbirdio/netbird" for r in vpn)


def test_similar_repos(sample_db):
    # netbird 与 calico 共享 topics(networking/vpn) → 相似
    sim = ghg.similar_repos(sample_db, "netbirdio/netbird", topk=3)
    assert len(sim) >= 1
    assert any(r["full_name"] == "projectcalico/calico" for r in sim)


def test_repo_graph(sample_db):
    g = ghg.repo_graph(sample_db, "netbirdio/netbird")
    assert "nodes" in g and "edges" in g
    assert len(g["nodes"]) >= 1


def test_repo_compare(sample_db):
    c = ghg.repo_compare(sample_db, "netbirdio/netbird", limit=5)
    assert not c.get("error")
    assert c["selected"]["full_name"] == "netbirdio/netbird"
    assert len(c.get("peers") or []) >= 1


def test_load_repos_cached(sample_db):
    """缓存命中：两次调用返回同一对象（ttl 内）。"""
    a = ghg.load_repos_cached(sample_db)
    b = ghg.load_repos_cached(sample_db)
    assert a is b
