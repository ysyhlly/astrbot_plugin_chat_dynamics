"""Reconcile successful Core deliveries with the World ledger without re-sending."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from .. import defaults as d
from ..sdk.growth import SCHEDULER_RECEIPT
from .growth_context import GOALS

logger = logging.getLogger("chat_dynamics.autonomy.receipts")
_INTENTS = "/api/dynamics/world/autonomy/intents"


def _invalid(reply: Any) -> bool:
    return isinstance(reply, dict) and (
        reply.get("status") == "invalid" or reply.get("error") == "unknown_intent"
    )


async def list_candidates(service: Any, pid: str) -> list[dict[str, Any]]:
    # Only a live scheduler can retire invalid subscriptions during a lookup.
    result = await service._call(
        "GET", _INTENTS, receipt=SCHEDULER_RECEIPT if service.mode() == "live" else None,
        params={"persona_id": pid, "status": "pending,deferred", "limit": 200, "for_autonomy": True},
    )
    if not isinstance(result, dict) or not result.get("ok"):
        return []
    items = [it for it in (result.get("data") or {}).get("items") or [] if isinstance(it, dict)]
    delivered = service.repo.delivered_intents([str(it.get("intent_id") or "") for it in items])
    return [it for it in items if it.get("intent_id") not in delivered]


def record_delivery(service: Any, cycle_id: str, umo: str, iid: str, sent_at: float, *,
                    detail: dict, decision: dict, draft_text: str) -> None:
    # Keep the independent World write reachable even on a local SQLite fault.
    for _ in range(2):
        try:
            service.repo.record_delivery(
                cycle_id, umo, iid, sent_at, sent_at + d.DEFAULT_AUTONOMY_OUTCOME_WINDOW_SECONDS,
                detail=detail, decision=decision, draft_text=draft_text,
            )
            return
        except sqlite3.Error as exc:
            logger.warning("Autonomy receipt storage failed for %s: %s", cycle_id, type(exc).__name__)
    decision["local_receipt_missing"] = True
    decision["_pending_receipt"] = {"sent_at": sent_at, "end": sent_at + d.DEFAULT_AUTONOMY_OUTCOME_WINDOW_SECONDS,
                                    "detail": detail}
    try:
        service.repo.finish_cycle(cycle_id, action="speak", umo=umo, intent_id=iid, draft_text=draft_text,
                                  decision_json=decision, finished_at=sent_at)
    except sqlite3.Error as exc:
        logger.error("Autonomy journal storage failed for %s: %s", cycle_id, type(exc).__name__)


async def mark_sent(service: Any, pid: str, cycle_id: str, iid: str, umo: str, sent_at: float) -> bool:
    if not pid or not cycle_id or not iid or not umo:
        service.repo.receipt_failure(cycle_id, "intent", permanent=True)
        return False
    result = await service._call("POST", _INTENTS, receipt=SCHEDULER_RECEIPT, body={
        "action": "mark_sent", "persona_id": pid, "intent_id": iid, "claimed_by": cycle_id,
        "umo": umo, "sent_at": sent_at, "for_autonomy": True,
    })
    if not isinstance(result, dict) or result.get("ok") is not True:
        service.repo.receipt_failure(cycle_id, "intent", permanent=_invalid(result))
        return False
    data = result.get("data")
    item = data.get("intent") if isinstance(data, dict) else None
    if not isinstance(item, dict) or (
        item.get("persona_id"), item.get("intent_id"), item.get("sent_umo"), item.get("status")
    ) != (pid, iid, umo, "sent"):
        service.repo.receipt_failure(cycle_id, "intent")
        return False
    try:
        service.repo.confirm_intent(cycle_id)
    except sqlite3.Error as exc:
        # The durable pending marker will be retried against the same sent row.
        logger.warning("Autonomy acknowledgement storage failed for %s: %s", cycle_id, type(exc).__name__)
        return False
    return True


async def settle_stop(service: Any, pid: str, row: dict) -> None:
    detail = service.store.loads_json(row.get("detail_json"), {})
    if not pid or not row.get("intent_id") or detail.get("intent_settled") in ("invalid", "exhausted"):
        service.repo.receipt_failure(row["cycle_id"], "stop", permanent=True)
        return
    target = {"persona_id": pid, "umo": row["umo"], "intent_id": row["intent_id"],
              "work_revision": detail.get("work_revision")}
    ack = await service._call("POST", GOALS, receipt=SCHEDULER_RECEIPT,
                              body={**target, "action": "outcome", "outcome": "negative"})
    if not isinstance(ack, dict) or "ok" not in ack or ack.get("status") in ("retry", "invalid"):
        service.repo.receipt_failure(row["cycle_id"], "stop", permanent=_invalid(ack))
        return
    if ack.get("ok") is not True:
        status = await service._call("POST", _INTENTS, receipt=SCHEDULER_RECEIPT,
                                     body={**target, "action": "check_stop"})
        data = status.get("data") if isinstance(status, dict) and status.get("ok") is True else None
        if not isinstance(data, dict) or data.get("applied") is not True:
            service.repo.receipt_failure(row["cycle_id"], "stop", permanent=_invalid(status))
            return
    service.repo.confirm_stop(row["cycle_id"])


async def settle_feedback(service: Any, pid: str, row: dict, detail: dict, feedback: dict) -> bool:
    # Delivery settlement owns its own retry budget. Don't consume both for
    # the same outage, or submit a response for an unconfirmed manuscript.
    if detail.get("intent_settled") in (False, 0):
        return False
    if not pid or not row.get("intent_id") or detail.get("intent_settled") in ("invalid", "exhausted"):
        service.repo.receipt_failure(row["cycle_id"], "feedback", permanent=True)
        return False
    ack = await service._call("POST", GOALS, receipt=SCHEDULER_RECEIPT, body={
        "action": "outcome", "persona_id": pid, "umo": row["umo"], "intent_id": row["intent_id"],
        "outcome": feedback["outcome"], "refs": feedback["refs"], "work_revision": detail.get("work_revision"),
    })
    if (isinstance(ack, dict) and ack.get("ok") is True
            and ack.get("status") in (None, "recorded", "duplicate")):
        return True
    service.repo.receipt_failure(row["cycle_id"], "feedback", permanent=_invalid(ack))
    return False


async def reconcile(service: Any) -> None:
    # This is bookkeeping for previous live sends, independent of generation mode,
    # whether a feedback window has closed and whether a room is eligible today.
    service.repo.adopt_legacy_receipts()
    for row in service.repo.unsettled_intents():
        await mark_sent(service, row["persona_id"], row["cycle_id"], row["intent_id"], row["umo"], row["sent_at"])
    for row in service.repo.unsettled_stops():
        await settle_stop(service, row["persona_id"], row)
    # Recheck pre-fix receipts once. Their quota and profile were already
    # settled, and neither chat text nor raw message identifiers are replayed.
    for row in service.repo.unverified_work():
        detail = service.store.loads_json(row["detail_json"], {})
        feedback = {"outcome": row["outcome"], "refs": []}
        if await settle_feedback(service, detail.get("persona_id"), row, detail, feedback):
            service.repo.confirm_feedback(row["cycle_id"])


async def recover_due(service: Any, pid: str) -> None:
    """Don't turn known deliveries into failures while World acknowledgements are unavailable."""
    delivered = [r["intent_id"] for r in service.repo.unsettled_intents() if r["persona_id"] == pid]
    for action in ("expire_due", "recover_stale"):
        await service._call("POST", _INTENTS, receipt=SCHEDULER_RECEIPT, body={
            "persona_id": pid, "action": action, "delivered": delivered,
        })
