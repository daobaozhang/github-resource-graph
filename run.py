"""启动 GitHub 图谱 Web + REST + MCP 服务。

用法（项目根目录）:
    python run.py                    # 启动 Web/REST/MCP
    python run.py --collect          # 手动触发一次采集（不入库重复则跳过）
    python run.py --classify         # 手动触发一次增量归类
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402

from osint_platform.api import create_app  # noqa: E402
from osint_platform.services import config as cfg_service  # noqa: E402
from osint_platform.storage import DB  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", action="store_true", help="触发一次采集后退出")
    ap.add_argument("--classify", action="store_true", help="触发一次增量归类后退出")
    args = ap.parse_args()

    config = cfg_service.load_config(ROOT)
    db = DB(cfg_service.db_path(config, ROOT))
    cfg_service.sync_sources_from_config(db, ROOT)

    if args.collect or args.classify:
        from osint_platform.adapters import AdapterRegistry
        if args.collect:
            from osint_platform.services import collector
            res = collector.ingest_all(db, AdapterRegistry(), db.list_sources())
            print("collect:", res, flush=True)
        if args.classify:
            from osint_platform.services import collector
            res = collector.classify_pending_async(db)
            print("classify:", res, flush=True)
        db.close()
        return

    app = create_app(config, db, root=ROOT, enable_mcp=True)

    host = config["platform"]["listen_host"]
    port = int(config["platform"]["listen_port"])
    print(f"GitHub Resource Graph 已启动: http://{host}:{port}")
    print("MCP 端点: /mcp（默认免 token；config.yaml mcp.auth_enabled=true 时需 Bearer token）")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
