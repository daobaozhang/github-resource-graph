"""services/config.py 测试：配置加载 / 路径解析 / 源同步。"""
from __future__ import annotations

from pathlib import Path

from osint_platform.services import config as cfg_service


def _write_config(root: Path, dsn: str = "sqlite:///data/github_graph.db") -> None:
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.yaml").write_text(
        f"platform:\n  storage:\n    dsn: \"{dsn}\"\n", encoding="utf-8")


def test_load_yaml_and_config(tmp_path):
    _write_config(tmp_path)
    cfg = cfg_service.load_config(tmp_path)
    assert cfg["platform"]["storage"]["dsn"] == "sqlite:///data/github_graph.db"
    assert cfg["_root"] == str(tmp_path)
    assert cfg["_sources_file"] == str(tmp_path / "config" / "sources.yaml")


def test_db_path_sqlite(tmp_path):
    _write_config(tmp_path)
    cfg = cfg_service.load_config(tmp_path)
    p = cfg_service.db_path(cfg, tmp_path)
    assert p == str(tmp_path / "data" / "github_graph.db")


def test_data_dir(tmp_path):
    _write_config(tmp_path)
    cfg = cfg_service.load_config(tmp_path)
    d = cfg_service.data_dir(cfg, tmp_path)
    assert d == str(tmp_path / "data")


def test_db_path_default(tmp_path):
    # 无 dsn → 默认 data/osint.db
    cfg = {"platform": {"storage": {}}}
    assert cfg_service.db_path(cfg, tmp_path) == str(tmp_path / "data" / "osint.db")


def test_sync_sources_from_config(tmp_path, db):
    # 写一个含 github 的 sources.yaml，sync 到 DB（幂等）
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "sources.yaml").write_text(
        "sources:\n  - id: github\n    name: GitHub\n    type: github\n"
        "    enabled: true\n    credentials:\n      token_env: GITHUB_TOKEN\n"
        "  - id: second\n    name: Second\n    type: github\n    enabled: true\n",
        encoding="utf-8")
    n = cfg_service.sync_sources_from_config(db, tmp_path)
    assert n >= 1  # second 新增（github 已存在）
    assert db.get_source("second") is not None
