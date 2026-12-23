"""全包导入与应用构建测试（不联网、不启动服务）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("OSINT_DB_BACKEND", "sqlite")

from osint_platform.adapters import AdapterRegistry  # noqa: E402
from osint_platform.api import create_app  # noqa: E402
from osint_platform.api.mcp_server import build_mcp_server  # noqa: E402
from osint_platform.services import config as cfg_service  # noqa: E402
from osint_platform.storage import DB  # noqa: E402


def test_registry():
    reg = AdapterRegistry()
    assert reg.has("github")
    assert reg.types() == ["github"]
    assert reg.get("github").source_type == "github"


def test_create_app(tmp_path):
    """create_app 构建成功，含 github 路由 + MCP 挂载。"""
    db = DB(str(tmp_path / "app.db"))
    try:
        cfg = cfg_service.load_config(ROOT)
        app = create_app(cfg, db, registry=AdapterRegistry(), root=ROOT, enable_mcp=True)
        paths = {r.path for r in app.routes if hasattr(r, "path")}
        for p in ("/api/github/categories", "/api/github/repos", "/api/github/graph",
                  "/api/github/compare", "/api/github/search", "/api/github/tag",
                  "/api/github/readme", "/api/github/classify/status",
                  "/api/freshness/github", "/api/health", "/graph-github", "/mcp"):
            assert p in paths, f"缺少路由 {p}"
    finally:
        db.close()


def test_build_mcp_server(tmp_path):
    """MCP server 构建成功（6 个 github 工具）。"""
    db = DB(str(tmp_path / "mcp.db"))
    try:
        mcp = build_mcp_server(db, {})
        assert mcp is not None
        assert mcp.name == "github-resource-graph"
    finally:
        db.close()
