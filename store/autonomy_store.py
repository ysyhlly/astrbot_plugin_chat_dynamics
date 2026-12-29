"""Persistence helpers for Core autonomy cycles, outcomes, quota and runtime state."""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any

logger = logging.getLogger("chat_dynamics.autonomy.store")

_CYCLES_SQL = (
    "SELECT c.*,o.outcome AS observed_outcome,o.detail_json AS observed_detail "
    "FROM autonomy_cycles c LEFT JOIN autonomy_outcomes o ON c.cycle_id=o.cycle_id "
)

_FINISH_FIELDS = (
    "action", "reason", "intent_id", "umo", "draft_text", "llm_calls", "tokens_in", "tokens_out", "latency_ms",
    "finished_at", "state_json", "candidates_json", "decision_json",
)

_NEEDS_ACK = (
    "json_valid(detail_json) AND (json_extract(detail_json,'$.intent_settled')=0 "
    "OR json_extract(detail_json,'$.stop_settled')=0)"
)
_LEGACY_FEEDBACK = (
    "outcome IN ('replied','ignored') AND intent_id<>'' AND json_valid(detail_json) "
    "AND json_extract(detail_json,'$.work_sent')=1 AND json_extract(detail_json,'$.intent_settled')=1 "
    "AND json_extract(detail_json,'$.feedback_settled') IS NULL "
    "AND json_extract(detail_json,'$.signal') IN "
    "('quoted_id','quoted_text','direct_topic','no_activity','no_direct_response') "
    "AND json_type(detail_json,'$.last_activity') IS NULL"
)

# Count actual attempts across restarts, not time since delivery. The service
# can be offline for days before it first sees a receipt.
MAX_RECEIPT_ATTEMPTS = 60


class AutonomyRepository:
    """Thin SQL layer over CoreSessionStore (shares the chat_dynamics.db connection)."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._receipt_indexes_ready = False

    # ---- cycles ---------------------------------------------------------

    def insert_cycle(
        self, *, cycle_id: str, persona_id: str, started_at: float, mode: str, trigger: str = "scheduled",
        state: dict[str, Any] | None = None, candidates: list[Any] | None = None,
    ) -> None:
        self.store.execute(
            "INSERT INTO autonomy_cycles(cycle_id, persona_id, started_at, trigger, mode, state_json, candidates_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cycle_id, persona_id, float(started_at), trigger, mode, self.store.dumps_json(state or {}),
             self.store.dumps_json(candidates or []), float(started_at)),
        )

    def finish_cycle(self, cycle_id: str, **fields: Any) -> None:
        keys = [k for k in fields if k in _FINISH_FIELDS]
        if not keys:
            return
        sets = ", ".join(f"{k} = ?" for k in keys)
        vals: list[Any] = []
        for k in keys:
            v = fields[k]
            if k in ("state_json", "candidates_json", "decision_json") and not isinstance(v, str):
                v = self.store.dumps_json(v)
            vals.append(v)
        vals.append(str(cycle_id))
        self.store.execute(f"UPDATE autonomy_cycles SET {sets} WHERE cycle_id = ?", vals)

    def get_cycle(self, cycle_id: str) -> dict[str, Any] | None:
        row = self.store.fetchone(_CYCLES_SQL + "WHERE c.cycle_id = ?", (str(cycle_id),))
        return self._hydrate(row) if row else None

    def _hydrate(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for col in ("state_json", "candidates_json", "decision_json"):
            out[col[:-5] if col.endswith("_json") else col] = self.store.loads_json(out.pop(col, "{}"), {} if col != "candidates_json" else [])
        if isinstance(out["decision"], dict):
            out["decision"].pop("_pending_receipt", None)
        outcome = out.pop("observed_outcome", None)
        detail = self.store.loads_json(out.pop("observed_detail", None) or "{}", {})
        if outcome:
            legacy = outcome == "replied" and "last_activity" in detail
            out["feedback"] = {
                "outcome": "legacy" if legacy else outcome, "signal": str(detail.get("signal") or ""),
                "delay_seconds": detail.get("delay_seconds"), "receipts": len(detail.get("platform_msg_ids") or []),
            }
            reaction = detail.get("reaction")
            if not legacy and reaction in ("followup", "pushback", "cold", "insufficient"):
                out["feedback"]["reaction"] = reaction
        return out

    def list_cycles(self, persona_id: str = "", *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        lim, off = max(1, min(200, int(limit))), max(0, int(offset))
        where, args = ("WHERE persona_id = ?", [str(persona_id)]) if persona_id else ("", [])
        total = int((self.store.fetchone(f"SELECT COUNT(*) AS cnt FROM autonomy_cycles {where}", args) or {}).get("cnt", 0))
        rows = self.store.fetchall(
            _CYCLES_SQL + f"{where} ORDER BY c.created_at DESC, c.rowid DESC LIMIT ? OFFSET ?",
            [*args, lim, off],
        )
        return {"items": [self._hydrate(r) for r in rows], "total": total, "limit": lim, "offset": off}

    def label_cycle(self, cycle_id: str, label: str, note: str = "") -> dict[str, Any] | None:
        self.store.execute(
            "UPDATE autonomy_cycles SET label = ?, label_note = ? WHERE cycle_id = ?",
            (str(label or "")[:40], str(note or "")[:500], str(cycle_id)),
        )
        return self.get_cycle(cycle_id)

    def export_cycles(self, persona_id: str = "", *, limit: int = 500, mode: str = "") -> list[dict[str, Any]]:
        where = "WHERE 1=1 "
        args: list[Any] = []
        if persona_id:
            where += "AND c.persona_id = ? "
            args.append(str(persona_id))
        if mode in {"shadow", "live"}:
            where += "AND c.mode = ? "
            args.append(mode)
        rows = self.store.fetchall(
            _CYCLES_SQL + where + "ORDER BY c.created_at DESC LIMIT ?", [*args, max(1, min(2000, int(limit)))],
        )
        return [self._hydrate(r) for r in rows]

    def prune_cycles(self, *, retention_days: int = 30, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1, int(retention_days)) * 86400.0
        self.adopt_legacy_receipts(pruning_before=cutoff)
        # Old life deliveries kept the operation only in the short-lived journal. Retain
        # the bounded theme code, never the draft, for late stops and existing vetoes.
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE autonomy_outcomes AS o SET detail_json=json_set(o.detail_json,"
                "'$.life_operation',json_extract(c.decision_json,'$.life_operation'),'$.persona_id',c.persona_id) "
                "FROM autonomy_cycles AS c WHERE c.cycle_id=o.cycle_id AND c.umo=o.umo AND c.mode='live' "
                "AND c.action='speak' AND c.created_at<? AND (o.sent_at>=? OR (o.outcome='negative' AND o.outcome_at>=?)) "
                "AND json_valid(c.decision_json) AND json_valid(o.detail_json) "
                "AND json_type(o.detail_json,'$.life_operation') IS NULL "
                "AND json_extract(c.decision_json,'$.life_operation') IN "
                "('life_cook','life_enjoy','life_water','life_story','life_pause','life_indoors')",
                (cutoff, ts - 30 * 86400, ts - 30 * 86400),
            )
            cur = conn.execute("DELETE FROM autonomy_cycles WHERE created_at < ?", (cutoff,))
        return int(cur.rowcount or 0)

    # ---- quota ----------------------------------------------------------

    def last_send_at(self, umo: str) -> float:
        row = self.store.fetchone("SELECT MAX(last_attempt_at) AS ts FROM autonomy_quota WHERE umo = ?", (umo,))
        return float((row or {}).get("ts") or 0.0)

    def refused_on(self, umo: str, day: str) -> bool:
        return bool(self.store.fetchone(
            "SELECT 1 FROM autonomy_outcomes WHERE umo=? AND outcome='negative' AND json_valid(detail_json) "
            "AND json_extract(detail_json,'$.day')=? LIMIT 1", (umo, day),
        ))

    def quota(self, umo: str, day: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM autonomy_quota WHERE umo = ? AND day = ?", (str(umo), str(day)))
        if row:
            return row
        return {"umo": str(umo), "day": str(day), "sent": 0, "attempts": 0, "ignore_streak": 0, "last_attempt_at": 0.0}

    def bump_quota(self, umo: str, day: str, *, sent: int = 0, attempts: int = 0, now: float,
                   ignore_streak: int | None = None, last_attempt_at: float | None = None) -> dict[str, Any]:
        q = self.quota(umo, day)
        new_sent = int(q.get("sent") or 0) + int(sent)
        new_attempts = int(q.get("attempts") or 0) + int(attempts)
        streak = int(q.get("ignore_streak") or 0) if ignore_streak is None else max(0, int(ignore_streak))
        last = max(float(q.get("last_attempt_at") or 0.0), float(last_attempt_at if last_attempt_at is not None else (now if attempts else 0.0)))
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_quota(umo, day, sent, attempts, ignore_streak, last_attempt_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(umo), str(day), new_sent, new_attempts, streak, last),
        )
        return self.quota(umo, day)

    # ---- group profiles (M2) -------------------------------------------

    def get_group_profile(self, umo: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT profile_json, updated_at FROM autonomy_group_profile WHERE umo = ?", (str(umo),))
        if not row:
            return {"umo": str(umo), "updated_at": 0.0}
        data = self.store.loads_json(row.get("profile_json"), {})
        out = dict(data) if isinstance(data, dict) else {}
        out["umo"] = str(umo)
        out["updated_at"] = float(row.get("updated_at") or 0.0)
        return out

    def save_group_profile(self, umo: str, profile: dict[str, Any], *, now: float) -> None:
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_group_profile(umo, profile_json, updated_at) VALUES (?, ?, ?)",
            (str(umo), self.store.dumps_json(profile), float(now)),
        )

    def list_group_profiles(self) -> list[dict[str, Any]]:
        rows = self.store.fetchall("SELECT umo, profile_json, updated_at FROM autonomy_group_profile ORDER BY updated_at DESC")
        out: list[dict[str, Any]] = []
        for row in rows:
            data = self.store.loads_json(row.get("profile_json"), {})
            item = dict(data) if isinstance(data, dict) else {}
            item["umo"] = str(row.get("umo") or "")
            item["updated_at"] = float(row.get("updated_at") or 0.0)
            out.append(item)
        return out

    # ---- runtime --------------------------------------------------------

    def runtime(self, persona_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM autonomy_runtime WHERE persona_id = ?", (str(persona_id),))
        return row or {"persona_id": str(persona_id), "next_due_at": 0.0, "last_cycle_at": 0.0, "updated_at": 0.0}

    def set_runtime(self, persona_id: str, *, next_due_at: float, last_cycle_at: float = 0.0, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_runtime(persona_id, next_due_at, last_cycle_at, updated_at) VALUES (?, ?, ?, ?)",
            (str(persona_id), float(next_due_at), float(last_cycle_at), ts),
        )

    # ---- outcomes -------------------------------------------------------

    def _restore_local_receipts(self, pruning_before: float | None) -> None:
        rows = self.store.fetchall(
            "SELECT cycle_id,umo,intent_id,persona_id,draft_text,decision_json FROM autonomy_cycles "
            "WHERE mode='live' AND action='speak' AND json_valid(decision_json) "
            "AND json_type(decision_json,'$._pending_receipt')='object' AND (? IS NULL OR created_at<?)",
            (pruning_before, pruning_before),
        )
        for row in rows:
            decision = self.store.loads_json(row["decision_json"], {})
            pending = decision.pop("_pending_receipt")
            decision.pop("local_receipt_missing", None)
            detail = pending.get("detail") or {}
            if (not row["intent_id"] or not row["umo"] or detail.get("persona_id") != row["persona_id"]
                    or not detail.get("day") or not pending.get("sent_at") or not pending.get("end")):
                continue
            try:
                with self.store.transaction() as conn:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    self.record_delivery(
                        row["cycle_id"], row["umo"], row["intent_id"], pending["sent_at"], pending["end"],
                        detail=detail, decision=decision, draft_text=row["draft_text"],
                    )
                    conn.execute(
                        "UPDATE autonomy_cycles SET decision_json=json_remove(decision_json,'$._pending_receipt',"
                        "'$.local_receipt_missing') WHERE cycle_id=?", (row["cycle_id"],),
                    )
                    if decision.get("intent_settled") is True:
                        self.confirm_intent(row["cycle_id"])
            except sqlite3.Error as exc:
                logger.warning("Autonomy receipt recovery deferred for %s: %s", row["cycle_id"], type(exc).__name__)

    def adopt_legacy_receipts(self, *, pruning_before: float | None = None) -> None:
        """Copy only unconfirmed operations out of the short-lived pre-fix cycle journal."""
        if not self._receipt_indexes_ready:
            self.store.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_delivery_id ON autonomy_outcomes(intent_id)")
            self.store.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_awaiting_ack "
                               "ON autonomy_outcomes(sent_at) WHERE " + _NEEDS_ACK)
            self.store.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_unverified_work "
                               "ON autonomy_outcomes(sent_at) WHERE " + _LEGACY_FEEDBACK)
            self.store.execute("CREATE INDEX IF NOT EXISTS idx_autonomy_local_recovery ON autonomy_cycles(intent_id) "
                               "WHERE mode='live' AND action='speak' AND json_valid(decision_json) "
                               "AND json_type(decision_json,'$._pending_receipt')='object'")
            self._receipt_indexes_ready = True
        self._restore_local_receipts(pruning_before)
        # Start from the bounded live journal, never scan all historical outcomes each minute.
        legacy = self.store.fetchall(
            "SELECT c.cycle_id,c.persona_id,json_extract(c.decision_json,'$.intent_settled')=0 AS unmarked,"
            "json_extract(c.decision_json,'$.work_sent')=1 AS work_sent,o.outcome "
            "FROM autonomy_cycles c JOIN autonomy_outcomes o USING(cycle_id) "
            "WHERE c.mode='live' AND c.action='speak' AND c.intent_id<>'' AND (? IS NULL OR c.created_at<?) "
            "AND c.intent_id=o.intent_id AND c.umo=o.umo AND json_valid(c.decision_json) AND json_valid(o.detail_json) "
            "AND ((json_extract(c.decision_json,'$.intent_settled')=0 "
            "AND json_extract(o.detail_json,'$.intent_settled') IS NULL) OR "
            "(json_extract(c.decision_json,'$.work_sent')=1 AND "
            "((o.outcome='negative' AND json_extract(o.detail_json,'$.stop_settled') IS NULL) OR "
            "(o.outcome='pending' AND json_extract(o.detail_json,'$.work_sent') IS NULL))))",
            (pruning_before, pruning_before),
        )
        for row in legacy:
            patch = {"persona_id": row["persona_id"]}
            if row["unmarked"]:
                patch["intent_settled"] = False
            if row["work_sent"]:
                patch["work_sent"] = True
                if row["outcome"] == "negative":
                    patch["stop_settled"] = False
            self.store.execute(
                "UPDATE autonomy_outcomes SET detail_json=json_patch(?,detail_json) WHERE cycle_id=?",
                (self.store.dumps_json(patch), row["cycle_id"]),
            )

    def delivered_intents(self, ids: list[str]) -> set[str]:
        """An outcome is created only after delivery. Its feedback and journal may change later."""
        if not ids:
            return set()
        rows = self.store.fetchall(
            "WITH wanted AS (SELECT value FROM json_each(?)) "
            "SELECT intent_id FROM autonomy_outcomes WHERE intent_id<>'' AND intent_id IN wanted UNION "
            "SELECT intent_id FROM autonomy_cycles WHERE mode='live' AND action='speak' AND json_valid(decision_json) "
            "AND json_type(decision_json,'$._pending_receipt')='object' AND intent_id IN wanted",
            (self.store.dumps_json(ids),),
        )
        return {row["intent_id"] for row in rows}

    def record_delivery(self, cycle_id: str, umo: str, intent_id: str, sent_at: float, window_ends_at: float,
                        *, detail: dict[str, Any], decision: dict[str, Any], draft_text: str) -> None:
        """Persist the receipt, quota and live cycle identity before the first post-send await."""
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM autonomy_outcomes WHERE cycle_id=?", (cycle_id,)).fetchone():
                # Retrying after a lost transaction acknowledgement must not
                # double-charge the room or overwrite an already settled result.
                return
            self.add_outcome(cycle_id, umo, intent_id, sent_at, window_ends_at,
                             detail={**detail, "intent_settled": False, "work_sent": bool(decision.get("work_sent"))})
            conn.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?", (umo,))
            self.bump_quota(umo, detail["day"], sent=1, attempts=1, now=sent_at, last_attempt_at=sent_at)
            self.finish_cycle(cycle_id, action="speak", umo=umo, intent_id=intent_id, draft_text=draft_text,
                              decision_json={**decision, "intent_settled": False}, finished_at=sent_at)

    def unsettled_intents(self) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT cycle_id,intent_id,umo,sent_at,json_extract(detail_json,'$.persona_id') AS persona_id "
            f"FROM autonomy_outcomes WHERE {_NEEDS_ACK} AND json_extract(detail_json,'$.intent_settled')=0 "
            "ORDER BY sent_at"
        )

    def confirm_intent(self, cycle_id: str) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE autonomy_outcomes SET detail_json=json_set(detail_json,'$.intent_settled',json('true')) "
                "WHERE cycle_id=?", (cycle_id,),
            )
            conn.execute(
                "UPDATE autonomy_cycles SET decision_json=json_set(decision_json,'$.intent_settled',json('true')) "
                "WHERE cycle_id=? AND json_valid(decision_json)", (cycle_id,),
            )

    def receipt_failure(self, cycle_id: str, kind: str, *, permanent: bool = False) -> None:
        """Close only the failed operation. Never erase proof of platform delivery."""
        if kind not in {"intent", "stop", "feedback"}:
            raise ValueError("unknown receipt")
        with self.store.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            row = self.store.fetchone("SELECT * FROM autonomy_outcomes WHERE cycle_id=?", (cycle_id,))
            if not row:
                return
            detail = self.store.loads_json(row["detail_json"], {})
            if kind == "feedback":
                if row["outcome"] == "negative" or detail.get("feedback_settled") is not None:
                    return
            elif detail.get(kind + "_settled") not in (False, 0):
                return
            key = kind + "_attempts"
            detail[key] = int(detail.get(key) or 0) + 1
            if permanent or detail[key] >= MAX_RECEIPT_ATTEMPTS:
                reason = "invalid" if permanent else "exhausted"
                detail[kind + "_settled"] = reason
                if kind == "intent":
                    conn.execute(
                        "UPDATE autonomy_cycles SET decision_json=json_set(decision_json,'$.intent_settled',?) "
                        "WHERE cycle_id=? AND json_valid(decision_json)", (reason, cycle_id),
                    )
                if kind == "feedback" or (kind == "intent" and detail.get("work_sent")):
                    if row["outcome"] == "pending":
                        conn.execute("UPDATE autonomy_outcomes SET outcome='invalid',outcome_at=? WHERE cycle_id=?",
                                     (time.time(), cycle_id))
                        conn.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?", (row["umo"],))
                    if detail.get("stop_settled") is False:
                        detail["stop_settled"] = reason
                    detail.pop("pending_feedback", None)
            conn.execute("UPDATE autonomy_outcomes SET detail_json=? WHERE cycle_id=?",
                         (self.store.dumps_json(detail), cycle_id))

    def unverified_work(self) -> list[dict[str, Any]]:
        """Older Core versions could count a reply before World accepted the delivery."""
        return self.store.fetchall(
            f"SELECT * FROM autonomy_outcomes WHERE {_LEGACY_FEEDBACK} ORDER BY sent_at DESC LIMIT 20"
        )

    def confirm_feedback(self, cycle_id: str) -> None:
        self.store.execute(
            "UPDATE autonomy_outcomes SET detail_json=json_set(detail_json,'$.feedback_settled',json('true')) "
            "WHERE cycle_id=? AND outcome IN ('replied','ignored')", (cycle_id,),
        )

    def stage_feedback(self, cycle_id: str, feedback: dict) -> bool:
        """Keep attribution without chat text when snapshots or cycles expire before an ack."""
        return bool(self.store.execute(
            "UPDATE autonomy_outcomes SET detail_json=json_set(detail_json,'$.pending_feedback',json(?)) "
            "WHERE cycle_id=? AND outcome='pending' AND json_type(detail_json,'$.pending_feedback') IS NULL",
            (self.store.dumps_json(feedback), cycle_id),
        ).rowcount)

    def record_refusal(self, row: dict[str, Any], *, now: float, day: str, limit: int,
                       evidence: dict[str, Any], work_persona: str = "") -> bool:
        """Record the refusal and its backoff once, even when World cannot yet acknowledge it."""
        patch = {"day": day, "signal": evidence["signal"], "delay_seconds": evidence["delay_seconds"],
                 "reaction": "pushback"}
        if work_persona:
            patch.update(persona_id=work_persona, stop_settled=False, pending_feedback=None)
        with self.store.transaction() as conn:
            changed = conn.execute(
                "UPDATE autonomy_outcomes SET outcome='negative',outcome_at=?,detail_json=json_patch(detail_json,?) "
                "WHERE cycle_id=? AND outcome!='negative'",
                (now, self.store.dumps_json(patch), row["cycle_id"]),
            )
            if not changed.rowcount:
                return False
            umo = row["umo"]
            self.bump_quota(umo, day, now=now, ignore_streak=max(limit, self.quota(umo, day)["ignore_streak"]))
            conn.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?", (umo,))
        return True

    def unsettled_stops(self) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT cycle_id,umo,intent_id,detail_json,json_extract(detail_json,'$.persona_id') AS persona_id "
            f"FROM autonomy_outcomes WHERE {_NEEDS_ACK} AND outcome='negative' "
            "AND json_extract(detail_json,'$.stop_settled')=0 ORDER BY sent_at"
        )

    def confirm_stop(self, cycle_id: str) -> None:
        self.store.execute(
            "UPDATE autonomy_outcomes SET detail_json=json_set(detail_json,'$.stop_settled',json('true')) "
            "WHERE cycle_id=? AND outcome='negative'", (cycle_id,),
        )

    def add_outcome(self, cycle_id: str, umo: str, intent_id: str, sent_at: float, window_ends_at: float, *,
                    detail: dict[str, Any] | None = None) -> None:
        self.store.execute(
            "INSERT OR REPLACE INTO autonomy_outcomes(cycle_id, umo, intent_id, sent_at, window_ends_at, outcome, outcome_at, detail_json) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
            (str(cycle_id), str(umo), str(intent_id or ""), float(sent_at), float(window_ends_at), self.store.dumps_json(detail or {})),
        )

    def pending_outcomes_for_umo(self, umo: str) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT * FROM autonomy_outcomes WHERE umo = ? AND outcome = 'pending' ORDER BY sent_at DESC",
            (str(umo),),
        )

    def due_outcomes(self, now: float) -> list[dict[str, Any]]:
        return self.store.fetchall(
            "SELECT * FROM autonomy_outcomes WHERE outcome = 'pending' AND window_ends_at <= ? ORDER BY window_ends_at ASC",
            (float(now),),
        )

    def finish_outcome(self, cycle_id: str, outcome: str, *, now: float | None = None, detail: dict[str, Any] | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        updates = {k: v for k, v in (detail or {}).items() if k not in {"intent_settled", "stop_settled"}}
        updates["pending_feedback"] = None
        cur = self.store.execute(
            "UPDATE autonomy_outcomes SET outcome = ?, outcome_at = ?, detail_json = json_patch(detail_json, ?) "
            "WHERE cycle_id = ? AND outcome = 'pending'",
            (str(outcome), ts, self.store.dumps_json(updates), str(cycle_id)),
        )
        return bool(cur.rowcount)
