"""Per-room and per-persona activity, independent of short diagnostic logs.

Only counts survive the short deduplication window. Epoch buckets can be
projected into a new local timezone without changing stored observations.
"""
from __future__ import annotations

import hashlib
import math
import re
import secrets
import sqlite3
import time
from typing import Any

MONTH = 30 * 86400
DEDUPE = 86400
_SALT = secrets.token_bytes(32)
_ROOM = re.compile(r"(?:group|[^:\s]+:group(?:message)?):[^:\s]+(?::[^:\s]+)*", re.I)


def is_room(umo: str) -> bool:
    return bool(_ROOM.fullmatch(umo)) and not {"private", "friendmessage", "privatemessage"}.intersection(umo.lower().split(":"))


def install(conn: sqlite3.Connection) -> None:
    """Idempotent, additive migration for v6 databases, including their surviving log tail."""
    existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_activity'").fetchone()
    conn.execute("""CREATE TABLE IF NOT EXISTS room_activity (
        umo TEXT NOT NULL, persona TEXT NOT NULL, bucket INTEGER NOT NULL, messages INTEGER NOT NULL,
        PRIMARY KEY (umo, persona, bucket)) WITHOUT ROWID""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_age ON room_activity(bucket)")
    conn.execute("""CREATE TABLE IF NOT EXISTS room_activity_seen (
        umo TEXT NOT NULL, persona TEXT NOT NULL, digest BLOB NOT NULL, seen_at REAL NOT NULL,
        PRIMARY KEY (umo,persona,digest)) WITHOUT ROWID""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_seen_age ON room_activity_seen(seen_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_recent ON room_activity_seen(umo,persona,seen_at)")
    if existing:
        return
    now = time.time()
    # Legacy decisions lack persona and human/bot provenance. Only use those
    # with a known group and a current binding, as a short cold-start estimate.
    for row in conn.execute("""
            SELECT d.umo,d.msg_id,d.created_at,s.persona_id FROM decision_log d
            JOIN sessions s ON s.umo=d.umo WHERE s.group_id<>'' AND d.user_id NOT IN ('','bot','system')
              AND d.backend NOT IN ('delivery','reply_gate') AND d.msg_id<>''
              AND d.created_at BETWEEN ? AND ? ORDER BY d.created_at""", (now-DEDUPE, now)):
        observe(conn, row["umo"], row["persona_id"], row["msg_id"], row["created_at"])
    conn.execute("UPDATE autonomy_group_profile SET updated_at=0")


def observe(conn: sqlite3.Connection, umo: str, persona: str, message: str, ts: float) -> bool:
    if not message or not is_room(umo) or not math.isfinite(ts) or ts <= 0:
        return False
    digest = hashlib.blake2s(message.encode("utf8"), digest_size=16).digest()
    if not conn.execute(
        """INSERT INTO room_activity_seen(umo,persona,digest,seen_at) VALUES(?,?,?,?)
           ON CONFLICT(umo,persona,digest) DO UPDATE SET seen_at=excluded.seen_at
           WHERE room_activity_seen.seen_at <= excluded.seen_at - ?""",
        (umo, persona, digest, ts, DEDUPE),
    ).rowcount:
        return False
    # A one-minute bucket preserves non-whole-hour timezones and the 15m busy check.
    bucket = int(ts // 60) * 60
    conn.execute("""INSERT INTO room_activity(umo,persona,bucket,messages) VALUES(?,?,?,1)
        ON CONFLICT(umo,persona,bucket) DO UPDATE SET messages=messages+1""", (umo, persona, bucket))
    conn.execute("DELETE FROM room_activity_seen WHERE seen_at<?", (ts-DEDUPE,))
    conn.execute("DELETE FROM room_activity WHERE bucket<?", (bucket-MONTH,))
    return True


def note_input(scheduler: Any, session: Any, uid: str, mid: str, now: float) -> None:
    if (session.is_private or not session.group_id or uid in ("", "bot", "system", session.bot_id)
            or uid in (scheduler.runtime_tuning.get("peer_bot_ids") or ())):
        return
    with scheduler.store.transaction() as conn:
        if not observe(conn, session.umo, session.persona_id, mid, min(now, time.time() + 60)):
            return
    # Keep identities process-local, unlinkable across rooms and reboots. No
    # history backfill from potentially unrelated adapters or private messages.
    seen = getattr(scheduler, "_speaker_activity", None)
    if seen is None:
        seen = scheduler._speaker_activity = {}
    scope = (session.umo, session.persona_id)
    if len(seen) > 320:
        seen.pop(next(iter(seen)))
    room = seen.setdefault(scope, {})
    member = hashlib.blake2s(f"{scope}:{uid}".encode(), key=_SALT, digest_size=12).digest()
    room[member] = max(now, room.get(member, 0))
    if len(room) > 512:
        seen[scope] = dict(sorted(room.items(), key=lambda pair: -pair[1])[:256])


def speakers(scheduler: Any, umo: str, persona: str, now: float) -> int:
    if not is_room(umo):
        return 0
    room = getattr(scheduler, "_speaker_activity", {}).get((umo, persona), {})
    return sum(1 for stamp in room.copy().values() if 0 <= now - stamp < 3600)


def active_persona(scheduler: Any, umo: str) -> str:
    live = getattr(scheduler, "_sessions", {}).get(umo)
    if live is not None:
        return str(getattr(live, "persona_id", "") or "")
    return str((scheduler.store.get_session(umo) or {}).get("persona_id") or "")


def hourly_rows(store: Any, umo: str, persona: str, now: float) -> list[dict]:
    return store.fetchall(
        "SELECT bucket,messages FROM room_activity WHERE umo=? AND persona=? AND bucket BETWEEN ? AND ?",
        (umo, persona, int((now-MONTH)//60)*60, now),
    )


def recent(store: Any, umo: str, persona: str, now: float) -> int:
    # Exact event times, with independent retention even when a hot room rotates the diagnostics.
    return int(store.fetchone(
        "SELECT count(*) n FROM room_activity_seen WHERE umo=? AND persona=? AND seen_at BETWEEN ? AND ?",
        (umo, persona, now - 900, now),
    )["n"])


def erase(conn: sqlite3.Connection, umo: str) -> None:
    conn.execute("DELETE FROM room_activity WHERE umo=?", (umo,))
    conn.execute("DELETE FROM room_activity_seen WHERE umo=?", (umo,))
    conn.execute("DELETE FROM autonomy_group_profile WHERE umo=?", (umo,))
