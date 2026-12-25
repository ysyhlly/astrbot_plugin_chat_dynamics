"""WAL-mode SQLite store for Core sessions, slot selections, config, and decisions."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..defaults import DEFAULT_DECISION_LOG_MAX
from ..sdk import SQLiteStore
from . import group_activity, participation_archive
from .autonomy_schema import AUTONOMY_PROFILE_SCHEMA_SQL, AUTONOMY_SCHEMA_SQL
from .graph_schema import ensure_schema

ALLOWED_DECISION_LABELS: tuple[str, ...] = (
    "should_have_replied",
    "wrong_target",
    "should_not_reply",
    "good_reply",
    "good_silence",
)
DEFAULT_SNAPSHOT_TTL_SECONDS = 14 * 86400
DEFAULT_SNAPSHOT_MAX_ROWS = 2000


def _inbound_scope(umo: str) -> bytes:
    return hashlib.blake2s(umo.encode("utf-8"), digest_size=16).digest()


class CoreSessionStore(SQLiteStore):
    """Lightweight WAL SQLite store for UMO session metadata and Core runtime state."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_decision_rows: int = DEFAULT_DECISION_LOG_MAX,
        max_audit_rows: int = 500,
        max_snapshot_rows: int = DEFAULT_SNAPSHOT_MAX_ROWS,
        snapshot_ttl_seconds: float = DEFAULT_SNAPSHOT_TTL_SECONDS,
    ) -> None:
        super().__init__(db_path, schema_version=6)
        self._max_decision_rows = max(50, int(max_decision_rows))
        self._max_audit_rows = max(50, int(max_audit_rows))
        self._max_snapshot_rows = max(50, int(max_snapshot_rows))
        self._snapshot_ttl_seconds = max(3600.0, float(snapshot_ttl_seconds))
        self._kv_versions: dict[str, int] = {}

    def init(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            super().init()
            try:
                with self.transaction() as conn:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    participation_archive.install(conn)
                    group_activity.install(conn)
                    conn.execute("""CREATE TABLE IF NOT EXISTS inbound_seen (
                        scope BLOB NOT NULL, digest BLOB NOT NULL, seen_at REAL NOT NULL,
                        PRIMARY KEY (scope, digest)) WITHOUT ROWID""")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_inbound_seen_age ON inbound_seen(seen_at)")
                    conn.execute("DELETE FROM inbound_seen WHERE seen_at <= ?", (time.time() - group_activity.DEDUPE,))
            except BaseException:
                self.close()
                raise

    def _apply_schema(self, conn: sqlite3.Connection, current_version: int) -> None:
        if current_version < 1:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    umo TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT NOT NULL DEFAULT '',
                    vibe_mode TEXT NOT NULL DEFAULT 'chill_fade',
                    cooldown_until REAL NOT NULL DEFAULT 0.0,
                    last_activity REAL NOT NULL DEFAULT 0.0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    reply_count INTEGER NOT NULL DEFAULT 0,
                    state_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_activity ON sessions(last_activity DESC);

                CREATE TABLE IF NOT EXISTS slot_selections (
                    slot_id TEXT PRIMARY KEY,
                    active_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS core_kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS decision_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    umo TEXT NOT NULL,
                    msg_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    should_reply INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_decision_log_umo ON decision_log(umo, created_at DESC);
                """
            )
        if current_version < 2:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS admin_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL DEFAULT 'admin',
                    domain TEXT NOT NULL DEFAULT 'core',
                    action TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_created ON admin_audit_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_domain ON admin_audit_log(domain, created_at DESC);
                """
            )
        if current_version < 3:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS decision_snapshots (
                    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    umo TEXT NOT NULL,
                    msg_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    trigger_text TEXT NOT NULL DEFAULT '',
                    reply_to_id TEXT NOT NULL DEFAULT '',
                    reply_to_sender_id TEXT NOT NULL DEFAULT '',
                    reply_to_sender_name TEXT NOT NULL DEFAULT '',
                    reply_to_text TEXT NOT NULL DEFAULT '',
                    explicit_mention INTEGER NOT NULL DEFAULT 0,
                    explicit_reply_to_bot INTEGER NOT NULL DEFAULT 0,
                    mentioned_ids_json TEXT NOT NULL DEFAULT '[]',
                    history_window_json TEXT NOT NULL DEFAULT '[]',
                    vibe_mode TEXT NOT NULL DEFAULT 'chill_fade',
                    mpm REAL NOT NULL DEFAULT 0.0,
                    plugin_decision_blocks_json TEXT NOT NULL DEFAULT '{}',
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    action TEXT NOT NULL DEFAULT 'ignore',
                    label TEXT NOT NULL DEFAULT '',
                    label_note TEXT NOT NULL DEFAULT '',
                    labeled_at REAL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_umo ON decision_snapshots(umo, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_action ON decision_snapshots(action, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_snapshots_label ON decision_snapshots(label, created_at DESC);
                """
            )
        if current_version < 4:
            conn.executescript(AUTONOMY_SCHEMA_SQL)
        if current_version < 5:
            conn.executescript(AUTONOMY_PROFILE_SCHEMA_SQL)
        if current_version < 6:
            ensure_schema(conn)

    def claim_inbound(self, umo: str, message_id: str) -> bool:
        """Reserve a platform ID across reconnects before any turn side effects. Never store the text or member."""
        now = time.time()
        scope = _inbound_scope(umo)
        digest = hashlib.blake2s(message_id.encode("utf-8"), key=scope, digest_size=16).digest()
        with self.transaction() as conn:
            conn.execute("DELETE FROM inbound_seen WHERE seen_at <= ?", (now - group_activity.DEDUPE,))
            return bool(conn.execute(
                "INSERT INTO inbound_seen(scope, digest, seen_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (scope, digest, now),
            ).rowcount)

    def upsert_session(
        self,
        umo: str,
        *,
        group_id: str,
        persona_id: str,
        vibe_mode: str,
        cooldown_until: float,
        last_activity: float,
        turn_count: int,
        reply_count: int,
        state: dict[str, Any] | None = None,
    ) -> None:
        self.execute(
            """
            INSERT INTO sessions(
                umo, group_id, persona_id, vibe_mode, cooldown_until,
                last_activity, turn_count, reply_count, state_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(umo) DO UPDATE SET
                group_id = excluded.group_id,
                persona_id = excluded.persona_id,
                vibe_mode = excluded.vibe_mode,
                cooldown_until = excluded.cooldown_until,
                last_activity = excluded.last_activity,
                turn_count = excluded.turn_count,
                reply_count = excluded.reply_count,
                state_json = excluded.state_json
            """,
            (
                umo,
                group_id,
                persona_id,
                vibe_mode,
                float(cooldown_until),
                float(last_activity),
                int(turn_count),
                int(reply_count),
                self.dumps_json(state or {}),
            ),
        )

    def get_session(self, umo: str) -> dict[str, Any] | None:
        row = self.fetchone("SELECT * FROM sessions WHERE umo = ?", (umo,))
        if row is None:
            return None
        row["state"] = self.loads_json(row.pop("state_json", "{}"), {})
        return row

    def list_sessions(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        page = self.paginate("sessions", order_by="last_activity DESC", limit=limit, offset=offset)
        for item in page["items"]:
            item["state"] = self.loads_json(item.pop("state_json", "{}"), {})
        return page

    def delete_session(self, umo: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE umo = ?", (umo,))
            conn.execute("DELETE FROM inbound_seen WHERE scope = ?", (_inbound_scope(umo),))
            conn.execute("DELETE FROM decision_log WHERE umo = ?", (umo,))
            conn.execute("DELETE FROM decision_snapshots WHERE umo = ?", (umo,))
            conn.execute("DELETE FROM graph_reviews WHERE umo = ?", (umo,))
            participation_archive.erase(conn, umo)
            group_activity.erase(conn, umo)
            conn.execute("DELETE FROM core_kv WHERE key=?", (f"outreach_hour:{umo}",))

    def save_slot_selection(self, slot_id: str, active: str | list[str]) -> None:
        self.execute(
            "INSERT OR REPLACE INTO slot_selections(slot_id, active_json, updated_at) VALUES (?, ?, ?)",
            (slot_id, self.dumps_json(active), time.time()),
        )

    def load_slot_selections(self) -> dict[str, str | list[str]]:
        rows = self.fetchall("SELECT slot_id, active_json FROM slot_selections")
        out: dict[str, str | list[str]] = {}
        for row in rows:
            val = self.loads_json(row["active_json"])
            if isinstance(val, str) or (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                out[str(row["slot_id"])] = val
        return out

    def save_config_override(self, config_dict: dict[str, Any]) -> None:
        self.execute(
            "INSERT OR REPLACE INTO core_kv(key, value_json, updated_at) VALUES ('config_override', ?, ?)",
            (self.dumps_json(config_dict), time.time()),
        )

    def load_config_override(self) -> dict[str, Any]:
        val = self.get_kv("config_override", {})
        return val if isinstance(val, dict) else {}

    def set_kv(self, key: str, value: Any) -> None:
        k = str(key)
        self.execute(
            "INSERT OR REPLACE INTO core_kv(key, value_json, updated_at) VALUES (?, ?, ?)",
            (k, self.dumps_json(value), time.time()),
        )
        self._kv_versions[k] = self._kv_versions.get(k, 0) + 1

    def kv_version(self, key: str) -> int:
        return self._kv_versions.get(str(key), 0)

    def get_kv(self, key: str, default: Any = None) -> Any:
        row = self.fetchone("SELECT value_json FROM core_kv WHERE key = ?", (str(key),))
        if row is None:
            return default
        return self.loads_json(row["value_json"], default)

    def record_decision(
        self,
        *,
        umo: str,
        msg_id: str,
        user_id: str,
        should_reply: bool,
        action: str,
        reason: str,
        backend: str,
        confidence: float,
        created_at: float | None = None,
        track_activity: bool = True,
    ) -> None:
        ts = time.time() if created_at is None else float(created_at)
        with self.transaction() as conn:
            # Compatibility for decision-only integrations. The scheduler records
            # human messages at ingress so merged fragments and retries count once.
            if track_activity and backend not in ("delivery", "reply_gate") and user_id not in ("", "bot", "system"):
                bound = conn.execute("SELECT persona_id FROM sessions WHERE umo=?", (umo,)).fetchone()
                group_activity.observe(conn, umo, bound[0] if bound else "", msg_id, ts)
            conn.execute(
                """
                INSERT INTO decision_log(
                    umo, msg_id, user_id, should_reply, action, reason, backend, confidence, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (umo, msg_id, user_id, int(bool(should_reply)), action, reason, backend, float(confidence), ts),
            )
            conn.execute(
                """
                DELETE FROM decision_log
                WHERE id NOT IN (
                    SELECT id FROM decision_log ORDER BY id DESC LIMIT ?
                )
                """,
                (self._max_decision_rows,),
            )

    def recent_decisions(self, *, umo: str = "", action: str = "", limit: int = 30) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(umo)
        if action:
            clauses.append("action = ?")
            params.append(action)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(
            f"SELECT * FROM decision_log {where} ORDER BY id DESC LIMIT ?",
            (*params, lim),
        )
        for row in rows:
            row["should_reply"] = bool(row["should_reply"])
        return rows

    def record_audit(
        self,
        *,
        actor: str = "admin",
        domain: str = "core",
        action: str,
        detail: Any = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if created_at is None else float(created_at)
        clean_actor = str(actor or "admin").strip()[:64] or "admin"
        clean_domain = str(domain or "core").strip()[:32] or "core"
        clean_action = str(action or "").strip()[:120]
        if not clean_action:
            raise ValueError("'action' 不能为空。")
        detail_obj = detail if detail is not None else {}
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO admin_audit_log(actor, domain, action, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean_actor, clean_domain, clean_action, self.dumps_json(detail_obj), ts),
            )
            row_id = int(cur.lastrowid or 0)
            conn.execute(
                """
                DELETE FROM admin_audit_log
                WHERE id NOT IN (
                    SELECT id FROM admin_audit_log ORDER BY id DESC LIMIT ?
                )
                """,
                (self._max_audit_rows,),
            )
        return {
            "id": row_id,
            "actor": clean_actor,
            "domain": clean_domain,
            "action": clean_action,
            "detail": detail_obj,
            "created_at": ts,
        }

    def list_audit(self, *, domain: str = "", limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        if domain:
            rows = self.fetchall(
                "SELECT * FROM admin_audit_log WHERE domain = ? ORDER BY id DESC LIMIT ?",
                (str(domain).strip(), lim),
            )
        else:
            rows = self.fetchall(
                "SELECT * FROM admin_audit_log ORDER BY id DESC LIMIT ?",
                (lim,),
            )
        for row in rows:
            row["detail"] = self.loads_json(row.pop("detail_json", "{}"), {})
        return rows

    def _hydrate_snapshot_row(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["explicit_mention"] = bool(out.get("explicit_mention"))
        out["explicit_reply_to_bot"] = bool(out.get("explicit_reply_to_bot"))
        out["mentioned_ids"] = self.loads_json(out.pop("mentioned_ids_json", "[]"), [])
        out["history_window"] = self.loads_json(out.pop("history_window_json", "[]"), [])
        out["plugin_decision_blocks"] = self.loads_json(out.pop("plugin_decision_blocks_json", "{}"), {})
        out["decision_json"] = self.loads_json(out.get("decision_json", "{}"), {})
        return out

    def record_decision_snapshot(
        self,
        *,
        umo: str,
        msg_id: str,
        user_id: str,
        sender_name: str,
        trigger_text: str,
        reply_to_id: str = "",
        reply_to_sender_id: str = "",
        reply_to_sender_name: str = "",
        reply_to_text: str = "",
        explicit_mention: bool = False,
        explicit_reply_to_bot: bool = False,
        mentioned_ids: list[str] | None = None,
        history_window: list[dict[str, Any]] | None = None,
        vibe_mode: str = "chill_fade",
        mpm: float = 0.0,
        plugin_decision_blocks: dict[str, Any] | None = None,
        decision_json: dict[str, Any] | None = None,
        action: str = "ignore",
        created_at: float | None = None,
    ) -> int:
        ts = time.time() if created_at is None else float(created_at)
        cutoff = ts - self._snapshot_ttl_seconds
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO decision_snapshots(
                    umo, msg_id, user_id, sender_name, trigger_text,
                    reply_to_id, reply_to_sender_id, reply_to_sender_name, reply_to_text,
                    explicit_mention, explicit_reply_to_bot, mentioned_ids_json,
                    history_window_json, vibe_mode, mpm, plugin_decision_blocks_json,
                    decision_json, action, label, label_note, labeled_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', NULL, ?)
                """,
                (
                    str(umo),
                    str(msg_id or ""),
                    str(user_id or ""),
                    str(sender_name or ""),
                    str(trigger_text or "")[:1200],
                    str(reply_to_id or ""),
                    str(reply_to_sender_id or ""),
                    str(reply_to_sender_name or ""),
                    str(reply_to_text or "")[:600],
                    int(bool(explicit_mention)),
                    int(bool(explicit_reply_to_bot)),
                    self.dumps_json(list(mentioned_ids or ())),
                    self.dumps_json(list(history_window or ())[-12:]),
                    str(vibe_mode or "chill_fade"),
                    float(mpm or 0.0),
                    self.dumps_json(plugin_decision_blocks or {}),
                    self.dumps_json(decision_json or {}),
                    str(action or "ignore"),
                    ts,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            conn.execute("DELETE FROM decision_snapshots WHERE created_at < ?", (cutoff,))
            conn.execute(
                """
                DELETE FROM decision_snapshots
                WHERE decision_id NOT IN (
                    SELECT decision_id FROM decision_snapshots ORDER BY decision_id DESC LIMIT ?
                )
                """,
                (self._max_snapshot_rows,),
            )
            if row_id % 50 == 0:
                conn.execute("DELETE FROM graph_reviews WHERE topic='' AND decision_id NOT IN (SELECT decision_id FROM decision_snapshots)")
        return row_id

    def update_decision_snapshot_action(
        self, decision_id: int, *, action: str, decision_json: dict[str, Any] | None = None
    ) -> bool:
        if decision_id <= 0:
            return False
        if decision_json is not None:
            with self.transaction() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT decision_json FROM decision_snapshots WHERE decision_id=?", (decision_id,)).fetchone()
                previous = self.loads_json(row[0], {}) if row else {}
                updated = dict(decision_json)
                for key in ("routing", "graph"):
                    if key in previous:
                        updated[key] = previous[key]
                cur = conn.execute("UPDATE decision_snapshots SET action=?, decision_json=? WHERE decision_id=?",
                                   (str(action), self.dumps_json(updated), int(decision_id)))
        else:
            cur = self.execute(
                "UPDATE decision_snapshots SET action = ? WHERE decision_id = ?",
                (str(action), int(decision_id)),
            )
        return bool(cur.rowcount)

    def get_decision_snapshot(self, decision_id: int) -> dict[str, Any] | None:
        row = self.fetchone("SELECT * FROM decision_snapshots WHERE decision_id = ?", (int(decision_id),))
        return self._hydrate_snapshot_row(row) if row is not None else None

    def list_decision_snapshots(
        self,
        *,
        umo: str = "",
        action: str = "",
        label: str = "",
        labeled_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 2000))
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(str(umo).strip())
        if action:
            clauses.append("action = ?")
            params.append(str(action).strip())
        clean_label = str(label or "").strip()
        if clean_label == "unlabeled":
            clauses.append("label = ''")
        elif clean_label:
            clauses.append("label = ?")
            params.append(clean_label)
        elif labeled_only:
            clauses.append("label != ''")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(
            f"SELECT * FROM decision_snapshots {where} ORDER BY decision_id DESC LIMIT ?",
            (*params, lim),
        )
        return [self._hydrate_snapshot_row(r) for r in rows]

    def count_decision_snapshot_labels(self, *, umo: str = "", action: str = "") -> dict[str, int]:
        clauses: list[str] = []
        params: list[Any] = []
        if umo:
            clauses.append("umo = ?")
            params.append(str(umo).strip())
        if action:
            clauses.append("action = ?")
            params.append(str(action).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetchall(
            f"SELECT label, COUNT(*) AS c FROM decision_snapshots {where} GROUP BY label",
            tuple(params),
        )
        counts = {lbl: 0 for lbl in ALLOWED_DECISION_LABELS}
        counts["unlabeled"] = 0
        for row in rows:
            lbl = str(row.get("label") or "")
            cnt = int(row.get("c") or 0)
            if lbl in counts:
                counts[lbl] = cnt
            elif not lbl:
                counts["unlabeled"] = cnt
        return counts

    def label_decision_snapshot(
        self, decision_id: int, *, label: str, label_note: str = ""
    ) -> dict[str, Any] | None:
        clean_label = str(label or "").strip()
        if clean_label and clean_label not in ALLOWED_DECISION_LABELS:
            raise ValueError(f"Unsupported label '{clean_label}'. Expected one of {ALLOWED_DECISION_LABELS} or ''.")
        clean_note = str(label_note or "").strip()[:500]
        labeled_at = time.time() if clean_label else None
        cur = self.execute(
            "UPDATE decision_snapshots SET label = ?, label_note = ?, labeled_at = ? WHERE decision_id = ?",
            (clean_label, clean_note, labeled_at, int(decision_id)),
        )
        if not cur.rowcount:
            return None
        return self.get_decision_snapshot(int(decision_id))
