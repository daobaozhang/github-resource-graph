"""FastAPI 应用（GitHub 图谱独立版）：

- GitHub 图谱只读接口（/api/github/*、/api/freshness/github、/api/health）公开；
- 写（手动补录 /api/github/add-repo）：仅 admin 会话 + CSRF；
- admin 登录 + 会话 cookie（HttpOnly/SameSite=Strict）；
- MCP /mcp 默认免 token（自用场景）。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..adapters import AdapterRegistry
from ..services import auth, collector, scheduler
from ..services import github_graph as ghg
from ..storage import DB

SESSION_COOKIE = "osint_session"


def create_app(
    config: dict[str, Any],
    db: DB,
    registry: Optional[AdapterRegistry] = None,
    root: Optional[Path] = None,
    enable_mcp: bool = False,
) -> FastAPI:
    registry = registry or AdapterRegistry()
    root = Path(root) if root else Path.cwd()
    dsn = str(config.get("platform", {}).get("storage", {}).get("dsn", "data/osint.db"))
    if dsn.startswith("sqlite:///"):
        rel = dsn[len("sqlite:///"):]
        p = Path(rel)
        if not p.is_absolute():
            p = root / rel
        data_dir = p.parent
    else:
        data_dir = root / "data"
    agent_token = auth.resolve_token(config, str(data_dir))
    admin = auth.AdminAuth(config, str(data_dir))
    sessions = auth.SessionStore()

    mcp = None
    mcp_app = None
    if enable_mcp:
        from .mcp_server import build_mcp_server
        from mcp.server.transport_security import TransportSecuritySettings

        mcp = build_mcp_server(db, config)
        mcp_app = mcp.streamable_http_app(
            streamable_http_path="/",
            transport_security=TransportSecuritySettings(
                allowed_hosts=[
                    "127.0.0.1", "127.0.0.1:*",
                    "localhost", "localhost:*",
                    "[::1]", "[::1]:*",
                ],
            ),
        )

    import contextlib

    @contextlib.asynccontextmanager
    async def _lifespan(_app):
        sched_cfg = config.get("platform", {}).get("scheduler", {}) or {}
        # 预热 GitHub 项目缓存（图谱搜索/对比高频读，避免首次请求解析大量条目）
        def _warm_gh_cache() -> None:
            try:
                _db = DB(str(db.path))
                try:
                    ghg.load_repos_cached(_db)
                finally:
                    _db.close()
            except Exception:  # noqa: BLE001 — 预热失败不影响启动
                pass

        threading.Thread(target=_warm_gh_cache, daemon=True, name="gh-cache-warm").start()
        ticker_stop = threading.Event()
        ticker_thread = None
        if sched_cfg.get("enabled"):
            ticker_db = DB(str(db.path))
            ticker_thread = scheduler.start_ticker(
                ticker_db, registry, int(sched_cfg.get("tick", 60)), ticker_stop
            )
        try:
            if mcp is not None:
                async with mcp.session_manager.run():
                    yield
            else:
                yield
        finally:
            ticker_stop.set()
            if ticker_thread is not None:
                ticker_thread.join(timeout=5)

    app = FastAPI(title="GitHub Resource Graph", version="0.1.0", lifespan=_lifespan)

    # —— 外网加速：GZip 压缩 + 静态/页面缓存头 ——
    from starlette.middleware.gzip import GZipMiddleware
    app.add_middleware(GZipMiddleware, minimum_size=500)

    @app.middleware("http")
    async def _cache_headers(request, call_next):
        resp = await call_next(request)
        path = request.url.path
        if path.startswith("/vendor/"):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        elif path == "/graph-github":
            resp.headers["Cache-Control"] = "no-cache"
        elif path.startswith("/api/freshness/"):
            resp.headers["Cache-Control"] = "public, s-maxage=20, stale-while-revalidate=60"
        return resp

    # ---------- 身份解析 ----------
    def _session_from_request(request: Request) -> Optional[dict]:
        return sessions.get(request.cookies.get(SESSION_COOKIE))

    def get_identity(
        request: Request,
        authorization: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        # 独立版：GitHub 图谱只读公开；仅 admin 会话需要身份。
        if not auth.auth_enabled(config):
            return {"role": "admin", "agent_id": None, "name": "admin"}
        if _session_from_request(request):
            return {"role": "admin", "agent_id": None, "name": "admin"}
        raise HTTPException(status_code=401, detail="未认证（需要 admin 会话）")

    def require_read() -> dict:
        """前台只读接口：公开，不要求认证。"""
        return {"role": "guest", "agent_id": None, "name": "guest"}

    def require_admin_write(request: Request, identity: dict = Depends(get_identity)) -> dict:
        if identity.get("role") != "admin":
            raise HTTPException(status_code=403, detail="仅 admin 可访问")
        if not auth.auth_enabled(config):
            return identity
        if not admin.changed():
            raise HTTPException(status_code=403, detail="首次启动须先修改管理员口令")
        if not auth.check_csrf(request, _session_from_request(request), config):
            raise HTTPException(status_code=403, detail="CSRF/Origin 校验失败")
        return identity

    # ---------- admin 登录 ----------
    @app.post("/api/admin/login")
    def admin_login(payload: dict[str, Any], request: Request,
                    response: Response) -> dict[str, Any]:
        client = (request.client.host if request.client else "") or "unknown"
        wait_s = auth._login_throttle.delay_for(client)
        if wait_s > 0:
            import time
            time.sleep(wait_s)
        password = str(payload.get("password", ""))
        if not admin.verify(password):
            auth._login_throttle.record_failure(client)
            raise HTTPException(status_code=401, detail="口令错误")
        auth._login_throttle.reset(client)
        sid, csrf = sessions.create()
        is_https = (request.url.scheme == "https"
                    or request.headers.get("x-forwarded-proto", "").lower() == "https")
        response.set_cookie(
            SESSION_COOKIE, sid, httponly=True, samesite="strict", path="/",
            secure=is_https, max_age=int(sessions.ttl),
        )
        return {"ok": True, "csrf": csrf, "must_change": not admin.changed()}

    @app.post("/api/admin/logout")
    def admin_logout(request: Request) -> dict[str, Any]:
        sessions.delete(request.cookies.get(SESSION_COOKIE))
        return {"ok": True}

    @app.get("/api/admin/whoami")
    def admin_whoami(request: Request, identity: dict = Depends(get_identity)) -> dict[str, Any]:
        if identity.get("role") != "admin":
            raise HTTPException(status_code=403, detail="仅 admin 可访问")
        sess = _session_from_request(request)
        return {"ok": True, "role": "admin", "csrf": (sess or {}).get("csrf", "")}

    @app.post("/api/admin/change-password")
    def admin_change_password(
        payload: dict[str, Any],
        request: Request,
        identity: str = Depends(get_identity),
    ) -> dict[str, Any]:
        if identity.get("role") != "admin":
            raise HTTPException(status_code=403, detail="仅 admin 可改口令")
        if not auth.check_csrf(request, _session_from_request(request), config):
            raise HTTPException(status_code=403, detail="CSRF/Origin 校验失败")
        new_pw = str(payload.get("new_password", ""))
        if len(new_pw) < 8:
            raise HTTPException(status_code=400, detail="新口令至少 8 位")
        admin.change(new_pw)
        return {"ok": True}

    # ---------- 只读接口 ----------
    @app.get("/api/sources")
    def list_sources(_: str = Depends(require_read)) -> dict[str, Any]:
        return {"sources": db.list_sources()}

    @app.get("/api/freshness/github")
    def freshness_github(hours: int = Query(default=24, ge=6, le=168),
                         _: str = Depends(require_read)) -> dict[str, Any]:
        """GitHub 平台的数据收录新鲜度（仅 github 源）。"""
        return db.freshness(source_ids=["github"], hours=hours)

    @app.get("/api/health")
    def health(_: str = Depends(require_read)) -> dict[str, Any]:
        """健康检查：数据库可写 + 调度器心跳 + 各源最近状态。"""
        db_ok = db.health_write_check()
        hb = scheduler.ticker_heartbeat()
        return {
            "ok": db_ok and hb.get("heartbeat_ok", True),
            "db": "ok" if db_ok else "error",
            "scheduler": hb,
        }

    # ---------- GitHub 图谱接口 ----------
    @app.get("/api/github/categories")
    def github_categories(_: str = Depends(require_read)) -> dict[str, Any]:
        wdb = DB(str(db.path))
        try:
            return {"categories": ghg.primary_counts(wdb)}
        finally:
            wdb.close()

    @app.get("/api/github/keywords")
    def github_keywords(_: str = Depends(require_read)) -> dict[str, Any]:
        """功能关键词 → 项目数（图谱按功能分大类用）。"""
        wdb = DB(str(db.path))
        try:
            return {"keywords": ghg.keyword_counts(wdb)}
        finally:
            wdb.close()

    @app.get("/api/github/repos")
    def github_repos(category: Optional[str] = Query(default=None),
                     primary: Optional[str] = Query(default=None),
                     keyword: Optional[str] = Query(default=None),
                     q: Optional[str] = Query(default=None),
                     limit: int = Query(default=60),
                     _: str = Depends(require_read)) -> dict[str, Any]:
        """GitHub 仓库列表（可按 主功能类 / 功能关键词 / 技术类别 / 搜索词 过滤）。"""
        wdb = DB(str(db.path))
        try:
            if primary:
                repos = ghg.repos_by_primary(wdb, primary, limit=max(1, min(int(limit), 200)))
            elif keyword:
                repos = ghg.repos_by_keyword(wdb, keyword, limit=max(1, min(int(limit), 200)))
            else:
                repos = ghg.load_repos_cached(wdb)
                if category and category != "all":
                    repos = [r for r in repos if r["category"] == category]
            if q:
                ql = q.lower()
                repos = [r for r in repos
                         if ql in (r["full_name"] or "").lower()
                         or ql in " ".join(r["metadata"].get("topics") or []).lower()
                         or ql in " ".join(r["metrics"].get("pros") or []).lower()]
            repos = sorted(repos, key=lambda r: (r["metrics"].get("stars") or 0), reverse=True)
            repos = repos[: max(1, min(int(limit), 200))]
            return {"repos": [{"full_name": r["full_name"], "url": r["url"], "author": r["author"],
                               "category": r["category"], "metrics": r["metrics"],
                               "description": (r.get("summary") or r["metadata"].get("description") or "")[:400],
                               "topics": (r["metadata"].get("topics") or []),
                               "keywords": ghg.keywords_of(r["metadata"], r.get("summary") or ""),
                               "primary_category": r.get("primary_category") or "综合/其他",
                               "sub_tags": r.get("sub_tags") or [],
                               "one_line_summary": r.get("one_line_summary") or "",
                               "use_case": ghg.use_case(r["category"], r["metadata"].get("topics"),
                                                        r["metadata"].get("description"))} for r in repos],
                    "total": len(repos)}
        finally:
            wdb.close()

    @app.get("/api/github/tag")
    def github_tag(tag: str = Query(...), limit: int = Query(default=100),
                   _: str = Depends(require_read)) -> dict[str, Any]:
        """取所有含某细标签的项目（跨大类），供点标签跨类关联。"""
        wdb = DB(str(db.path))
        try:
            return {"tag": tag, "items": ghg.repos_by_tag(wdb, tag, limit)}
        finally:
            wdb.close()

    @app.get("/api/github/search")
    def github_search(q: str = Query(...), limit: int = Query(default=20),
                      _: str = Depends(require_read)) -> dict[str, Any]:
        """按项目名/仓库名/功能关键词模糊搜索。"""
        wdb = DB(str(db.path))
        try:
            return {"query": q, "items": ghg.search_repos(wdb, q, limit)}
        finally:
            wdb.close()

    @app.get("/api/github/classify/status")
    def github_classify_status(_: str = Depends(require_read)) -> dict[str, Any]:
        """采集后自动归类任务状态（running/total/ok/fail）。"""
        return collector.classify_status()

    @app.get("/api/github/graph")
    def github_graph(repo: str = Query(...),
                     _: str = Depends(require_read)) -> dict[str, Any]:
        wdb = DB(str(db.path))
        try:
            return ghg.repo_graph(wdb, repo)
        finally:
            wdb.close()

    @app.get("/api/github/compare")
    def github_compare(repo: str = Query(...),
                       _: str = Depends(require_read)) -> dict[str, Any]:
        wdb = DB(str(db.path))
        try:
            return ghg.repo_compare(wdb, repo)
        finally:
            wdb.close()

    @app.get("/api/github/readme")
    def github_readme(repo: str = Query(...),
                      _: str = Depends(require_read)) -> dict[str, Any]:
        """GitHub 项目 README 摘要（按需抓取 + LLM 摘要 + 缓存）。"""
        from ..services import github_readme as gh_rm
        wdb = DB(str(db.path))
        try:
            return gh_rm.get_or_build(wdb, repo, root / "config")
        finally:
            wdb.close()

    @app.post("/api/github/add-repo")
    async def github_add_repo(request: Request,
                              _: dict = Depends(require_admin_write)) -> dict[str, Any]:
        """按 owner/repo 手动添加一个仓库入库（抓取+中文概要+归类）。"""
        from ..services import github_add as gh_add
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = {}
        repo = str((payload or {}).get("repo") or "").strip()
        if not repo:
            raise HTTPException(status_code=400, detail="缺少 repo（owner/name）")
        wdb = DB(str(db.path))
        try:
            return gh_add.add_repo(wdb, repo, root / "config")
        finally:
            wdb.close()

    # ---------- 页面 ----------
    @app.get("/", include_in_schema=False)
    def index() -> HTMLResponse:
        html_path = root / "web" / "graph-github.html"
        if not html_path.exists():
            raise HTTPException(status_code=404, detail="页面不存在")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/graph-github", include_in_schema=False)
    def graph_github_page() -> HTMLResponse:
        html_path = root / "web" / "graph-github.html"
        if not html_path.exists():
            raise HTTPException(status_code=404, detail="页面不存在")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    if mcp_app is not None:
        from .mcp_server import BearerASGIMiddleware

        mcp_cfg = config.get("platform", {}).get("mcp") or config.get("mcp") or {}
        auth_enabled = bool(mcp_cfg.get("auth_enabled", False))
        if auth_enabled:
            # 可选：MCP 要求 Bearer token（与 /api/admin 分离，仅自用场景可选开启）。
            app.mount("/mcp", BearerASGIMiddleware(
                mcp_app, lambda t: {"role": "agent", "agent_id": "local", "name": "local"}
                if auth.check(t, agent_token) else None))
        else:
            # 免 token（自用场景）：无 Authorization 也放行为本地 agent。
            app.mount("/mcp", BearerASGIMiddleware(
                mcp_app, lambda t: {"role": "agent", "agent_id": "local", "name": "local"},
                allow_anonymous=True))

    # 本地静态资源
    vendor_dir = root / "web" / "vendor"
    if vendor_dir.is_dir():
        app.mount("/vendor", StaticFiles(directory=str(vendor_dir)), name="vendor")

    return app
