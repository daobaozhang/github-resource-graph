"""采集流水线（GitHub 图谱独立版）：fetch → raw_item → normalized_item → run_log。

同源单实例：同一 source_id 同时只允许一个采集任务；上一轮未完成则跳过并写 run_log。
GitHub 有新条目入库时，后台自动触发增量归类（不阻塞采集与调度）。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Optional

from ..adapters import AdapterRegistry, FetchQuery, SourceConfig, SourceHealth
from ..adapters.github import SourcePartialFailure
from ..storage import DB
from .scheduler import _run_limited

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

# 在飞 fetch 线程登记：_run_limited 超时返回时线程并不会停止，若此时就释放源锁，
# 下一轮会与之并发进入临界区。这里按 source_id 记录线程引用：超时时不释放锁，
# 由泄漏线程结束后自行释放。
_INFLIGHT: dict[str, threading.Thread] = {}
_INFLIGHT_GUARD = threading.Lock()
_OWN_LOCK: dict[str, bool] = {}

# 单源采集总耗时上限（秒）；GitHub 多词×多路由×分页串行，需要更多时间。
_SOURCE_TIMEOUT_SECS = 60.0
_SOURCE_TIMEOUT_OVERRIDE = {"github": 1800.0}

# config 目录（容器 /app/config，本地 <repo>/config）
_CONFIG_DIR = Path(os.environ.get(
    "OSINT_CONFIG_DIR", str(Path(__file__).resolve().parents[3] / "config")))


def _source_timeout(source_type: str) -> float:
    return float(_SOURCE_TIMEOUT_OVERRIDE.get(source_type, _SOURCE_TIMEOUT_SECS))


def _source_lock(source_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(source_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[source_id] = lock
        return lock


def collect_source(
    db: DB,
    registry: AdapterRegistry,
    cfg: dict[str, Any],
    query: Optional[FetchQuery] = None,
) -> dict[str, Any]:
    """采集单个源；同源并发时跳过并记 run_log。"""
    source_id = str(cfg.get("id") or "")
    if not source_id:
        return {"source_id": "", "state": "error", "items": 0, "detail": "missing source id"}
    lock = _source_lock(source_id)
    if not lock.acquire(False):
        db.record_run_log(source_id, "skipped", 0, "previous run still in progress")
        return {"source_id": source_id, "state": "skipped", "items": 0,
                "detail": "previous run still in progress"}
    release_here = True
    try:
        result = _collect_locked(db, registry, cfg, query)
        if result.get("state") == "timeout":
            with _INFLIGHT_GUARD:
                t = _INFLIGHT.get(source_id)
            if t is not None and t.is_alive():
                release_here = False
                _OWN_LOCK[source_id] = True
                result["detail"] = (result.get("detail") or "") + \
                    " [fetch thread still running; source lock held until it exits]"
        return result
    finally:
        if release_here:
            lock.release()


def _collect_locked(
    db: DB,
    registry: AdapterRegistry,
    cfg: dict[str, Any],
    query: Optional[FetchQuery] = None,
) -> dict[str, Any]:
    config = SourceConfig(**cfg)
    try:
        adapter_cls = registry.get(config.type)
    except KeyError as exc:
        health = SourceHealth(state="error", detail=str(exc))
        db.record_run_log(config.id, health.state, 0, health.detail)
        return {"source_id": config.id, "state": health.state, "items": 0, "detail": health.detail}

    items = []
    state = "ok"
    detail = None
    snapshots = 0
    timeout = _source_timeout(config.type)
    try:
        _src_id = config.id
        _lock = _source_lock(_src_id)

        def _fetch_wrapper():
            try:
                return adapter_cls().fetch(config, query or FetchQuery(limit=50))
            finally:
                if _OWN_LOCK.pop(_src_id, False):
                    try:
                        _lock.release()
                    except RuntimeError:
                        pass
                with _INFLIGHT_GUARD:
                    _INFLIGHT.pop(_src_id, None)

        fetched, _t = _run_limited(_fetch_wrapper, timeout, "collect-fetch")
        with _INFLIGHT_GUARD:
            if _t is not None and _t.is_alive():
                _INFLIGHT[_src_id] = _t
            else:
                _INFLIGHT.pop(_src_id, None)
        if isinstance(fetched, dict) and fetched.get("timed_out"):
            state = "timeout"
            detail = "single-source collection exceeded %.0fs" % timeout
        else:
            partial_detail = None
            if isinstance(fetched, dict) and fetched.get("error"):
                exc = fetched.get("exc")
                if isinstance(exc, SourcePartialFailure) and exc.items:
                    fetched = exc.items
                    partial_detail = exc.detail
                else:
                    raise RuntimeError(fetched["error"])
            items = fetched or []
            state = "ok" if items else "no-results"
            if partial_detail:
                state = "ok"
                detail = partial_detail
            for it in items:
                raw_id = db.upsert_raw_item(config.id, it.item_key, it.raw_payload)
                published = it.published_at
                meta = it.metadata
                if published is None:
                    published = db.get_raw_first_seen(raw_id)
                    meta = dict(meta)
                    meta["published_at_source"] = "first_seen"
                nid = db.upsert_normalized_item(
                    raw_item_id=raw_id,
                    source_id=config.id,
                    title=it.title,
                    body=it.body,
                    url=it.url,
                    canonical_url=it.canonical_url,
                    content_hash=it.content_hash,
                    author=it.author,
                    published_at=published,
                    engagement=it.engagement,
                    metadata=meta,
                )
                if db.record_snapshot_if_changed(nid, it.engagement):
                    snapshots += 1
    except Exception as exc:  # noqa: BLE001
        state = "unreachable"
        detail = str(exc)[:300]

    db.record_run_log(config.id, state, len(items), detail)
    return {
        "source_id": config.id,
        "state": state,
        "items": len(items),
        "snapshots": snapshots,
        "detail": detail,
    }


def ingest_all(
    db: DB,
    registry: AdapterRegistry,
    sources: list[dict[str, Any]],
) -> dict[str, Any]:
    results = {}
    for s in sources:
        if not s.get("enabled", True):
            results[s["id"]] = {"source_id": s["id"], "state": "skipped", "items": 0}
            continue
        results[s["id"]] = collect_source(db, registry, s)
    # GitHub 有新条目入库时，后台自动触发增量归类（不阻塞采集与调度）。
    gh = results.get("github") or {}
    if gh.get("state") in ("ok", "no-results") and int(gh.get("items") or 0) > 0:
        try:
            classify_pending_async(db)
        except Exception:  # noqa: BLE001 — 归类调度失败不影响采集结果
            pass
    return results


# ---------- 采集后自动增量归类（后台线程） ----------
_CLASSIFY_STATE: dict[str, Any] = {"running": False, "started": None, "finished": None,
                                   "total": 0, "ok": 0, "fail": 0, "last_error": None}
_CLASSIFY_LOCK = threading.Lock()


def classify_status() -> dict[str, Any]:
    """自动归类任务状态（供接口/排查使用）。"""
    with _CLASSIFY_LOCK:
        return dict(_CLASSIFY_STATE)


def classify_pending_async(db: DB, workers: int = 4, limit: int = 0) -> dict[str, Any]:
    """对未归类/旧版本归类的 GitHub 项目启动后台归类；已在跑则跳过。"""
    import datetime as _dt

    with _CLASSIFY_LOCK:
        if _CLASSIFY_STATE["running"]:
            return {"running": True, "already": True}
        _CLASSIFY_STATE.update(running=True,
                               started=_dt.datetime.now(_dt.timezone.utc).isoformat(),
                               finished=None, total=0, ok=0, fail=0, last_error=None)
    db_path = str(db.path)
    config_dir = str(_CONFIG_DIR)

    def _on_progress(done: int, total: int, ok: int, fail: int) -> None:
        with _CLASSIFY_LOCK:
            _CLASSIFY_STATE.update(total=total, ok=ok, fail=fail)

    def _run() -> None:
        try:
            from ..tools import classify_pending as cp
            res = cp.run(db_path, config_dir, workers=workers, limit=limit, progress=_on_progress)
            with _CLASSIFY_LOCK:
                _CLASSIFY_STATE.update(running=False, total=res.get("total", 0),
                                       ok=res.get("ok", 0), fail=res.get("fail", 0),
                                       finished=_dt.datetime.now(_dt.timezone.utc).isoformat())
        except Exception as exc:  # noqa: BLE001
            with _CLASSIFY_LOCK:
                _CLASSIFY_STATE.update(running=False,
                                       last_error=f"{type(exc).__name__}: {exc}",
                                       finished=_dt.datetime.now(_dt.timezone.utc).isoformat())

    threading.Thread(target=_run, daemon=True, name="gh-classify").start()
    return {"running": True, "started": True}
