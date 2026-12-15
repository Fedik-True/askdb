"""The only door to the database. Whatever the model writes, it gets here, and here only reading is possible.

Four layers, each enough on its own for the common cases, together for the odd ones:

1. The file is opened read-only (``mode=ro``), so SQLite itself refuses to write.
2. An authorizer callback allows SELECT, reading columns and calling functions, and denies
   everything else: PRAGMA, ATTACH, writes, schema changes, even inside a CTE.
3. One statement per call; ``sqlite3`` refuses ``SELECT 1; DROP TABLE x`` on its own.
4. Limits: a time budget checked while the query runs, a cap on returned rows, and a
   cap on string and blob length so ``randomblob(1e9)`` can't eat the memory.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

ALLOWED = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}
BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
MAX_ROWS = 50
MAX_CELL = 200
TIME_LIMIT = 3.0


class QueryRejected(Exception):
    """The query tried to do something other than read."""


class QueryFailed(Exception):
    """The query is allowed but didn't work: a typo, a missing column, too slow."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    ms: float
    sql: str
    total_rows: int | None = None  # known only when not truncated

    def to_tool(self) -> dict:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": len(self.rows) if not self.truncated else f"more than {len(self.rows)}",
            "truncated": self.truncated,
            "ms": round(self.ms, 1),
        }


@dataclass
class Database:
    path: Path
    conn: sqlite3.Connection = field(repr=False)
    time_limit: float = TIME_LIMIT
    _deadline: float = field(default=0.0, repr=False)

    @classmethod
    def open(cls, path: str | Path, time_limit: float = TIME_LIMIT) -> Database:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        db = cls(path=path, conn=conn, time_limit=time_limit)
        conn.set_authorizer(db._authorize)
        conn.set_progress_handler(db._check_time, 10_000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 20_000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        return db

    def close(self) -> None:
        self.conn.close()

    # -------------------------------------------------------------- guards

    def _authorize(self, action, arg1, arg2, db_name, trigger):  # noqa: ARG002
        if action == sqlite3.SQLITE_FUNCTION and str(arg2).lower() in BLOCKED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if action in ALLOWED else sqlite3.SQLITE_DENY

    def _check_time(self) -> int:
        return 1 if self._deadline and time.monotonic() > self._deadline else 0

    # -------------------------------------------------------------- queries

    def query(self, sql: str, max_rows: int = MAX_ROWS) -> QueryResult:
        sql = sql.strip().rstrip(";").strip()
        if not sql:
            raise QueryFailed("The query is empty.")
        if not re.match(r"(?is)^\s*(--[^\n]*\n\s*)*(select|with|values)\b", sql):
            raise QueryRejected("Only SELECT queries are allowed. This database is read-only for you.")
        started = time.perf_counter()
        self._deadline = time.monotonic() + self.time_limit
        try:
            cursor = self.conn.execute(sql)
            rows = cursor.fetchmany(max_rows + 1)
        except sqlite3.DatabaseError as e:
            message = str(e)
            if "not authorized" in message or "prohibited" in message:
                raise QueryRejected("Only reading is allowed: this query tried something else.") from e
            if "interrupted" in message:
                raise QueryFailed(
                    f"The query took longer than {self.time_limit:g} s and was stopped. "
                    "Check the joins, and filter or aggregate earlier."
                ) from e
            if "one statement at a time" in message:
                raise QueryRejected("One statement per call, please.") from e
            raise QueryFailed(message) from e
        except sqlite3.Warning as e:  # several statements in one string
            raise QueryRejected("One statement per call, please.") from e
        finally:
            self._deadline = 0.0
        columns = [d[0] for d in cursor.description or []]
        truncated = len(rows) > max_rows
        rows = [[_cell(v) for v in row] for row in rows[:max_rows]]
        return QueryResult(columns, rows, truncated, (time.perf_counter() - started) * 1000, sql)

    # -------------------------------------------------------------- what the model can learn about the schema

    def _internal(self, sql: str, params=()) -> list[tuple]:
        """Schema lookups that go around the authorizer, because PRAGMA is denied to the model."""
        self.conn.set_authorizer(None)
        try:
            return self.conn.execute(sql, params).fetchall()
        finally:
            self.conn.set_authorizer(self._authorize)

    def tables(self) -> list[str]:
        rows = self._internal(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
        )
        return [r[0] for r in rows]

    def _table(self, name: str) -> str:
        tables = self.tables()
        if name not in tables:
            raise QueryFailed(f"There's no table called {name!r}. Tables: {', '.join(tables)}.")
        return name

    def columns(self, table: str) -> list[dict]:
        table = self._table(table)
        info = self._internal(f'PRAGMA table_info("{table}")')
        fks = {r[3]: f"{r[2]}.{r[4]}" for r in self._internal(f'PRAGMA foreign_key_list("{table}")')}
        return [
            {"name": c[1], "type": c[2].lower() or "any", "nullable": not (c[3] or c[5]), "primary_key": bool(c[5])}
            | ({"references": fks[c[1]]} if c[1] in fks else {})
            for c in info
        ]

    def row_count(self, table: str) -> int:
        return self._internal(f'SELECT COUNT(*) FROM "{self._table(table)}"')[0][0]

    def describe(self, table: str) -> dict:
        table = self._table(table)
        sample = self._internal(f'SELECT * FROM "{table}" LIMIT 3')
        return {
            "table": table,
            "rows": self.row_count(table),
            "columns": self.columns(table),
            "sample_rows": [[_cell(v) for v in r] for r in sample],
        }

    def column_values(self, table: str, column: str, limit: int = 25) -> dict:
        table = self._table(table)
        if column not in {c["name"] for c in self.columns(table)}:
            raise QueryFailed(f"Table {table} has no column {column!r}.")
        rows = self._internal(
            f'SELECT "{column}", COUNT(*) FROM "{table}" GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT ?', (limit + 1,)
        )
        distinct = self._internal(f'SELECT COUNT(DISTINCT "{column}") FROM "{table}"')[0][0]
        nulls = self._internal(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IS NULL')[0][0]
        return {
            "table": table,
            "column": column,
            "distinct_values": distinct,
            "nulls": nulls,
            "most_common": [{"value": _cell(v), "count": n} for v, n in rows[:limit]],
            "more": distinct > limit,
        }

    def overview(self) -> str:
        """A compact schema for the system prompt: one line per table."""
        lines = []
        for t in self.tables():
            cols = ", ".join(
                f"{c['name']} {c['type']}" + (f" -> {c['references']}" if "references" in c else "")
                for c in self.columns(t)
            )
            lines.append(f"- {t} ({self.row_count(t):,} rows): {cols}")
        return "\n".join(lines)


def _cell(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, str) and len(value) > MAX_CELL:
        return value[:MAX_CELL] + "…"
    return value


# ------------------------------------------------------------------ the demo database


def demo_path() -> Path:
    import os

    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "askdb" / "courier.db"


def build_demo(path: str | Path | None = None, force: bool = False) -> Path:
    """The courier company from sql-dojo: six months of parcels, drivers, depots and complaints."""
    path = Path(path) if path else demo_path()
    if path.exists() and not force:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    script = resources.files("askdb").joinpath("data/courier.sql").read_text(encoding="utf-8")
    with sqlite3.connect(tmp) as conn:
        conn.executescript(script)
    conn.close()
    tmp.replace(path)
    return path


DEMO_NOTES = (
    "This is a small parcel courier's data from 1 June to 30 November 2026. Treat 1 December 2026 as today. "
    "Timestamps are text in local time, 'YYYY-MM-DD HH:MM:SS'. A delivery attempt is successful when its outcome "
    "is 'delivered'; a parcel can have up to three attempts. Prices and refunds are in euros."
)
