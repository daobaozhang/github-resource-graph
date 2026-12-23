"""配置加载：config.yaml + sources.yaml，并把配置源同步进 DB。

独立 GitHub 图谱项目版：只保留平台通用配置读取与 github 源同步，
去掉全球热点平台专属的 watch.yaml 导入/导出。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ..storage import DB


def load_yaml(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config(root: Path) -> dict[str, Any]:
    cfg = load_yaml(root / "config" / "config.yaml")
    cfg["_sources_file"] = str(root / "config" / "sources.yaml")
    cfg["_root"] = str(root)
    return cfg


def data_dir(config: dict[str, Any], root: Path) -> str:
    dsn = config.get("platform", {}).get("storage", {}).get("dsn", "")
    if dsn.startswith("sqlite:///"):
        rel = dsn[len("sqlite:///"):]
        return str((root / rel).parent)
    return str(root / "data")


def db_path(config: dict[str, Any], root: Path) -> str:
    dsn = config.get("platform", {}).get("storage", {}).get("dsn", "sqlite:///data/osint.db")
    if dsn.startswith("sqlite:///"):
        rel = dsn[len("sqlite:///"):]
        return str(root / rel)
    return str(root / "data" / "osint.db")


def sync_sources_from_config(db: DB, root: Path) -> int:
    """把 sources.yaml 的源**幂等 seed** 进 DB（以数据库为准）。

    只插入**缺失**的源；已有源不覆盖。返回本次新增的源数量。
    """
    path = Path(root) / "config" / "sources.yaml"
    if not path.exists():
        return 0
    data = load_yaml(path)
    count = 0
    for s in data.get("sources", []):
        if isinstance(s, dict) and s.get("id") and s.get("type"):
            before = db.conn.execute("SELECT id FROM source WHERE id=?", (s["id"],)).fetchone()
            db.upsert_source(s, overwrite=False)
            if before is None:
                count += 1
    return count
