"""SQLite 存储层（GitHub 图谱独立版）。

仅包含 GitHub 图谱所需表：source / raw_item / normalized_item / item_snapshot /
repo_readme / repo_classification / run_log（+ SQLite FTS5 trigram 用于搜索）。

可切换 PostgreSQL（OSINT_DB_BACKEND=pg + OSINT_PG_DSN），SQLite 为默认。
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import sqlite3
import threading
from typing import Any, Optional

from .pg_compat import PGConn, to_pg_schema

# 单进程写锁：SQLite 同一时刻只允许一个写者，串行化写入。
_WRITE_LOCK = threading.RLock()


def _is_db_write_error(exc: BaseException) -> bool:
    """是否为数据库写入错误（sqlite3 或 psycopg2）。"""
    if isinstance(exc, sqlite3.OperationalError):
        return True
    return type(exc).__module__.split(".")[0] == "psycopg2"


def _is_retryable_write_error(exc: BaseException) -> bool:
    """判断该写入错误是否值得重试。"""
    if isinstance(exc, sqlite3.OperationalError):
        m = str(exc).lower()
        return "locked" in m or "busy" in m
    if type(exc).__module__.split(".")[0] == "psycopg2":
        pgcode = getattr(exc, "pgcode", None)
        return pgcode in ("40P01", "40001", "55P03", "25P02")
    return False


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _eng(engagement: Optional[dict[str, Any]]) -> Optional[str]:
    if engagement is None:
        return None
    return json.dumps(engagement, ensure_ascii=False, sort_keys=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS source (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    type        TEXT NOT NULL,
    config      TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    origin      TEXT NOT NULL DEFAULT 'own',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_item (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id      TEXT NOT NULL REFERENCES source(id),
    item_key       TEXT NOT NULL,
    first_payload  TEXT NOT NULL,
    latest_payload TEXT NOT NULL,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    UNIQUE(source_id, item_key)
);

CREATE TABLE IF NOT EXISTS normalized_item (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_item_id   INTEGER UNIQUE REFERENCES raw_item(id),
    source_id     TEXT NOT NULL,
    title         TEXT,
    body          TEXT,
    url           TEXT,
    canonical_url TEXT,
    content_hash  TEXT,
    author        TEXT,
    published_at  TEXT,
    engagement    TEXT,
    metadata      TEXT,
    summary       TEXT,
    cluster_id    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_norm_source_pub ON normalized_item(source_id, published_at);
CREATE INDEX IF NOT EXISTS idx_norm_canonical ON normalized_item(canonical_url);
CREATE VIRTUAL TABLE IF NOT EXISTS normalized_fts USING fts5(
    title, body, content='normalized_item', content_rowid='id',
    tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS item_snapshot (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    normalized_item_id INTEGER NOT NULL REFERENCES normalized_item(id),
    captured_at        TEXT NOT NULL,
    engagement         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshot_item ON item_snapshot(normalized_item_id, captured_at);

CREATE TABLE IF NOT EXISTS run_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         TEXT,
    source_id      TEXT,
    state          TEXT NOT NULL,
    items_returned INTEGER DEFAULT 0,
    detail         TEXT,
    recorded_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repo_readme (
    full_name   TEXT PRIMARY KEY,
    summary     TEXT,
    readme_len  INTEGER,
    fetched_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repo_classification (
    full_name        TEXT PRIMARY KEY,
    primary_category TEXT,
    sub_tags         TEXT,
    one_line_summary TEXT,
    model_version    TEXT,
    classified_at    TEXT NOT NULL
);
"""

TABLES = [
    "source", "raw_item", "normalized_item", "item_snapshot", "run_log",
    "repo_readme", "repo_classification",
]


class DB:
    """GitHub 图谱存储：SQLite（默认）或 PostgreSQL。"""

    def __init__(self, path: str, rebuild: bool = False) -> None:
        self.path = str(path)
        self.backend = os.environ.get("OSINT_DB_BACKEND", "sqlite").strip().lower()
        if self.backend == "pg":
            dsn = os.environ.get("OSINT_PG_DSN", "").strip()
            if not dsn:
                raise ValueError("OSINT_DB_BACKEND=pg 但未设置 OSINT_PG_DSN")
            self.conn = PGConn(dsn)
        else:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
        self._tx_lock = threading.Lock()
        if rebuild:
            self.rebuild()
        else:
            self.init_schema()
            self._ensure_columns()

    def init_schema(self) -> None:
        schema = to_pg_schema(SCHEMA) if self.backend == "pg" else SCHEMA
        self.conn.executescript(schema)
        self.conn.commit()

    def rebuild(self) -> None:
        """直接重建表（不写迁移脚本）。"""
        if self.backend == "pg":
            for t in TABLES:
                try:
                    self.conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
                except Exception:
                    with contextlib.suppress(Exception):
                        self.conn.rollback()
            self.conn.commit()
            self.init_schema()
            self._ensure_columns()
            return
        self.conn.execute("PRAGMA foreign_keys=OFF")
        for t in ["normalized_fts"] + TABLES:
            try:
                self.conn.execute(f"DROP TABLE IF EXISTS {t}")
            except sqlite3.OperationalError:
                pass
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    # ---- source（sources.yaml seed / 查询）----
    def upsert_source(self, cfg: dict[str, Any], overwrite: bool = True) -> None:
        """写入/更新源。overwrite=False（yaml seed）时，已有源不覆盖，以数据库为准。"""
        import json as _json
        ts = now_iso()
        tier = cfg.get("tier")
        family = cfg.get("family")
        publisher = cfg.get("publisher")
        is_agg = 1 if cfg.get("is_aggregator") else 0
        trust_label = cfg.get("trust_label")
        existing = self.conn.execute("SELECT id FROM source WHERE id=?", (cfg["id"],)).fetchone()
        if existing:
            if not overwrite:
                return
            self.conn.execute(
                "UPDATE source SET name=?, type=?, config=?, enabled=?, tier=?, family=?,"
                " publisher=?, is_aggregator=?, trust_label=?, updated_at=? WHERE id=?",
                (cfg["name"], cfg["type"], _json.dumps(cfg, ensure_ascii=False),
                 1 if cfg.get("enabled", True) else 0, tier, family, publisher,
                 is_agg, trust_label, ts, cfg["id"]),
            )
        else:
            self.conn.execute(
                "INSERT INTO source(id,name,type,config,enabled,origin,tier,family,publisher,"
                "is_aggregator,trust_label,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cfg["id"], cfg["name"], cfg["type"], _json.dumps(cfg, ensure_ascii=False),
                 1 if cfg.get("enabled", True) else 0, cfg.get("origin", "own"), tier, family,
                 publisher, is_agg, trust_label, ts, ts),
            )
        self.conn.commit()

    def list_sources(self) -> list[dict[str, Any]]:
        import json as _json
        rows = self.conn.execute("SELECT * FROM source ORDER BY id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            try:
                d["config"] = _json.loads(d["config"])
            except (TypeError, ValueError):
                pass
            out.append(d)
        return out

    def get_source(self, source_id: str) -> Optional[dict[str, Any]]:
        for s in self.list_sources():
            if s["id"] == source_id:
                return s
        return None

    def _table_columns(self, table: str) -> set[str]:
        if self.backend == "pg":
            rows = self.conn.execute(
                "SELECT column_name AS name FROM information_schema.columns"
                " WHERE table_schema='public' AND table_name=?",
                (table,),
            ).fetchall()
        else:
            rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}

    def _ensure_columns(self) -> None:
        # source 扩展列（tier/family/publisher/is_aggregator/trust_label）
        scol = self._table_columns("source")
        for col, ddl in (
            ("tier", "TEXT"), ("family", "TEXT"), ("publisher", "TEXT"),
            ("is_aggregator", "INTEGER NOT NULL DEFAULT 0"),
            ("trust_label", "TEXT"),
        ):
            if col not in scol:
                self.conn.execute(f"ALTER TABLE source ADD COLUMN {col} {ddl}")
        # normalized_item 扩展列（summary 等）
        ncol = self._table_columns("normalized_item")
        for col, ddl in (
            ("country", "TEXT"), ("region", "TEXT"), ("severity", "TEXT"),
            ("excluded", "INTEGER NOT NULL DEFAULT 0"),
            ("extract_version", "TEXT"),
            ("summary", "TEXT"),
        ):
            if col not in ncol:
                self.conn.execute(f"ALTER TABLE normalized_item ADD COLUMN {col} {ddl}")
        self.conn.commit()

    def _retry_write(self, fn, attempts: int = 15, base: float = 0.3):
        import time
        last: Optional[Exception] = None
        for i in range(attempts):
            try:
                with _WRITE_LOCK:
                    try:
                        return fn()
                    except Exception as exc:
                        if not _is_db_write_error(exc):
                            raise
                        with contextlib.suppress(Exception):
                            self.conn.rollback()
                        raise
            except Exception as exc:
                last = exc
                if not _is_retryable_write_error(exc):
                    raise
            time.sleep(base * (i + 1))
        if last:
            raise last

    # ---- raw_item ----
    def upsert_raw_item(self, *a, **k):
        return self._retry_write(lambda: self._upsert_raw_item(*a, **k))

    def _upsert_raw_item(self, source_id: str, item_key: str, raw_payload: dict) -> int:
        ts = now_iso()
        payload = json.dumps(raw_payload, ensure_ascii=False)
        row = self.conn.execute(
            "SELECT id FROM raw_item WHERE source_id=? AND item_key=?",
            (source_id, item_key),
        ).fetchone()
        if row:
            self.conn.execute(
                "UPDATE raw_item SET last_seen_at=?, latest_payload=? WHERE id=?",
                (ts, payload, row["id"]),
            )
            self.conn.commit()
            return int(row["id"])
        _ret = " RETURNING id" if self.backend == "pg" else ""
        cur = self.conn.execute(
            "INSERT INTO raw_item(source_id,item_key,first_payload,latest_payload,first_seen_at,last_seen_at)"
            " VALUES(?,?,?,?,?,?)" + _ret,
            (source_id, item_key, payload, payload, ts, ts),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_raw_first_seen(self, raw_item_id: int) -> Optional[str]:
        row = self.conn.execute(
            "SELECT first_seen_at FROM raw_item WHERE id=?", (raw_item_id,)
        ).fetchone()
        return row["first_seen_at"] if row else None

    # ---- normalized_item ----
    def _fts_delete(self, nid: int, title: Optional[str], body: Optional[str]) -> None:
        if self.backend == "pg":
            return
        self.conn.execute(
            "INSERT INTO normalized_fts(normalized_fts, rowid, title, body) VALUES('delete',?,?,?)",
            (nid, title or "", body or ""),
        )

    def _fts_insert(self, nid: int, title: Optional[str], body: Optional[str]) -> None:
        if self.backend == "pg":
            return
        self.conn.execute(
            "INSERT INTO normalized_fts(rowid, title, body) VALUES(?,?,?)",
            (nid, title or "", body or ""),
        )

    def upsert_normalized_item(self, *a, **k):
        return self._retry_write(lambda: self._upsert_normalized_item(*a, **k))

    def _upsert_normalized_item(
        self,
        raw_item_id: int,
        source_id: str,
        title: Optional[str],
        body: Optional[str],
        url: Optional[str],
        canonical_url: Optional[str],
        content_hash: str,
        author: Optional[str],
        published_at: Optional[str],
        engagement: Optional[dict],
        metadata: dict,
        cluster_id: Optional[str] = None,
    ) -> int:
        ts = now_iso()
        eng_json = _eng(engagement)
        meta_json = json.dumps(metadata, ensure_ascii=False)
        row = self.conn.execute(
            "SELECT id,title,body,content_hash FROM normalized_item WHERE raw_item_id=?",
            (raw_item_id,),
        ).fetchone()
        if row:
            nid = int(row["id"])
            if row["content_hash"] != content_hash:
                self._fts_delete(nid, row["title"], row["body"])
                self.conn.execute(
                    "UPDATE normalized_item SET title=?,body=?,url=?,canonical_url=?,content_hash=?,"
                    "author=?,published_at=?,engagement=?,metadata=?,cluster_id=?,updated_at=? WHERE id=?",
                    (title, body, url, canonical_url, content_hash, author, published_at,
                     eng_json, meta_json, cluster_id, ts, nid),
                )
                self._fts_insert(nid, title, body)
            else:
                self.conn.execute(
                    "UPDATE normalized_item SET engagement=?,metadata=?,cluster_id=?,updated_at=? WHERE id=?",
                    (eng_json, meta_json, cluster_id, ts, nid),
                )
            self.conn.commit()
            return nid
        _ret = " RETURNING id" if self.backend == "pg" else ""
        cur = self.conn.execute(
            "INSERT INTO normalized_item(raw_item_id,source_id,title,body,url,canonical_url,"
            "content_hash,author,published_at,engagement,metadata,cluster_id,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)" + _ret,
            (raw_item_id, source_id, title, body, url, canonical_url, content_hash, author,
             published_at, eng_json, meta_json, cluster_id, ts, ts),
        )
        self.conn.commit()
        nid = int(cur.lastrowid)
        self._fts_insert(nid, title, body)
        self.conn.commit()
        return nid

    def set_item_summary(self, item_id: int, summary: str) -> None:
        def _do():
            self.conn.execute("UPDATE normalized_item SET summary=?, updated_at=? WHERE id=?",
                              (summary, now_iso(), item_id))
            self.conn.commit()
        self._retry_write(_do)

    def record_snapshot_if_changed(self, *a, **k):
        return self._retry_write(lambda: self._record_snapshot_if_changed(*a, **k))

    def _record_snapshot_if_changed(self, normalized_item_id: int, engagement: Optional[dict]) -> bool:
        if engagement is None:
            return False
        eng_json = _eng(engagement)
        last = self.conn.execute(
            "SELECT engagement FROM item_snapshot WHERE normalized_item_id=?"
            " ORDER BY captured_at DESC, id DESC LIMIT 1",
            (normalized_item_id,),
        ).fetchone()
        if last is not None and last["engagement"] == eng_json:
            return False
        self.conn.execute(
            "INSERT INTO item_snapshot(normalized_item_id, captured_at, engagement) VALUES(?,?,?)",
            (normalized_item_id, now_iso(), eng_json),
        )
        self.conn.commit()
        return True

    def record_run_log(
        self,
        source_id: str,
        state: str,
        items_returned: int = 0,
        detail: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> None:
        import time
        sql = ("INSERT INTO run_log(job_id,source_id,state,items_returned,detail,recorded_at)"
               " VALUES(?,?,?,?,?,?)")
        args = (job_id, source_id, state, items_returned, detail, now_iso())
        last: Optional[Exception] = None
        for i in range(15):
            try:
                with _WRITE_LOCK:
                    try:
                        self.conn.execute(sql, args)
                        self.conn.commit()
                        return
                    except Exception as exc:
                        if not _is_db_write_error(exc):
                            raise
                        with contextlib.suppress(Exception):
                            self.conn.rollback()
                        raise
            except Exception as exc:
                last = exc
                if not _is_retryable_write_error(exc):
                    raise
            time.sleep(0.3 * (i + 1))
        if last:
            raise last

    # ---- repo_readme ----
    def get_repo_readme(self, full_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT full_name, summary, readme_len, fetched_at FROM repo_readme WHERE full_name=?",
            (full_name,)).fetchone()
        return dict(row) if row else None

    def set_repo_readme(self, full_name: str, summary: str, readme_len: int) -> None:
        def _do():
            self.conn.execute(
                "INSERT INTO repo_readme(full_name, summary, readme_len, fetched_at) VALUES(?,?,?,?)"
                " ON CONFLICT(full_name) DO UPDATE SET summary=excluded.summary,"
                " readme_len=excluded.readme_len, fetched_at=excluded.fetched_at",
                (full_name, summary, int(readme_len), now_iso()))
            self.conn.commit()
        self._retry_write(_do)

    # ---- repo_classification ----
    def get_repo_classification(self, full_name: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT full_name, primary_category, sub_tags, one_line_summary, model_version,"
            " classified_at FROM repo_classification WHERE full_name=?", (full_name,)).fetchone()
        return dict(row) if row else None

    def set_repo_classification(self, full_name: str, primary_category: str,
                                sub_tags: list, one_line_summary: str, model_version: str) -> None:
        def _do():
            self.conn.execute(
                "INSERT INTO repo_classification(full_name, primary_category, sub_tags,"
                " one_line_summary, model_version, classified_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(full_name) DO UPDATE SET primary_category=excluded.primary_category,"
                " sub_tags=excluded.sub_tags, one_line_summary=excluded.one_line_summary,"
                " model_version=excluded.model_version, classified_at=excluded.classified_at",
                (full_name, primary_category, json.dumps(sub_tags or [], ensure_ascii=False),
                 one_line_summary or "", model_version or "", now_iso()))
            self.conn.commit()
        self._retry_write(_do)

    def items_needing_classification(self, limit: int = 500) -> list[dict[str, Any]]:
        """GitHub 中尚未归类的条目（供增量归类）。"""
        rows = self.conn.execute(
            "SELECT n.id, n.title, n.summary, n.metadata FROM normalized_item n"
            " LEFT JOIN repo_classification c ON c.full_name=n.title"
            " WHERE n.source_id='github' AND c.full_name IS NULL ORDER BY n.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def freshness(self, source_ids: Optional[list[str]] = None,
                  exclude_source_ids: Optional[list[str]] = None,
                  hours: int = 24) -> dict[str, Any]:
        """返回数据收录新鲜度：最近入库时间 + 逐小时时间线 + 今日新增。

        时间线按逐小时聚合（GitHub 平台用 ``source_ids=["github"]``）。
        """
        where, args = [], []
        if source_ids:
            where.append("source_id IN (%s)" % ",".join("?" * len(source_ids)))
            args.extend(source_ids)
        if exclude_source_ids:
            where.append("source_id NOT IN (%s)" % ",".join("?" * len(exclude_source_ids)))
            args.extend(exclude_source_ids)
        cond = (" WHERE " + " AND ".join(where)) if where else ""

        row = self.conn.execute(
            "SELECT MAX(created_at) AS last_at FROM normalized_item" + cond, args
        ).fetchone()
        last_at = (row["last_at"] if row else None)

        if self.backend == "pg":
            today_expr = ("created_at::timestamptz AT TIME ZONE 'Asia/Shanghai'"
                          " >= (now() AT TIME ZONE 'Asia/Shanghai')::date")
        else:
            today_expr = "created_at >= date('now','localtime')"
        today_where = " AND ".join(where + [today_expr])
        today = self.conn.execute(
            "SELECT COUNT(*) AS c FROM normalized_item WHERE " + today_where, args
        ).fetchone()
        today_count = int(today["c"]) if today else 0

        if self.backend == "pg":
            bucket = ("to_char(date_trunc('hour', created_at::timestamptz"
                      " AT TIME ZONE 'Asia/Shanghai'), 'MM-DD HH24:00')")
            since = "created_at::timestamptz >= now() - interval '%d hours'" % int(hours)
        else:
            bucket = "strftime('%m-%d %H:00', created_at)"
            since = "created_at >= datetime('now', '-%d hours')" % int(hours)
        tl_where = " AND ".join(where + [since])
        rows = self.conn.execute(
            "SELECT %s AS hr, COUNT(*) AS c FROM normalized_item WHERE %s"
            " GROUP BY hr ORDER BY hr" % (bucket, tl_where), args
        ).fetchall()
        hourly = [{"hour": r["hr"], "items": int(r["c"])} for r in rows]

        return {
            "last_item_at": last_at,
            "today_items": today_count,
            "hourly": hourly,
            "window_hours": int(hours),
        }

    def health_write_check(self) -> bool:
        """数据库可写测试（TEMP 表，不触碰正式表）。"""
        import contextlib
        try:
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS _health_probe (x INTEGER)")
            self.conn.execute("INSERT INTO _health_probe (x) VALUES (1)")
            row = self.conn.execute("SELECT x FROM _health_probe LIMIT 1").fetchone()
            self.conn.execute("DROP TABLE IF EXISTS _health_probe")
            self.conn.commit()
            return row is not None and int(row["x"]) == 1
        except Exception:
            with contextlib.suppress(Exception):
                self.conn.rollback()
            return False

    def update_source_fields(self, source_id: str, **fields) -> bool:
        """更新源字段（支持 config 嵌套合并，如 config.params.group_cursor）。"""
        import json as _json
        allowed = {"tier", "family", "publisher", "trust_label", "is_aggregator"}
        sets, args = [], []
        for k, v in fields.items():
            if v is None:
                continue
            if k in allowed:
                if k == "is_aggregator":
                    v = 1 if v else 0
                sets.append(f"{k}=?")
                args.append(v)
            elif k == "config" and isinstance(v, dict):
                row = self.conn.execute(
                    "SELECT config FROM source WHERE id=?", (source_id,)).fetchone()
                if not row:
                    return False
                try:
                    cur = _json.loads(row["config"]) if row["config"] else {}
                except (TypeError, ValueError):
                    cur = {}
                self._deep_merge(cur, v)
                sets.append("config=?")
                args.append(_json.dumps(cur, ensure_ascii=False))
        if not sets:
            return False
        cur = self.conn.execute(
            f"UPDATE source SET {', '.join(sets)}, updated_at=? WHERE id=?",
            (*args, now_iso(), source_id))
        self.conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> None:
        """递归合并 src 进 dst（dict 深合并；list/标量直接覆盖）。"""
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                DB._deep_merge(dst[k], v)
            else:
                dst[k] = v
