"""Lightweight SQLite Token Usage store & aggregation queries (30-day rolling retention)."""

from __future__ import annotations

import datetime
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..sdk import SQLiteStore
from ..sdk.usage import token_total

_RETENTION_SECONDS = 30 * 86400.0
_RANGE_WINDOWS: dict[str, float | None] = {"24h": 86400.0, "7d": 7 * 86400.0, "30d": 30 * 86400.0, "all": None}
_DEFAULT_TITLES = {
    "chat_dynamics": "群间核心",
    "dynamics_memory": "群间记忆",
    "dynamics_world": "群间世界",
    "visual_media": "视觉工坊",
    "steam_monitor": "Steam 监控",
    "core": "群间核心",
}


class TokenUsageStore:
    """Stores per-call LLM/Rerank/Embed token usage inside `chat_dynamics.db` (WAL SQLite)."""

    def __init__(self, store_or_path: SQLiteStore | str | Path) -> None:
        if isinstance(store_or_path, SQLiteStore):
            self._store, self._owns_store = store_or_path, False
        else:
            self._store = SQLiteStore(store_or_path, schema_version=1)
            self._store.init()
            self._owns_store = True
        self._writes_since_prune = 0
        self._policy = None
        with self._store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            schema = """
                CREATE TABLE IF NOT EXISTS token_usage_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plugin_id TEXT NOT NULL DEFAULT 'chat_dynamics',
                    call_type TEXT NOT NULL DEFAULT 'chat',
                    provider_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    umo TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    estimated INTEGER NOT NULL DEFAULT 1,
                    ok INTEGER NOT NULL DEFAULT 1,
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_token_created ON token_usage_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_token_plugin ON token_usage_log(plugin_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS usage_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS usage_messages (
                    day TEXT, umo TEXT, digest BLOB, PRIMARY KEY(day,umo,digest)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS usage_cooldown (
                    day TEXT, scope TEXT, admitted REAL, PRIMARY KEY(day,scope)
                ) WITHOUT ROWID;
                """
            for statement in schema.split(";"):
                if statement.strip():
                    conn.execute(statement)
            existing = {row[1] for row in conn.execute("PRAGMA table_info(token_usage_log)")}
            for column, kind in {
                "cached_tokens": "INTEGER", "background": "INTEGER", "estimated_cost": "REAL",
                "locality": "TEXT DEFAULT 'unknown'", "usage_source": "TEXT DEFAULT 'legacy'",
                "reported_total_tokens": "INTEGER", "total_source": "TEXT DEFAULT 'legacy'",
                "usage_scope": "TEXT DEFAULT 'unknown'",
            }.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE token_usage_log ADD COLUMN {column} {kind}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_bg ON token_usage_log(background, created_at, umo)")

    @contextmanager
    def usage_transaction(self, *, write=False):
        with self._store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def bind_usage_policy(self, policy, *, expected=None):
        if expected is None or self._policy is expected:
            self._policy = policy

    def record(self, rec: Any) -> None:
        """Persist one TokenUsageRecord (dataclass or mapping); auto-prunes rows older than 30 days."""
        g = rec.get if isinstance(rec, dict) else lambda k, d=None: getattr(rec, k, d)
        now = float(g("created_at", 0.0) or time.time())
        p_tok, c_tok = max(0, int(g("prompt_tokens", 0) or 0)), max(0, int(g("completion_tokens", 0) or 0))
        raw = g("reported_total_tokens") if g("total_source") in {"derived", "estimated", "reported", "inconsistent"} else g("total_tokens")
        t_tok, reported, source = token_total(p_tok, c_tok, raw, bool(g("estimated", True)))
        if g("total_source") == "inconsistent":
            source = "inconsistent"
        scope = "session" if str(g("umo") or "").strip() else ("public" if g("usage_scope") == "public" else "unknown")
        policy = self._policy
        if policy is not None and g("background") is None:
            # JEV and other host adapters can write directly, outside the SDK gateway.
            record = SimpleNamespace(
                provider_id=g("provider_id", ""), model=g("model", ""), call_type=g("call_type", "chat"),
                prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=t_tok, cached_tokens=g("cached_tokens"),
                total_source=source,
                locality="unknown", estimated_cost=None, background=False,
                usage_source=("estimated" if g("estimated", True) else "reported") if t_tok else "unknown",
            )
            policy.enrich(record)
            original = g

            def g(k, d=None):
                return getattr(record, k, original(k, d))

        with self._store.transaction() as conn:
            self._writes_since_prune += 1
            conn.execute(
                """
                INSERT INTO token_usage_log(
                    plugin_id, call_type, provider_id, model, umo,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, estimated, ok, error, created_at,
                    cached_tokens, background, estimated_cost, locality, usage_source,
                    reported_total_tokens, total_source, usage_scope
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(g("plugin_id", "chat_dynamics") or "chat_dynamics")[:64],
                    str(g("call_type", "chat") or "chat")[:64],
                    str(g("provider_id", "") or ""),
                    str(g("model", "") or ""),
                    str(g("umo", "") or "").strip(),
                    p_tok, c_tok, t_tok,
                    max(0, int(g("latency_ms", 0) or 0)),
                    1 if bool(g("estimated", True)) else 0,
                    1 if bool(g("ok", True)) else 0,
                    str(g("error", "") or "")[:200],
                    now, g("cached_tokens"), g("background"), None if source == "inconsistent" else g("estimated_cost"),
                    g("locality", "unknown"), g("usage_source", "legacy"), reported, source, scope,
                ),
            )
            if self._writes_since_prune >= 50:
                conn.execute("DELETE FROM token_usage_log WHERE created_at < ?", (time.time() - _RETENTION_SECONDS,))
                self._writes_since_prune = 0

    def today_summary(
        self, *, now: float | None = None, plugin_id: str = "", umo: str = ""
    ) -> dict[str, int]:
        dt = datetime.datetime.fromtimestamp(time.time() if now is None else float(now))
        start = datetime.datetime(dt.year, dt.month, dt.day).timestamp()
        clauses, params = ["created_at >= ?", "created_at <= ?"], [start, dt.timestamp()]
        if plugin_id:
            clauses.append("plugin_id = ?")
            params.append(plugin_id.strip())
        if umo:
            clauses.append("umo = ?")
            params.append(umo.strip())
        row = self._store.fetchone(
            f"SELECT COALESCE(SUM(total_tokens), 0) AS tok, COUNT(*) AS cnt FROM token_usage_log WHERE {' AND '.join(clauses)}",
            params,
        )
        return {"today_tokens": int((row or {}).get("tok", 0)), "today_calls": int((row or {}).get("cnt", 0))}

    def query_stats(
        self,
        *,
        range_key: str = "24h",
        plugin_id: str = "",
        umo: str = "",
        plugin_titles: dict[str, str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        # Totals, chart and recent rows must refer to the same database snapshot.
        with self.usage_transaction():
            return self._query_stats(range_key, plugin_id, umo, plugin_titles, time.time() if now is None else float(now))

    def _query_stats(self, range_key, plugin_id, umo, plugin_titles, cur):
        rk = range_key if range_key in _RANGE_WINDOWS else "24h"
        clauses, params = ["created_at <= ?"], [cur]
        if (window := _RANGE_WINDOWS[rk]) is not None:
            clauses.append("created_at >= ?")
            params.append(cur - window)
        if plugin_id:
            clauses.append("plugin_id = ?")
            params.append(plugin_id.strip())
        if umo:
            clauses.append("umo = ?")
            params.append(umo.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        today = self.today_summary(now=cur, plugin_id=plugin_id, umo=umo)
        titles = {**_DEFAULT_TITLES, **(plugin_titles or {})}

        sum_row = self._store.fetchone(
            f"""
            SELECT
                COALESCE(SUM(prompt_tokens), 0) AS p,
                COALESCE(SUM(completion_tokens), 0) AS c,
                COALESCE(SUM(total_tokens), 0) AS t,
                COUNT(*) AS cnt,
                COUNT(CASE WHEN total_source='inconsistent' THEN 1 END) AS inconsistent,
                COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS errs,
                COALESCE(AVG(latency_ms), 0.0) AS avg_lat,
                COALESCE(SUM(CASE WHEN estimated != 0 THEN 1 ELSE 0 END), 0) AS est
            FROM token_usage_log {where}
            """,
            params,
        ) or {}
        tot_p = int(sum_row.get("p") or 0)
        tot_c = int(sum_row.get("c") or 0)
        tot_t = int(sum_row.get("t") or 0)
        tot_calls = int(sum_row.get("cnt") or 0)

        plug_rows = self._store.fetchall(
            f"""
            SELECT COALESCE(NULLIF(plugin_id, ''), 'chat_dynamics') AS pid,
                   COUNT(*) AS calls, COALESCE(SUM(prompt_tokens), 0) AS pt,
                   COALESCE(SUM(completion_tokens), 0) AS ct, COALESCE(SUM(total_tokens), 0) AS tt
            FROM token_usage_log {where}
            GROUP BY pid ORDER BY tt DESC
            """,
            params,
        )
        by_plugin = [
            {
                "plugin_id": str(r["pid"]),
                "title": titles.get(str(r["pid"]), str(r["pid"])),
                "calls": int(r["calls"]),
                "prompt_tokens": int(r["pt"]),
                "completion_tokens": int(r["ct"]),
                "total_tokens": int(r["tt"]),
                "share_pct": round((int(r["tt"]) / tot_t) * 100.0, 1) if tot_t else 0.0,
            }
            for r in plug_rows
        ]

        model_rows = self._store.fetchall(
            f"""
            SELECT provider_id, model, COALESCE(NULLIF(call_type, ''), 'chat') AS ct_type,
                   COUNT(*) AS calls, COALESCE(SUM(prompt_tokens), 0) AS pt,
                   COALESCE(SUM(completion_tokens), 0) AS ct, COALESCE(SUM(total_tokens), 0) AS tt
            FROM token_usage_log {where}
            GROUP BY provider_id, model, ct_type ORDER BY tt DESC LIMIT 50
            """,
            params,
        )
        by_model = [
            {
                "provider_id": str(r["provider_id"] or ""),
                "model": str(r["model"] or r["provider_id"] or "default"),
                "call_type": str(r["ct_type"]),
                "calls": int(r["calls"]),
                "prompt_tokens": int(r["pt"]),
                "completion_tokens": int(r["ct"]),
                "total_tokens": int(r["tt"]),
            }
            for r in model_rows
        ]

        umo_rows = self._store.fetchall(
            f"""
            SELECT TRIM(COALESCE(umo,'')) AS u, COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tt,
                   CASE WHEN TRIM(COALESCE(umo,''))<>'' THEN 'session'
                        WHEN usage_scope='public' THEN 'public' ELSE 'unknown' END AS scope
            FROM token_usage_log {where}
            GROUP BY u, scope ORDER BY tt DESC
            """,
            params,
        )
        by_umo = [{"umo": str(r["u"]), "scope": r["scope"], "calls": int(r["calls"]), "total_tokens": int(r["tt"])} for r in umo_rows]

        if window is None:
            bucket = "strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime')"
            bucket_args = []
        else:
            # Relative bins use elapsed seconds so clock changes cannot create
            # gaps. The inclusive upper endpoint belongs to the final bin.
            width = 3600 if rk == "24h" else 86400
            bucket = "MIN(?, CAST((created_at - ?) / ? AS INTEGER))"
            bucket_args = [int(window / width) - 1, cur - window, width]
        series_rows = self._store.fetchall(
            f"""
            SELECT {bucket} AS bucket,
                   COALESCE(SUM(prompt_tokens), 0) AS pt,
                   COALESCE(SUM(completion_tokens), 0) AS ct,
                   COALESCE(SUM(total_tokens), 0) AS tt,
                   COUNT(*) AS cnt
            FROM token_usage_log {where}
            GROUP BY bucket
            """,
            [*bucket_args, *params],
        )
        recent_rows = self._store.fetchall(
            f"SELECT * FROM token_usage_log {where} ORDER BY created_at DESC LIMIT 30",
            params,
        )

        return {
            "range": rk,
            "summary": {
                "total_tokens": tot_t, "prompt_tokens": tot_p, "completion_tokens": tot_c,
                "total_calls": tot_calls, "error_calls": int(sum_row.get("errs") or 0),
                "avg_latency_ms": round(float(sum_row.get("avg_lat") or 0.0), 1) if tot_calls else 0.0,
                "today_tokens": today["today_tokens"], "today_calls": today["today_calls"],
                "estimated_calls": int(sum_row.get("est") or 0),
                "inconsistent_total_calls": int(sum_row.get("inconsistent") or 0),
            },
            "by_plugin": by_plugin,
            "by_model": by_model,
            "by_umo": by_umo,
            "series": self._build_series(series_rows, rk, cur),
            "recent": [
                {
                    "id": int(r["id"]), "plugin_id": r["plugin_id"], "call_type": r["call_type"],
                    "provider_id": r["provider_id"], "model": r["model"], "umo": r["umo"],
                    "prompt_tokens": int(r["prompt_tokens"]), "completion_tokens": int(r["completion_tokens"]),
                    "total_tokens": int(r["total_tokens"]), "latency_ms": int(r["latency_ms"]),
                    "estimated": bool(r["estimated"]), "ok": bool(r["ok"]), "error": r["error"],
                    "created_at": float(r["created_at"]), "cached_tokens": r["cached_tokens"],
                    "background": None if r["background"] is None else bool(r["background"]),
                    "locality": r["locality"], "estimated_cost": r["estimated_cost"], "usage_source": r["usage_source"],
                    "reported_total_tokens": r["reported_total_tokens"], "total_source": r["total_source"],
                    "usage_scope": "session" if r["umo"] else r["usage_scope"],
                }
                for r in recent_rows
            ],
        }

    @staticmethod
    def _build_series(rows: list[dict[str, Any]], rk: str, now: float) -> list[dict[str, Any]]:
        def point(row, key, label):
            return {
                "bucket": key, "label": label, "prompt_tokens": int(row.get("pt") or 0),
                "completion_tokens": int(row.get("ct") or 0), "total_tokens": int(row.get("tt") or 0),
                "calls": int(row.get("cnt") or 0),
            }

        grouped = {row["bucket"]: row for row in rows}
        window = _RANGE_WINDOWS[rk]
        if window is None:
            # Rows past the rolling retention cutoff can still exist until the
            # next pruning batch. Include them without filling unbounded gaps.
            today = datetime.date.fromtimestamp(now)
            days = {(today - datetime.timedelta(days=i)).isoformat() for i in range(30)}
            days.update(key for key in grouped if key)
            result = [point(grouped.get(k, {}), k, k[5:]) for k in sorted(days)]
            if None in grouped:
                result.insert(0, point(grouped[None], "unknown", "时间未知"))
            return result
        width = 3600 if rk == "24h" else 86400
        result = []
        for i in range(int(window / width)):
            start = now - window + i * width
            dt = datetime.datetime.fromtimestamp(start).astimezone()
            label = dt.strftime("%H:%M" if rk == "24h" else "%m-%d")
            result.append(point(grouped.get(i, {}), dt.isoformat(timespec="seconds"), label))
        return result

    def reset(self) -> int:
        with self._store.transaction() as conn:
            conn.execute("DELETE FROM usage_messages")
            conn.execute("DELETE FROM usage_cooldown")
            return int(conn.execute("DELETE FROM token_usage_log").rowcount or 0)

    def close(self) -> None:
        if self._owns_store:
            self._store.close()
