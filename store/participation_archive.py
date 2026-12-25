"""Durable human participation labels. Only the local index needs scope and decision keys."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..sdk import SQLiteStore


# Use only SQLite built-ins so the triggers work on every writer connection.
# Accept group:<room> and <platform>:Group[Message]:<room>, including subchannels.
_GROUP = """
    typeof(umo) = 'text' AND instr(umo, char(0)) = 0
    AND umo NOT GLOB ('*[' || char(9,10,11,12,13,32,133,160,5760,8192,8193,8194,
        8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288) || ']*')
    AND instr(umo, ':') > 1 AND instr(umo, '::') = 0 AND substr(umo, -1) <> ':'
    AND (lower(umo) GLOB 'group:*'
         OR lower(substr(umo, instr(umo, ':') + 1)) GLOB 'group:*'
         OR lower(substr(umo, instr(umo, ':') + 1)) GLOB 'groupmessage:*')
    AND instr(':' || lower(umo) || ':', ':friendmessage:') = 0
    AND instr(':' || lower(umo) || ':', ':privatemessage:') = 0
    AND instr(':' || lower(umo) || ':', ':private:') = 0
"""
_ACTIONS = "('reply','acknowledge','clarify','close','wait','ignore','ambient_self_skip','unknown')"


def install(conn: sqlite3.Connection) -> None:
    """Called under the store write lock. The caller owns commit and rollback."""
    from .session_store import ALLOWED_DECISION_LABELS

    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    # The last trigger doubles as the migration marker. Never replay old rows on restart.
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='participation_update_v1'"
    ).fetchone():
        return
    labels = "(" + ",".join("'" + name.replace("'", "''") + "'" for name in ALLOWED_DECISION_LABELS) + ")"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS participation_archive (
            decision_id INTEGER PRIMARY KEY,
            umo TEXT NOT NULL CHECK ({_GROUP}),
            label TEXT NOT NULL CHECK (label IN {labels}),
            action TEXT NOT NULL CHECK (action IN {_ACTIONS}),
            explicit_mention INTEGER NOT NULL CHECK (explicit_mention IN (0,1)),
            explicit_reply_to_bot INTEGER NOT NULL CHECK (explicit_reply_to_bot IN (0,1)),
            has_quote INTEGER NOT NULL CHECK (has_quote IN (0,1))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS participation_scope ON participation_archive(umo, decision_id)")
    project = f"""
        INSERT INTO participation_archive
            (decision_id, umo, label, action, explicit_mention, explicit_reply_to_bot, has_quote)
        SELECT decision_id, umo, label, CASE WHEN action IN {_ACTIONS} THEN action ELSE 'unknown' END,
               explicit_mention = 1, explicit_reply_to_bot = 1, reply_to_id <> ''
        FROM decision_snapshots WHERE label IN {labels} AND ({_GROUP})
    """
    conn.execute(project + " ON CONFLICT(decision_id) DO NOTHING")
    conn.execute(f"""
        CREATE TRIGGER IF NOT EXISTS participation_insert_v1 AFTER INSERT ON decision_snapshots
        WHEN NEW.label <> ''
        BEGIN
            {project} AND decision_id = NEW.decision_id;
        END
    """)
    # Rotation only deletes snapshots. Never copy from OLD on deletion or restore a cleared label.
    conn.execute(f"""
        CREATE TRIGGER participation_update_v1
        AFTER UPDATE OF label, action, umo, explicit_mention, explicit_reply_to_bot, reply_to_id
        ON decision_snapshots WHEN OLD.label <> '' OR NEW.label <> ''
        BEGIN
            DELETE FROM participation_archive WHERE decision_id = OLD.decision_id;
            {project} AND decision_id = NEW.decision_id;
        END
    """)


def erase(conn: sqlite3.Connection, umo: str) -> None:
    """Erase the local samples in the same transaction as explicit session deletion."""
    conn.execute("DELETE FROM participation_archive WHERE umo = ?", (umo,))


def read_archive(
    store: SQLiteStore, umo: str, *, action: str = "", label: str = "", limit: int | None = None
) -> dict[str, Any]:
    """Return exact-room totals, plus a bounded anonymous projection for export only."""
    from .session_store import ALLOWED_DECISION_LABELS

    counts = dict.fromkeys(ALLOWED_DECISION_LABELS, 0)
    result: dict[str, Any] = {"format": "participation-v1", "label_counts": counts, "total": 0}
    if limit is not None:
        result["items"] = []
    if not umo or label == "unlabeled":
        return result
    where = " WHERE umo = ?"
    params = [umo]
    for key, value in (("action", action), ("label", label)):
        if value:
            where += f" AND {key} = ?"
            params.append(value)
    rows = store.fetchall(
        "SELECT label, count(*) AS n FROM participation_archive" + where + " GROUP BY label", tuple(params)
    )
    for row in rows:
        if row["label"] in counts:
            counts[row["label"]] = row["n"]
    result["total"] = sum(counts.values())
    if limit is not None and result["total"]:
        rows = store.fetchall(
            "SELECT label, action, explicit_mention, explicit_reply_to_bot, has_quote FROM participation_archive"
            + where + " ORDER BY decision_id DESC LIMIT ?",
            (*params, limit),
        )
        for row in rows:
            result["items"].append({
                "label": row["label"],
                "action": row["action"],
                "explicit_mention": bool(row["explicit_mention"]),
                "explicit_reply_to_bot": bool(row["explicit_reply_to_bot"]),
                "has_quote": bool(row["has_quote"]),
            })
    return result
