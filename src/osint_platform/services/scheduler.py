"""调度（GitHub 图谱独立版）：

- 源级：按 source.schedule 自动采集（以 DB 配置为准）；同源单实例由 collector 保证；
  schedule 走 ≥10 分钟校验。
- 心跳：last_success = 最近一次采集成功时间（供 /api/health 判断）。
- 去掉全球热点平台的 watch 匹配、告警推送、流水线、看门狗。
"""
from __future__ import annotations

import datetime
import threading
import time
from typing import Any, Optional

from ..adapters import AdapterRegistry
from ..storage import DB, now_iso

# 源级同槽去重：按「源 × 分钟槽」键
_LAST_SOURCE_RUN: set = set()

# 调度器心跳：last_success = 最近一次采集成功时间
_TICKER_STATE: dict[str, Any] = {
    "last_success": None,
    "interval": 60,
    "running": False,
    "current_source": None,
}


def _run_limited(fn, timeout: float, name: str) -> tuple[Any, threading.Thread]:
    """在独立 daemon 线程执行 fn，超时放弃（无法强制中断，泄漏可接受且罕见）。

    返回 ``(result, thread)``：
    - result：fn 的返回值 / ``{'timed_out': True}`` / ``{'error': str}``；
    - thread：执行线程，调用方可用 ``is_alive()`` 判断上一轮是否仍运行。
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["v"] = fn()
        except Exception as exc:  # noqa: BLE001 — 由调用方决定是否忽略
            box["e"] = exc

    t = threading.Thread(target=target, daemon=True, name=name)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return {"timed_out": True}, t
    if "e" in box:
        # 保留原异常对象：collector 需据此识别 SourcePartialFailure 并取出部分结果。
        return {"error": str(box["e"]), "exc": box["e"]}, t
    return box.get("v"), t


# ---------- cron 语义（分 时 日 月 周） ----------
def _match_field(field: str, value: int) -> bool:
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        rng = part
        if "/" in part:
            rng, _, step_s = part.partition("/")
            try:
                step = max(1, int(step_s))
            except ValueError:
                step = 1
        if rng == "*":
            if value % step == 0:
                return True
            continue
        if "-" in rng:
            a, _, b = rng.partition("-")
            try:
                a_i, b_i = int(a), int(b)
            except ValueError:
                continue
            if a_i <= value <= b_i and (value - a_i) % step == 0:
                return True
        else:
            try:
                if value == int(rng):
                    return True
            except ValueError:
                continue
    return False


def cron_matches(expr: str, dt: datetime.datetime) -> bool:
    fields = (expr or "").split()
    if len(fields) != 5:
        return False
    minute, hour, dom, month, dow = fields
    dow_value = dt.isoweekday() % 7
    return (
        _match_field(minute, dt.minute)
        and _match_field(hour, dt.hour)
        and _match_field(dom, dt.day)
        and _match_field(month, dt.month)
        and _match_field(dow, dow_value)
    )


def _expand_field(field: str, lo: int, hi: int) -> set:
    vals: set = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("空字段")
        step = 1
        rng = part
        if "/" in part:
            rng, _, step_s = part.partition("/")
            try:
                step = int(step_s)
            except ValueError:
                raise ValueError("非法步长 %r" % part)
            if step <= 0:
                raise ValueError("步长必须为正")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a_s, _, b_s = rng.partition("-")
            try:
                a, b = int(a_s), int(b_s)
            except ValueError:
                raise ValueError("非法范围 %r" % part)
        else:
            try:
                a = b = int(rng)
            except ValueError:
                raise ValueError("非法值 %r" % part)
        if a < lo or b > hi or a > b:
            raise ValueError("超出范围 %r" % part)
        vals.update(range(a, b + 1, step))
    return vals


def validate_cron(expr: str):
    fields = (expr or "").split()
    if len(fields) != 5:
        return False, "需要 5 个字段（分 时 日 月 周）"
    try:
        _expand_field(fields[0], 0, 59)
        _expand_field(fields[1], 0, 23)
        _expand_field(fields[2], 1, 31)
        _expand_field(fields[3], 1, 12)
        _expand_field(fields[4], 0, 7)
    except ValueError as e:
        return False, str(e)
    return True, ""


def cron_min_interval_minutes(expr: str) -> int:
    fields = (expr or "").split()
    if len(fields) != 5:
        return 0
    try:
        mins = sorted(_expand_field(fields[0], 0, 59))
    except ValueError:
        return 0
    if not mins:
        return 0
    if len(mins) == 1:
        return 60
    gaps = [b - a for a, b in zip(mins, mins[1:])]
    gaps.append(60 - mins[-1] + mins[0])
    return min(gaps)


# ---------- 源级调度 ----------
def run_due_sources(
    db: DB, registry: AdapterRegistry, now: Optional[datetime.datetime] = None
) -> dict[str, Any]:
    """按 source.schedule 自动采集到点的源；同源单实例由 collector 保证。"""
    from .collector import collect_source

    now = now or datetime.datetime.now()
    ran: dict[str, Any] = {}
    for s in db.list_sources():            # DB 为源权威
        if not s.get("enabled"):
            continue
        cfg = s.get("config") or {}
        schedule = cfg.get("schedule") or ""
        if not schedule:
            continue
        ok, reason = validate_cron(schedule)
        if not ok:
            db.record_run_log(s["id"], "error", 0, "invalid schedule: %s" % reason)
            continue
        if cron_min_interval_minutes(schedule) < 10:
            db.record_run_log(s["id"], "error", 0, "schedule < 10min")
            continue
        if not cron_matches(schedule, now):
            continue
        slot = (s["id"], now.strftime("%Y%m%d%H%M"))
        if slot in _LAST_SOURCE_RUN:
            continue
        _LAST_SOURCE_RUN.add(slot)
        _TICKER_STATE["current_source"] = {"id": s["id"], "started": now_iso()}
        run_cfg = cfg
        next_cursor = None
        _p = cfg.get("params") or {}
        if _p.get("group_size"):
            cur_i = int(_p.get("group_cursor") or 0)
            run_cfg = dict(cfg)
            run_cfg["params"] = dict(_p)
            run_cfg["params"]["group_cursor"] = cur_i
            next_cursor = cur_i + 1
        try:
            ran[s["id"]] = collect_source(db, registry, run_cfg)
        finally:
            _TICKER_STATE["current_source"] = None
            _st = (ran.get(s["id"]) or {}).get("state")
            if _st in ("ok", "no-results", "timeout"):
                _TICKER_STATE["last_success"] = now_iso()
            if next_cursor is not None:
                try:
                    db.update_source_fields(
                        s["id"], config={"params": {"group_cursor": next_cursor}})
                except Exception:  # noqa: BLE001 — 游标推进失败不影响采集
                    pass
    # GitHub 新条目采集后自动归类（增量闭环）
    gh = ran.get("github") or {}
    if gh.get("items"):
        try:
            from .collector import classify_pending_async
            classify_pending_async(db)
        except Exception:  # noqa: BLE001 — 归类失败不阻断本轮调度
            pass
    return ran


def start_ticker(
    db: DB,
    registry: AdapterRegistry,
    interval: int = 60,
    stop_event: Optional[threading.Event] = None,
) -> threading.Thread:
    """后台 ticker：只跑源级采集 run_due_sources，成功后刷新心跳。"""
    stop = stop_event or threading.Event()
    _TICKER_STATE["interval"] = int(interval)
    _TICKER_STATE["running"] = True

    def _collect_loop() -> None:
        while not stop.is_set():
            try:
                run_due_sources(db, registry)
                _TICKER_STATE["last_success"] = now_iso()
            except Exception:  # noqa: BLE001 — 采集线程不应因单次失败退出
                pass
            stop.wait(max(1, int(interval)))

    t = threading.Thread(target=_collect_loop, daemon=True, name="osint-scheduler")
    t.start()
    return t


def ticker_heartbeat() -> dict[str, Any]:
    """调度器心跳：last_success = 最近一次采集成功时间。"""
    state = dict(_TICKER_STATE)
    last = state.get("last_success")
    interval = int(state.get("interval") or 60)
    ok = False
    age_secs = None
    if last:
        try:
            last_dt = datetime.datetime.fromisoformat(last)
            now_dt = datetime.datetime.now(last_dt.tzinfo)
            age_secs = (now_dt - last_dt).total_seconds()
            ok = age_secs <= 2 * interval
        except (ValueError, TypeError):
            ok = False
    return {
        "running": bool(state.get("running")),
        "interval_secs": interval,
        "last_success": last,
        "age_secs": age_secs,
        "heartbeat_ok": ok,
        "current_source": state.get("current_source"),
    }
