"""增量归类：为尚未按当前模型版本归类的 GitHub 项目批量生成分类。

作为 CLI 运行（容器内）：
  python3 -m osint_platform.tools.classify_pending --workers 4

也可由采集流程在采集完成后自动调用 run()。
说明：
- 只处理 repo_classification 缺失或 model_version 落后的 GitHub 条目；
- 每线程独立 DB 连接；已归类的自动跳过，因此可反复运行、断点续跑。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

# 进程级互斥：避免多个归类进程同时打 LLM 造成大面积超时/失败
_LOCK_PATH = "/tmp/classify_pending.lock"
_lock_handle = None


def _acquire_lock() -> bool:
    global _lock_handle
    try:
        import fcntl
    except ImportError:  # 非 Linux 环境（如本地 Windows）不加锁
        return True
    try:
        fh = open(_LOCK_PATH, "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_handle = fh
        return True
    except Exception:  # noqa: BLE001 — 已有进程持锁
        return False


def _release_lock() -> None:
    global _lock_handle
    if _lock_handle is None:
        return
    try:
        import fcntl
        fcntl.flock(_lock_handle, fcntl.LOCK_UN)
    except Exception:  # noqa: BLE001
        pass
    try:
        _lock_handle.close()
    except Exception:  # noqa: BLE001
        pass
    _lock_handle = None


def _work(db_path: str, config_dir: str, row: dict) -> bool:
    from ..services import github_classify as ghc
    from ..storage import DB

    db = DB(db_path)
    try:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        res = ghc.get_or_build(
            db, row["title"], row["title"],
            meta.get("description") or "", row["summary"] or "",
            meta.get("topics") or [], config_dir)
        return bool(res)
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def load_pending(db_path: str, limit: int = 0) -> list[dict]:
    from ..services import github_classify as ghc
    from ..storage import DB

    db = DB(db_path)
    try:
        sql = ("SELECT n.title, n.summary, n.metadata FROM normalized_item n "
               "LEFT JOIN repo_classification c ON c.full_name=n.title "
               "WHERE n.source_id='github' AND (c.primary_category IS NULL OR c.model_version<>?) "
               "ORDER BY n.id")
        params: list = [ghc.MODEL_VERSION]
        if limit and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(r) for r in db.conn.execute(sql, params).fetchall()]
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def run(db_path: str = "/app/data/osint.db", config_dir: str = "/app/config",
        workers: int = 4, limit: int = 0,
        progress: Optional[Any] = None) -> dict:
    """批量归类（两轮：并发 + 失败串行重试）；返回 {total, ok, fail, elapsed_sec}。"""
    if not _acquire_lock():
        print("another classify_pending is running; skip", flush=True)
        return {"total": 0, "ok": 0, "fail": 0, "elapsed_sec": 0, "skipped": True}
    try:
        return _run_locked(db_path, config_dir, workers, limit, progress)
    finally:
        _release_lock()


def _run_locked(db_path: str, config_dir: str, workers: int, limit: int,
                progress: Optional[Any]) -> dict:
    rows = load_pending(db_path, limit)
    total = len(rows)
    print(f"pending: {total}", flush=True)
    if not total:
        return {"total": 0, "ok": 0, "fail": 0, "elapsed_sec": 0}
    ok = 0
    t0 = time.time()
    remaining = rows
    for attempt, conc in ((1, workers), (2, 1)):
        if not remaining:
            break
        failed: list = []
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, min(conc, 8))) as ex:
            for r, good in zip(remaining, ex.map(lambda x: _work(db_path, config_dir, x), remaining)):
                done += 1
                if good:
                    ok += 1
                else:
                    failed.append(r)
                if done % 100 == 0:
                    rate = done / max(1e-6, time.time() - t0)
                    print(f"[pass{attempt}] {done}/{len(remaining)} ok={ok} fail={len(failed)} "
                          f"rate={rate:.1f}/s elapsed={int(time.time()-t0)}s", flush=True)
                    if progress is not None:
                        try:
                            progress(done, len(remaining), ok, len(failed))
                        except Exception:  # noqa: BLE001
                            pass
        remaining = failed
    fail = len(remaining)
    return {"total": total, "ok": ok, "fail": fail, "elapsed_sec": int(time.time() - t0)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/app/data/osint.db")
    ap.add_argument("--config", default="/app/config")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    res = run(a.db, a.config, workers=a.workers, limit=a.limit)
    print(f"DONE ok={res['ok']} fail={res['fail']} elapsed={res['elapsed_sec']}s", flush=True)


if __name__ == "__main__":
    main()
