"""GitHub 专用图谱：确定性 topic→类别分类 + 同类关联边 + 客观指标对比。

设计取舍（取长补短，按推荐方案）：
- 同类连边用确定性 topic 关键词映射（可解释、零基建、无噪声），不用向量/文本相似度。
- 优劣势对比只用结构化指标（stars/forks/open_issues/license/pushed 活跃度/archived/language），
  不依赖 README 文本提炼；README 仅按需懒加载，不作评分依据。
- 数据源：normalized_item(source_id='github') 的 metadata（由适配器采集入库）。
"""
from __future__ import annotations

import datetime
import json
import re
from typing import Any, Optional

from ..storage import DB

# 有序类别规则：先匹配先得。topic / title / description 统一小写后做子串/词匹配。
_CATEGORY_RULES: list[tuple[str, list[str]]] = [
    ("osint", ["osint", "open-source-intelligence", "intelligence", "recon", "reconnaissance",
               "threat-intel", "footprinting", "information-gathering", "infogathering",
               "dork", "google-dorks"]),
    ("cybersecurity", ["cyber", "security", "threat", "malware", "cve", "vuln", "vulnerab",
                       "pentest", "penetration", "redteam", "blue-team", "blueteam", "cti",
                       "exploit", "hack", "bug-bounty", "bugbounty", "attack-surface",
                       "honeypot", "defense", "detection", "forensic", "siem", "soc",
                       "ioc", "blocklist", "yara", "hunting"]),
    ("llm", ["llm", "gpt", "langchain", "transform", "generative", "rag", "foundation-model",
             "prompt", "fine-tune", "fine-tuning", "inference", "model-serving", "vllm",
             "openai", "anthropic", "llama", "mistral", "embedding"]),
    ("agent", ["agent", "autonomous", "autogen", "crewai", "multi-agent", "agentic", "mcp",
               "function-calling", "tool-use", "tool-calling", "orchestrator", "workflow"]),
    ("web-scraping", ["scrap", "crawler", "crawl", "spider", "parser", "extractor", "harvest",
                      "fetcher", "anti-bot", "proxy"]),
    ("data", ["data", "dataset", "pipeline", "etl", "analytics", "analysis", "pandas",
              "duckdb", "warehouse", "spark", "streaming"]),
    ("search", ["search", "index", "engine", "retrieval", "elasticsearch", "vector-db",
                "vector-search", "full-text", "semantic-search", "solr", "meilisearch"]),
    ("frontend", ["frontend", "react", "vue", "nextjs", "nuxt", "ui", "webapp", "tailwind",
                  "dashboard", "component", "design-system", "landing"]),
    ("devops", ["devops", "docker", "kubernetes", "k8s", "terraform", "ci", "cd", "deploy",
                "infra", "observability", "monitoring", "grafana", "prometheus", "helm",
                "ansible", "cloud"]),
]
_DEFAULT_CATEGORY = "other"

# 许可分类（供"商用集成"优劣势判断）。
_PERMISSIVE = {"mit", "apache-2.0", "apache", "bsd-2-clause", "bsd-3-clause", "bsd",
               "isc", "unlicense", "cc0-1.0", "zlib", "0bsd"}
_COPYLEFT = {"gpl-3.0", "gpl-2.0", "agpl-3.0", "agpl-1.0", "lgpl-3.0", "lgpl-2.1",
             "mpl-2.0", "epl-2.0", "epl-1.0"}


def _norm(text: Any) -> str:
    return str(text or "").lower()


def _match_counts(hay: str) -> dict[str, int]:
    """统计每个类别命中的关键词次数（用于多数票）。"""
    counts: dict[str, int] = {}
    for category, keys in _CATEGORY_RULES:
        c = sum(1 for k in keys if k in hay)
        if c:
            counts[category] = c
    return counts


def classify(topics: Any, language: Any = None, title: Any = None,
             description: Any = None) -> str:
    """返回仓库类别。

    只信任 topics（仓库维护者打标，比描述可靠）；多主题取「命中类别数最多」者，
    避免把同时带 cybersecurity 的仓库误归入 osint。无匹配 topics 时退回标题/描述弱匹配。
    """
    topic_hay = " ".join(_norm(t) for t in (topics or []))
    counts = _match_counts(topic_hay)
    if counts:
        # 命中数相同按规则顺序优先
        best = max(counts, key=lambda c: (counts[c], -_CATEGORY_RULES.index(
            next(r for r in _CATEGORY_RULES if r[0] == c))))
        return best
    # 无 topic 匹配：弱回退到 标题+描述（仅当某类别命中且该类别不是 other 兜底）
    fallback = " ".join([_norm(title), _norm(description)])
    fb = _match_counts(fallback)
    if fb:
        best = max(fb, key=lambda c: (fb[c], -_CATEGORY_RULES.index(
            next(r for r in _CATEGORY_RULES if r[0] == c))))
        return best
    return _DEFAULT_CATEGORY


def license_class(license_name: Any) -> str:
    """permissive | copyleft | unknown | none"""
    lic = _norm(license_name)
    if not lic or lic == "noassertion":
        return "unknown"
    if lic in _PERMISSIVE:
        return "permissive"
    if lic in _COPYLEFT:
        return "copyleft"
    return "unknown"


def _pushed_age_days(pushed_at: Any, now: datetime.datetime) -> int | None:
    if not pushed_at:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(pushed_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return max(0, (now - dt).days)
    except (ValueError, TypeError):
        return None


def _repo_metrics(m: dict[str, Any], now: datetime.datetime) -> dict[str, Any]:
    lic = license_class(m.get("license"))
    age = _pushed_age_days(m.get("pushed_at"), now)
    pros: list[str] = []
    cons: list[str] = []
    if lic == "permissive":
        pros.append("许可宽松，易于商用集成")
    elif lic == "copyleft":
        cons.append("copyleft 许可，商用需留意传染性")
    elif lic == "unknown":
        cons.append("许可未声明/不明确")
    if m.get("archived"):
        cons.append("已归档，停止维护")
    if m.get("fork"):
        cons.append("Fork 项目，非原创主线")
    if age is not None:
        if age <= 90:
            pros.append("近 3 月活跃维护")
        elif age <= 365:
            pros.append("近一年仍有维护")
        else:
            cons.append(f"维护停滞（最近 push {age} 天前）")
    stars = m.get("stars") or 0
    issues = m.get("open_issues") or 0
    if stars >= 5000:
        pros.append("社区认可度高（star 5k+）")
    elif stars and stars < 50:
        cons.append("社区规模较小")
    if issues and stars:
        ratio = issues / max(1, stars)
        if ratio > 0.5:
            cons.append("issue 相对积压（open issue/star 偏高）")
        elif ratio < 0.05:
            pros.append("issue 负担轻")
    return {"stars": m.get("stars"), "forks": m.get("forks"),
            "open_issues": m.get("open_issues"), "license": m.get("license"),
            "license_class": lic, "language": m.get("language"),
            "archived": bool(m.get("archived")), "fork": bool(m.get("fork")),
            "pushed_at": m.get("pushed_at"), "pushed_age_days": age,
            "topics": (m.get("topics") or [])[:12],
            "pros": pros, "cons": cons, "category": None}


# 类别基准「适用场景」（纯定性，零抓取）。
_CAT_USE_CASE: dict[str, str] = {
    "osint": "开源情报收集：目标信息挖掘、关联分析与侦察线索",
    "cybersecurity": "安全研究：渗透测试、漏洞威胁分析、检测与防御",
    "llm": "大模型应用：模型服务、RAG、提示工程与开发框架",
    "agent": "AI 智能体：自主任务、多智能体协作与工具编排",
    "web-scraping": "数据采集：网页抓取、解析与反爬处理",
    "data": "数据分析：处理管道、ETL 与可视化",
    "search": "信息检索：搜索引擎、索引与语义/向量检索",
    "frontend": "前端开发：界面、交互可视化与工程化工具",
    "devops": "运维部署：容器化、CI/CD、监控与自动化",
    "other": "通用开源工具",
}


def use_case(category: str, topics: Any = None, description: Any = None) -> str:
    """「适用场景」= 类别基准 + 按 topics/description 关键词细化。"""
    base = _CAT_USE_CASE.get(category, _CAT_USE_CASE["other"])
    hay = " ".join(_norm(t) for t in (topics or [])) + " " + _norm(description)
    extra: list[str] = []
    if any(k in hay for k in ("cli", "command-line", "terminal", "shell")):
        extra.append("CLI/终端")
    if any(k in hay for k in ("api", "rest", "graphql", "sdk", "library")):
        extra.append("API/SDK 集成")
    if any(k in hay for k in ("web", "ui", "dashboard", "frontend")):
        extra.append("Web/界面")
    if any(k in hay for k in ("docker", "container", "kubernetes", "k8s", "deploy")):
        extra.append("容器/部署")
    if any(k in hay for k in ("data", "pipeline", "etl", "analytics", "dataset")):
        extra.append("数据处理")
    if extra:
        return base + "；侧重 " + "、".join(extra)
    return base


# 功能关键词规则：中文标准词 + 中英别名（匹配 topics/简介/摘要，子串命中即打标）。
# 顺序即展示优先级。
_KEYWORD_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("开源情报", ("osint", "open-source-intelligence", "开源情报")),
    ("新闻聚合", ("news", "rss", "feed", "aggregator", "新闻", "资讯", "聚合",
                  "social search", "social-search", "content aggregat", "multi-source", "多源")),
    ("爬虫采集", ("crawler", "spider", "scraping", "scraper", "crawl", "craw", "爬虫", "采集", "抓取")),
    ("社媒监控", ("social-media", "social", "twitter", "reddit", "instagram", "tiktok", "telegram",
                  "weibo", "社交媒体", "社媒", "推特", "微博", "知乎", "抖音")),
    ("子域名资产", ("subdomain", "subfinder", "attack-surface", "asset", "子域名", "资产")),
    ("DNS域名", ("dns", "domain", "whois", "域名")),
    ("漏洞扫描", ("vulnerability", "vuln", "cve", "exploit", "pentest", "漏洞", "扫描", "渗透")),
    ("恶意软件", ("malware", "ransomware", "trojan", "virus", "恶意软件", "木马", "病毒")),
    ("威胁情报", ("threat-intelligence", "threat", "ioc", "cti", "威胁情报")),
    ("大模型", ("llm", "gpt", "language-model", "大模型", "大语言")),
    ("智能体", ("agent", "autonomous", "agentic", "智能体", "代理")),
    ("检索增强", ("rag", "retrieval", "embedding", "vector", "检索增强", "向量")),
    ("知识库", ("knowledge-base", "knowledge", "docs", "documentation", "知识库", "文档")),
    ("数据分析", ("data-analysis", "analytics", "analysis", "pipeline", "etl", "数据分析", "分析")),
    ("可视化", ("visualization", "visualisation", "dashboard", "可视化", "仪表盘", "看板")),
    ("命令行", ("cli", "command-line", "terminal", "shell", "命令行", "终端")),
    ("API接口", ("api", "sdk", "rest", "graphql", "接口")),
    ("Web界面", ("web", "frontend", "ui", "react", "vue", "前端", "界面")),
    ("容器部署", ("docker", "container", "kubernetes", "k8s", "deploy", "容器", "部署")),
    ("监控告警", ("monitoring", "monitor", "alert", "watch", "监控", "告警")),
    ("邮箱账号", ("email", "mail", "account", "邮箱", "账号")),
    ("地理地图", ("geo", "map", "geolocation", "地图", "地理", "定位")),
    ("区块链加密", ("blockchain", "crypto", "cryptocurrency", "web3", "区块链", "加密", "币")),
    ("逆向分析", ("reverse", "reversing", "binary", "disassembly", "逆向", "二进制")),
    ("密码凭据", ("password", "credential", "hash", "密码", "凭据", "哈希")),
    ("搜索引擎", ("search-engine", "search", "搜索")),
    ("数据集", ("dataset", "corpus", "数据集", "语料")),
    ("自动化", ("automation", "automate", "workflow", "自动化", "工作流")),
]


def keywords_of(metadata: dict, summary: str = "") -> list[str]:
    """按功能关键词规则，给仓库打标（中文标准词，按命中顺序返回，可多个）。

    英文别名按“词元精确匹配”（避免 ui 命中 build、api 命中 rapid 之类误判）；
    中文别名按子串匹配（中文无空格）。≥4 字符的英文别名也允许子串匹配（兼容 social-media）。
    """
    hay = (summary or "") + " " + " ".join(str(t) for t in (metadata.get("topics") or [])) \
        + " " + (metadata.get("description") or "")
    hay = hay.lower()
    tokens = set(re.split(r"[^a-z0-9\u4e00-\u9fff]+", hay))
    out: list[str] = []
    for kw, aliases in _KEYWORD_RULES:
        hit = False
        for a in aliases:
            if not a:
                continue
            if any("\u4e00" <= ch <= "\u9fff" for ch in a):
                if a in hay:
                    hit = True
                    break
            else:
                if a in tokens or (len(a) >= 4 and a in hay):
                    hit = True
                    break
        if hit:
            out.append(kw)
    return out


def load_repos(db: DB, limit: int = 8000) -> list[dict[str, Any]]:
    """加载 GitHub 仓库（normalized_item + metadata + 主功能归类），附加 category。"""
    rows = db.conn.execute(
        "SELECT n.id, n.title, n.url, n.author, n.published_at, n.summary, n.metadata,"
        " c.primary_category, c.sub_tags, c.one_line_summary"
        " FROM normalized_item n LEFT JOIN repo_classification c ON c.full_name=n.title"
        " WHERE n.source_id='github' AND c.primary_category IS NOT NULL"
        " ORDER BY n.id DESC LIMIT ?", (max(1, min(int(limit), 20000)),)
    ).fetchall()
    now = datetime.datetime.now(datetime.timezone.utc)
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            m = json.loads(r["metadata"])
        except (TypeError, ValueError):
            m = {}
        cat = classify(m.get("topics"), m.get("language"), r["title"], m.get("description"))
        metrics = _repo_metrics(m, now)
        metrics["category"] = cat
        try:
            sub_tags = json.loads(r["sub_tags"]) if r["sub_tags"] else []
        except (TypeError, ValueError):
            sub_tags = []
        out.append({
            "id": r["id"], "full_name": r["title"], "url": r["url"], "author": r["author"],
            "published_at": r["published_at"], "summary": r["summary"], "metadata": m,
            "category": cat, "metrics": metrics,
            "keywords": keywords_of(m, r["summary"] or ""),
            "primary_category": r["primary_category"] or "综合/其他",
            "sub_tags": sub_tags,
            "one_line_summary": r["one_line_summary"] or "",
        })
    return out


def keyword_counts(db: DB) -> dict[str, int]:
    """按功能关键词统计项目数（用于图谱功能大类）。"""
    counts: dict[str, int] = {}
    for r in load_repos_cached(db):
        for k in r["keywords"]:
            counts[k] = counts.get(k, 0) + 1
    return counts


def repos_by_keyword(db: DB, kw: str, limit: int = 200) -> list[dict[str, Any]]:
    """取具备某功能关键词的项目，按 star 降序。"""
    repos = [r for r in load_repos_cached(db) if kw in r["keywords"]]
    repos.sort(key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    return repos[: max(1, min(int(limit), 500))]


def repos_by_tag(db: DB, tag: str, limit: int = 100) -> list[dict[str, Any]]:
    """取所有含某细标签的项目（不限主类，跨大类），按 star 降序。"""
    tag = (tag or "").strip()
    if not tag:
        return []
    out = [r for r in load_repos_cached(db) if tag in (r.get("sub_tags") or [])]
    out.sort(key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    return [_info(r, with_use_case=True) for r in out[: max(1, min(int(limit), 300))]]


def primary_counts(db: DB) -> dict[str, int]:
    """按 13 主功能类统计项目数（图谱主大类）。"""
    counts: dict[str, int] = {}
    for r in load_repos_cached(db):
        c = r["primary_category"]
        counts[c] = counts.get(c, 0) + 1
    return counts


def repos_by_primary(db: DB, cat: str, limit: int = 200) -> list[dict[str, Any]]:
    """取某主功能类下的项目，按 star 降序。"""
    repos = [r for r in load_repos_cached(db) if r["primary_category"] == cat]
    repos.sort(key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    return repos[: max(1, min(int(limit), 500))]


def repos_by_tag(db: DB, tag: str, limit: int = 100) -> list[dict[str, Any]]:
    """取所有含某细标签的项目（不限主类，跨大类），按 star 降序。"""
    tag = (tag or "").strip()
    if not tag:
        return []
    out = [r for r in load_repos_cached(db) if tag in (r.get("sub_tags") or [])]
    out.sort(key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    return [_info(r, with_use_case=True) for r in out[: max(1, min(int(limit), 300))]]


# 项目列表进程内缓存（搜索/统计复用，避免每次解析 5000+ 条元数据）
_REPOS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}


def load_repos_cached(db: DB, ttl: float = 300.0) -> list[dict[str, Any]]:
    now = datetime.datetime.now().timestamp()
    if _REPOS_CACHE["data"] is not None and now - float(_REPOS_CACHE["at"]) < ttl:
        return _REPOS_CACHE["data"]  # type: ignore[return-value]
    data = load_repos(db)
    _REPOS_CACHE["at"] = now
    _REPOS_CACHE["data"] = data
    return data


def search_repos(db: DB, q: str, limit: int = 20) -> list[dict[str, Any]]:
    """按项目名/仓库名/功能关键词模糊搜索。

    权重：仓库名 > 一句话摘要 > 细标签 > 描述 > topics；同分按 star 降序。
    """
    q = (q or "").strip().lower()
    if not q:
        return []
    hits: list[tuple[float, int, dict[str, Any]]] = []
    for r in load_repos_cached(db):
        name = (r["full_name"] or "").lower()
        summary = (r.get("one_line_summary") or "").lower()
        desc = (r["metadata"].get("description") or "").lower()
        tags = " ".join(str(t) for t in (r.get("sub_tags") or [])).lower()
        topics = " ".join(str(t) for t in (r["metadata"].get("topics") or [])).lower()
        kw = " ".join(str(t) for t in (r.get("keywords") or [])).lower()
        score = 0.0
        if q in name:
            score += 100
            if name == q or name.endswith("/" + q):
                score += 60
        if q in summary:
            score += 40
        if q in tags or q in kw:
            score += 25
        if q in desc:
            score += 12
        if q in topics:
            score += 6
        if score:
            hits.append((score, r["metrics"].get("stars") or 0, r))
    hits.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [_info(r) for _s, _st, r in hits[: max(1, min(int(limit), 50))]]


def _tok(text: str) -> set:
    try:
        from .p3b import tokenize
        return set(tokenize((text or "").lower(), "zh"))
    except Exception:  # noqa: BLE001 — 分词失败退化为字符集合
        return set((text or "").lower())


def similar_repos(db: DB, full_name: str, topk: int = 5,
                  repo_list: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """同一主功能类内，按 sub_tags 重合 + 一句话文本相似度取 Top-K 同类。"""
    repos = repo_list if repo_list is not None else load_repos_cached(db)
    sel = next((r for r in repos if (r["full_name"] or "").lower() == full_name.lower()), None)
    if sel is None:
        return []
    pc = sel["primary_category"]
    sel_tags = set(sel["sub_tags"])
    sel_tok = _tok(sel["one_line_summary"] + " " + " ".join(sel["sub_tags"]))
    scored = []
    for r in repos:
        if r["full_name"] == sel["full_name"] or r["primary_category"] != pc:
            continue
        tags = set(r["sub_tags"])
        over = len(sel_tags & tags)
        tok = _tok(r["one_line_summary"] + " " + " ".join(r["sub_tags"]))
        jac = len(sel_tok & tok) / max(1, len(sel_tok | tok))
        scored.append((over * 2 + jac, over, round(jac, 3), r))
    scored = [s for s in scored if s[1] >= 1 or s[2] >= 0.12]   # 共享≥1个细标签或文本相似≥0.12即入选（宁多勿漏，供对比）
    scored.sort(key=lambda x: x[0], reverse=True)
    res = []
    for score, over, jac, r in scored[: max(1, min(int(topk), 20))]:
        d = _info(r)
        d["sim"] = round(score, 3)
        d["shared_tags"] = over
        res.append(d)
    return res


def _shared_topics(a: dict, b: dict) -> int:
    sa = set(a["metadata"].get("topics") or [])
    sb = set(b["metadata"].get("topics") or [])
    return len(sa & sb)


def _info(r: dict[str, Any], with_use_case: bool = True) -> dict[str, Any]:
    """节点/对比条目：附简介与（按需）适用场景。"""
    desc = (r.get("summary") or r["metadata"].get("description") or "")[:400]
    d = {"full_name": r["full_name"], "url": r["url"], "author": r["author"],
         "category": r["category"], "metrics": r["metrics"], "description": desc,
         "topics": (r["metadata"].get("topics") or []),
         "keywords": keywords_of(r["metadata"], r.get("summary") or ""),
         "primary_category": r.get("primary_category") or "综合/其他",
         "sub_tags": r.get("sub_tags") or [],
         "one_line_summary": r.get("one_line_summary") or ""}
    if with_use_case:
        d["use_case"] = use_case(r["category"], r["metadata"].get("topics"),
                                 r["metadata"].get("description"))
    return d


def repo_graph(db: DB, full_name: str, max_nodes: int = 30) -> dict[str, Any]:
    """选中仓库 → 同类别仓库集合；中心连同类（star），同类间共享≥2 topic 连边（子簇）。"""
    repos = load_repos_cached(db)
    sel = next((r for r in repos if (r["full_name"] or "").lower() == full_name.lower()), None)
    if sel is None:
        return {"error": "not_found", "full_name": full_name}
    cat = sel["category"]
    peers = [r for r in repos if r["category"] == cat and r["full_name"] != sel["full_name"]]
    peers = sorted(peers, key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    if len(peers) > max_nodes - 1:
        peers = peers[: max_nodes - 1]
    nodes = [sel] + peers
    edges: list[dict[str, Any]] = []
    # 中心 → 同类（星形）
    for p in peers:
        edges.append({"source": sel["full_name"], "target": p["full_name"],
                      "kind": "same-category", "weight": 1})
    # 同类间共享 topic 连边（子簇，展示内部关联）
    for i in range(len(peers)):
        for j in range(i + 1, len(peers)):
            share = _shared_topics(peers[i], peers[j])
            if share >= 4:
                edges.append({"source": peers[i]["full_name"], "target": peers[j]["full_name"],
                              "kind": "shared-topic", "weight": share})
    return {"selected": _info(sel),
            "category": cat, "nodes": [_info(n, with_use_case=False) for n in nodes],
            "edges": edges, "peer_count": len(peers)}


def repo_compare(db: DB, full_name: str, limit: int = 60) -> dict[str, Any]:
    """选中仓库 + 同主功能类同类（相似度优先，不足时用同主类高星项目补齐，保证可对比）。"""
    repos = load_repos_cached(db)
    sel = next((r for r in repos if (r["full_name"] or "").lower() == full_name.lower()), None)
    if sel is None:
        return {"error": "not_found", "full_name": full_name}
    pc = sel["primary_category"]
    peers = [r for r in repos if r["primary_category"] == pc and r["full_name"] != sel["full_name"]]
    peers = sorted(peers, key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
    peers = peers[: max(1, min(int(limit), 200))]
    sim = similar_repos(db, full_name, topk=8, repo_list=repos)
    # 相似度命中不足 8 个时，用同主类项目补齐（优先共享细标签/功能关键词，再按 star），避免"只有 1 个同类"无法对比
    if len(sim) < 8:
        have = {x["full_name"] for x in sim}
        have.add(sel["full_name"])
        sel_tags = set(sel.get("sub_tags") or [])
        sel_kw = set(sel.get("keywords") or [])
        cand = []
        for p in peers:
            if p["full_name"] in have:
                continue
            st = len(sel_tags & set(p.get("sub_tags") or []))
            kw = len(sel_kw & set(p.get("keywords") or []))
            cand.append((st, kw, p["metrics"].get("stars") or 0, p))
        cand.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
        for st, _kw, _stars, p in cand:
            d = _info(p)
            d["sim"] = None
            d["shared_tags"] = st
            sim.append(d)
            if len(sim) >= 8:
                break
    return {"selected": _info(sel),
            "primary_category": pc,
            "similar": sim,
            "peers": sim or [_info(p) for p in peers[:6]]}


def category_counts(db: DB) -> dict[str, int]:
    from collections import Counter
    return dict(Counter(r["category"] for r in load_repos_cached(db)))
