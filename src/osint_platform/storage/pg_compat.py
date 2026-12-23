"""PostgreSQL 兼容层（阶段 2）。

把以 sqlite3 风格编写的 ``storage/db.py`` 与 ``services`` 层透明运行在 PostgreSQL 上，
从而把「106+ 处 `.conn` 改造」的风险降到最低：

- 连接对象保留 ``sqlite3.Connection`` 常用接口：
  ``execute`` / ``executemany`` / ``executescript`` / ``commit`` / ``rollback`` / ``close`` / ``cursor``
- ``execute`` 自动把 ``?`` 占位符转 ``%s``，并正确转义 SQL 文本中的 ``%``（LIKE 模式串）
- 自动把 ``INSERT OR IGNORE INTO`` 改写为 ``INSERT INTO ... ON CONFLICT DO NOTHING``
- ``cursor`` 提供 ``fetchone`` / ``fetchall`` / ``lastrowid``（INSERT 后用 ``SELECT lastval()`` 兜底）
- 忽略 ``PRAGMA`` 语句（SQLite 专属）
- 行以 dict 子类返回，支持 ``row["col"]`` 与 ``dict(row)``，兼容 ``sqlite3.Row`` 用法
- 同一连接上的所有操作通过内部锁串行化（psycopg2 连接非线程安全）

注意：``INSERT OR REPLACE`` 需要知道冲突键，无法自动改写，调用方须显式改为
``INSERT ... ON CONFLICT (<pk>) DO UPDATE SET ...``。
"""
from __future__ import annotations

import re
import threading
from typing import Any, Iterable, Iterator, Optional

import psycopg2
import psycopg2.extras


class CompatRow(dict):
    """dict-like row，支持 ``row["col"]``、``row.get(...)`` 与 ``dict(row)``。"""


_INSERT_OR_IGNORE_RE = re.compile(r"(?is)^\s*INSERT\s+OR\s+IGNORE\s+")
_INSERT_OR_REPLACE_RE = re.compile(r"(?is)^\s*INSERT\s+OR\s+REPLACE\s+")


def _convert_placeholders(sql: str) -> str:
    """把 sqlite 风格的 ``?`` 占位符转成 psycopg2 的 ``%s``。

    先转义 SQL 文本里已有的 ``%``（如 ``LIKE '%kw%'``），再把 ``?`` 换成 ``%s``，
    顺序不可颠倒，否则会把自己刚生成的 ``%s`` 也转义掉。
    """
    s = sql.replace("%", "%%")
    s = s.replace("?", "%s")
    return s


def _rewrite_insert(sql: str) -> str:
    """改写 INSERT OR IGNORE / OR REPLACE。"""
    if _INSERT_OR_IGNORE_RE.match(sql):
        s = _INSERT_OR_IGNORE_RE.sub("INSERT ", sql, count=1)
        if "on conflict" not in s.lower():
            s = s.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return s
    if _INSERT_OR_REPLACE_RE.match(sql):
        # 无冲突键无法自动补 ON CONFLICT，退化为普通 INSERT（调用方应显式改写）
        return _INSERT_OR_REPLACE_RE.sub("INSERT ", sql, count=1)
    return sql


def _split_statements(script: str) -> list[str]:
    """按分号拆分多条语句，去掉空语句（DDL 脚本用，不含函数体）。"""
    parts = [p.strip() for p in script.split(";")]
    return [p for p in parts if p]


class PGCursor:
    """包装 psycopg2 cursor，提供 sqlite3 cursor 的常用接口。

    fetch 与 execute 共用同一连接锁：psycopg2 连接非线程安全；若共享连接时
    execute 加锁而 fetch 不加锁，多线程会并发访问底层连接，导致卡死/超时。
    """

    def __init__(self, raw: Any, lock: Any = None) -> None:
        self._raw = raw
        self._lock = lock
        self.lastrowid: Optional[int] = None

    def _guarded(self, fn):
        if self._lock is not None:
            with self._lock:
                return fn()
        return fn()

    def fetchone(self) -> Optional[CompatRow]:
        row = self._guarded(self._raw.fetchone)
        return CompatRow(row) if row is not None else None

    def fetchall(self) -> list[CompatRow]:
        rows = self._guarded(self._raw.fetchall)
        return [CompatRow(r) for r in rows]

    def __iter__(self) -> Iterator[CompatRow]:
        for r in self.fetchall():
            yield r

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount


class PGConn:
    """sqlite3.Connection 风格的 PostgreSQL 连接包装。"""

    def __init__(self, dsn: str) -> None:
        self._raw = psycopg2.connect(
            dsn, cursor_factory=psycopg2.extras.RealDictCursor
        )
        self._raw.autocommit = False
        self._lock = threading.RLock()

    # ---- 内部 ----
    def _run(self, sql: str, params: Optional[Iterable[Any]] = None,
             many: bool = False) -> PGCursor:
        text = sql.strip()
        if not text:
            raise ValueError("empty SQL")
        if text.upper().startswith("PRAGMA"):
            # SQLite 专属指令，PG 下忽略
            return PGCursor(self._raw.cursor(), self._lock)
        text = _rewrite_insert(_convert_placeholders(text))
        cur = self._raw.cursor()
        args = tuple(params) if params is not None else ()
        with self._lock:
            if many:
                cur.executemany(text, list(args))
            else:
                cur.execute(text, args if args else None)
        wrapped = PGCursor(cur, self._lock)
        # INSERT 后取回自增主键（sqlite3 的 lastrowid 语义）。
        # 优先读取调用方显式写的 RETURNING 结果；否则用 lastval() 兜底。
        # 注意 lastval() 返回「本会话最近一次任何序列值」，并发下可能不是本行 id，
        # 因此 db.py 的 5 个 INSERT 点已全部改为 RETURNING id 精确取回。
        if re.match(r"(?is)^\s*insert\s+", text):
            rid = None
            if re.search(r"(?is)\breturning\b", text):
                try:
                    row = cur.fetchone()
                    if row is not None:
                        rid = row.get("id") if isinstance(row, dict) else row[0]
                except Exception:  # noqa: BLE001 — 无结果集时退回 lastval
                    rid = None
            wrapped.lastrowid = int(rid) if rid is not None else self._lastval()
        return wrapped

    def _lastval(self) -> Optional[int]:
        """尝试取回最近 INSERT 的自增主键。

        用 SAVEPOINT 包裹：表无序列时 lastval() 会报错，必须 ROLLBACK TO SAVEPOINT，
        否则 psycopg2 会 abort 整个事务，破坏后续语句。
        """
        raw = self._raw
        cur = raw.cursor()
        try:
            cur.execute("SAVEPOINT _lv")
            cur.execute("SELECT lastval() AS v")
            row = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT _lv")
            return int(row["v"]) if row and row["v"] is not None else None
        except Exception:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT _lv")
                cur.execute("RELEASE SAVEPOINT _lv")
            except Exception:
                pass
            return None

    # ---- sqlite3.Connection 接口 ----
    def execute(self, sql: str, params: Optional[Iterable[Any]] = None) -> PGCursor:
        return self._run(sql, params, many=False)

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> PGCursor:
        return self._run(sql, seq, many=True)

    def executescript(self, script: str) -> PGCursor:
        cur = None
        with self._lock:
            raw = self._raw.cursor()
            for st in _split_statements(script):
                if st.upper().startswith("PRAGMA"):
                    continue
                raw.execute(_rewrite_insert(st))
            cur = PGCursor(raw, self._lock)
        return cur

    def cursor(self) -> PGCursor:
        return PGCursor(self._raw.cursor(), self._lock)

    def commit(self) -> None:
        with self._lock:
            self._raw.commit()

    def rollback(self) -> None:
        with self._lock:
            self._raw.rollback()

    def close(self) -> None:
        with self._lock:
            self._raw.close()

    # ---- 事务上下文（供 db.transaction() 复用 sqlite 写法）----
    def __enter__(self) -> "PGConn":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def to_pg_schema(schema: str) -> str:
    """把 SQLite DDL 转成 PostgreSQL DDL。

    - 删除 FTS5 虚拟表定义（PG 不建，搜索改 ILIKE/pg_trgm）
    - ``INTEGER PRIMARY KEY AUTOINCREMENT`` → ``BIGSERIAL PRIMARY KEY``
    """
    s = re.sub(r"(?is)CREATE\s+VIRTUAL\s+TABLE[^;]*;", "", schema)
    s = re.sub(
        r"(?i)INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT",
        "BIGSERIAL PRIMARY KEY",
        s,
    )
    return s
