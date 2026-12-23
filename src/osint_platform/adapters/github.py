"""GitHub 适配器（Search API；可选 token 提额）。

数据基座改造（图谱前置）：
- 多查询路由：params.queries 查询池（缺省回退 params.query → "osint"），
  每条查询可叠加 new_window_days 的 "新创建" 路（sort=created）。
- 时间语义：published_at 用 created_at（入库/收录时间，干净时间轴）；
  updated_at / pushed_at 单独存 metadata 作为活跃度字段，不再污染时间流。
- 字段补齐：license、open_issues_count、archived、fork、topics、language、
  default_branch、size 等，供图谱同类关联与优劣势对比使用。
- 限流保护：读 X-RateLimit-Remaining，过低时退避；403/429 抛友好错误。
"""
from __future__ import annotations

import datetime
import time
from typing import Any

import requests

from .base import FetchQuery, RawItem, SourceAdapter, SourceConfig, _jsonable

_SEARCH_URL = "https://api.github.com/search/repositories"
_BASE_HEADERS = {
    "User-Agent": "osint-platform-p1",
    "Accept": "application/vnd.github+json",
}
# 每条搜索请求后的最小间隔（秒），多路由时避免触发搜索限流。
# 未认证搜索限流为 10 次/分（即 ≥6s/次）；认证为 30 次/分。
# 实测认证下单次 search 约 4-5s（约 13 次/分），故留 0.5s 间隔即可，靠请求耗时天然限流。
_ROUTE_GAP_SECS = 6.5
_ROUTE_GAP_AUTH = 0.5
# 剩余配额低于该值就暂停本轮后续路由（未认证剩余上限为 10）。
_LOW_QUOTA = 2


def _slice_group(routes: list, group_size: int, cursor: int) -> list:
    """P2 拆批：把路由列表按 ``group_size`` 切组，返回 cursor 指向的那一组。

    多轮采集按 cursor 轮换，逐轮覆盖全部查询词；单轮调用量被压到 1/N，
    避免一次跑 20 分钟把调度线程长期占住、也降低上游抖动的影响面。
    cursor 越界时自动回绕，保证长期运行不会停在空组上。
    """
    if group_size <= 0 or len(routes) <= group_size:
        return routes
    groups = [routes[i : i + group_size] for i in range(0, len(routes), group_size)]
    return groups[cursor % len(groups)]


class SourcePartialFailure(Exception):
    """单源部分路由失败（P3）：仍返回已取到的条目，同时带上失败摘要。

    collector 捕获本异常时会照常入库 ``items``，并把 ``detail`` 记为 warn，
    不再像以前那样把整轮结果整体丢弃。
    """

    def __init__(self, items: list, detail: str):
        super().__init__(detail)
        self.items = items
        self.detail = detail


class GitHubAdapter(SourceAdapter):
    source_type = "github"

    def fetch(self, config: SourceConfig, query: FetchQuery) -> list[RawItem]:
        cfg = config.params or {}
        limit = max(min(int(cfg.get("per_page") or query.limit or 50), 100), 1)
        pages = max(1, min(int(cfg.get("pages") or 1), 3))
        min_stars = int(cfg.get("min_stars") or 0)
        skip_fork = bool(cfg.get("skip_fork", True))
        skip_archived = bool(cfg.get("skip_archived", True))
        routes = self._build_routes(config, query, limit)
        # P2 拆批：按 group_size 切组，cursor 指定本轮跑第几组（多轮轮换覆盖全部词）。
        group_size = max(0, int(cfg.get("group_size") or 0))
        if group_size:
            routes = _slice_group(routes, group_size, int(cfg.get("group_cursor") or 0))
        token = config.credential("token_env")
        headers = dict(_BASE_HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        gap = _ROUTE_GAP_AUTH if token else _ROUTE_GAP_SECS

        by_key: dict[str, RawItem] = {}
        stop = False
        # P3 部分失败容错：单条路由失败只记录并跳过，已取到的结果仍返回。
        failed: list[str] = []
        for route in routes:
            for page in range(1, pages + 1):
                params = {"q": route["q"], "per_page": limit, "sort": route["sort"], "page": page}
                try:
                    resp = self._search(headers, params, route)
                    data = resp.json()
                except (requests.exceptions.RequestException, RuntimeError) as exc:
                    # 仅容忍网络/HTTP/限流类失败（P3）；编程错误（AttributeError、
                    # TypeError 等）继续向上抛，避免把真 bug 掩盖成「路由失败」。
                    failed.append("%s(p%d): %s" % (route.get("route"), page, str(exc)[:80]))
                    # 该路由后续页不再尝试，换下一条路由
                    break
                items = data.get("items") or []
                for repo in items:
                    # 基础质量过滤：fork / 已归档 / 低于最低 star（降噪）
                    if skip_fork and repo.get("fork"):
                        continue
                    if skip_archived and repo.get("archived"):
                        continue
                    if min_stars and (repo.get("stargazers_count") or 0) < min_stars:
                        continue
                    item = self._repo_to_item(repo, route)
                    by_key.setdefault(item.item_key, item)
                remaining = self._remaining(resp)
                if not items or (remaining is not None and remaining < _LOW_QUOTA):
                    stop = True
                    break
                time.sleep(gap)
            if stop:
                break

        result = list(by_key.values())
        # 全部路由都失败且一条没取到 → 视为整源失败（沿用原 unreachable 语义）。
        if failed and not result:
            raise RuntimeError("all routes failed: " + "; ".join(failed[:3]))
        # 部分成功：带回结果并标记告警，由 collector 记为 ok(warn)。
        if failed:
            raise SourcePartialFailure(
                result,
                "partial: %d/%d routes failed (%s)"
                % (len(failed), len(routes) * pages, "; ".join(failed[:3])),
            )
        return result


    # ---- 路由构造 ----
    def _build_routes(self, config: SourceConfig, query: FetchQuery, limit: int) -> list[dict]:
        params = config.params or {}
        base = params.get("queries") or []
        if not base:
            single = (params.get("query") or "").strip() or "osint"
            base = [single]
        routes: list[dict] = []
        new_days = int(params.get("new_window_days") or 0)
        since = query.since
        for q in base:
            q = (q or "").strip()
            # 动态趋势占位符：@new30d=近30天新建高星新星榜，@active7d=近7天活跃高星
            if q.startswith("@"):
                if q == "@new30d":
                    cutoff = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
                    routes.append({"q": f"created:>={cutoff} stars:>50",
                                   "sort": "stars", "route": "new30d"})
                elif q == "@active7d":
                    cutoff = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
                    routes.append({"q": f"pushed:>={cutoff} stars:>500",
                                   "sort": "stars", "route": "active7d"})
                continue
            q = q or "osint"
            if since:
                q = f"{q} updated:>={since}"
            routes.append({"q": q, "sort": "updated", "route": "active"})
            # 高价值路：按 star 排序，确保老牌高星仓库（常被 updated 挤掉）也带 license 等字段入库。
            routes.append({"q": q, "sort": "stars", "route": "stars"})
            if new_days > 0:
                cutoff = (datetime.date.today() - datetime.timedelta(days=new_days)).isoformat()
                routes.append({"q": f"{q} created:>={cutoff}", "sort": "created",
                               "route": "new"})
        return routes

    def _search(self, headers: dict, params: dict, route: dict) -> requests.Response:
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = requests.get(_SEARCH_URL, headers=headers, params=params,
                                    timeout=(10, 30))
                if resp.status_code in (403, 429):
                    raise RuntimeError(
                        f"github search rate-limited ({resp.status_code}): "
                        f"{resp.text[:200]}")
                resp.raise_for_status()
                return resp
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as exc:
                last = exc
                time.sleep(3 * (attempt + 1))
        if last is not None:
            raise last
        raise RuntimeError("github search failed: unknown error")

    @staticmethod
    def _remaining(resp: requests.Response) -> int | None:
        val = resp.headers.get("X-RateLimit-Remaining")
        if val is None:
            return None
        try:
            return int(val)
        except ValueError:
            return None

    def _repo_to_item(self, repo: dict, route: dict) -> RawItem:
        owner = (repo.get("owner") or {}).get("login")
        lic = repo.get("license") or {}
        created = repo.get("created_at")
        updated = repo.get("updated_at")
        pushed = repo.get("pushed_at")
        published = created or updated or pushed
        meta: dict[str, Any] = {
            "stars": repo.get("stargazers_count"),
            "forks": repo.get("forks_count"),
            "open_issues": repo.get("open_issues_count"),
            "language": repo.get("language"),
            "topics": repo.get("topics") or [],
            "license": lic.get("spdx_id") or lic.get("name") or None,
            "archived": bool(repo.get("archived")),
            "fork": bool(repo.get("fork")),
            "default_branch": repo.get("default_branch"),
            "size": repo.get("size"),
            "watchers": repo.get("watchers_count"),
            "description": (repo.get("description") or "")[:2000] or None,
            "created_at": created,
            "updated_at": updated,
            "pushed_at": pushed,
            "route": route.get("route"),
            "sort": route.get("sort"),
        }
        return RawItem(
            item_key=str(repo.get("id")),
            raw_payload=_jsonable(repo),
            title=repo.get("full_name") or repo.get("name"),
            body=meta["description"],
            url=repo.get("html_url"),
            author=owner,
            published_at=published,
            engagement={"stars": repo.get("stargazers_count"),
                        "forks": repo.get("forks_count"),
                        "open_issues": repo.get("open_issues_count")},
            metadata=meta,
        )
