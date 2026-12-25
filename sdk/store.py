"""Shared WAL-mode SQLite base store for Dynamics v2 plugins."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


class SQLiteStore:
    """Thread-safe, async-friendly WAL SQLite base with schema versioning and pagination."""

    def __init__(self, db_path: str | Path, *, schema_version: int = 1) -> None:
        self.db_path = Path(db_path)
        self.schema_version = schema_version
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._tx_depth = 0

    def init(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=5000"):
                    conn.execute(f"PRAGMA {pragma};")
                conn.execute("CREATE TABLE IF NOT EXISTS _sdk_schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                row = conn.execute("SELECT value FROM _sdk_schema_meta WHERE key = 'schema_version'").fetchone()
                cur = int(row["value"]) if row else 0
                if cur < self.schema_version:
                    self._apply_schema(conn, cur)
                    conn.executemany(
                        "INSERT OR REPLACE INTO _sdk_schema_meta(key, value) VALUES (?, ?)",
                        [("schema_version", str(self.schema_version)), ("updated_at", str(time.time()))],
                    )
                    conn.commit()
            except BaseException:
                # A traceback can keep this local connection alive after init
                # failed. Close it immediately to release any SQLite write lock.
                conn.close()
                raise
            self._conn = conn

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        """Override in subclasses to create or migrate tables."""

    def _ensure(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        return self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._ensure()
            depth = self._tx_depth
            sp = f"_sdk_sp_{depth}" if depth > 0 else ""
            if sp:
                # SQLite treats the first SAVEPOINT as the outer transaction.
                # Releasing it would commit a nested helper before the caller
                # can roll back. Keep top-level BEGIN IMMEDIATE choices intact.
                if not conn.in_transaction:
                    conn.execute("BEGIN")
                conn.execute(f"SAVEPOINT {sp}")
            self._tx_depth += 1
            try:
                yield conn
                if sp:
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                else:
                    conn.commit()
            except BaseException:
                if sp and conn.in_transaction:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                else:
                    conn.rollback()
                raise
            finally:
                self._tx_depth -= 1

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self.transaction() as conn:
            return conn.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> sqlite3.Cursor:
        with self.transaction() as conn:
            return conn.executemany(sql, seq_of_params)

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._ensure().execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._ensure().execute(sql, params).fetchall()]

    def paginate(self, table: str, *, where: str = "", params: Sequence[Any] = (), order_by: str = "rowid DESC", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        lim, off, clause = max(1, min(int(limit), 500)), max(0, int(offset)), (f" WHERE {where}" if where else "")
        with self._lock:
            conn = self._ensure()
            total = int(conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}{clause}", params).fetchone()["cnt"])
            rows = conn.execute(f"SELECT * FROM {table}{clause} ORDER BY {order_by} LIMIT ? OFFSET ?", (*params, lim, off)).fetchall()
        return {"items": [dict(r) for r in rows], "total": total, "limit": lim, "offset": off}

    async def aexecute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return await asyncio.to_thread(lambda: self.execute(sql, params).rowcount)

    async def afetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.fetchone, sql, params)

    async def afetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.fetchall, sql, params)

    async def arun(self, fn: Callable[[], T]) -> T:
        return await asyncio.to_thread(fn)

    @staticmethod
    def dumps_json(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def loads_json(raw: str | None, default: Any = None) -> Any:
        try:
            return json.loads(raw) if raw else default
        except json.JSONDecodeError:
            return default

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
