"""Commit confirmed platform sends while the originating UMO and graph still exist."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..sdk import ReplySentEvent
from .delivery_receipts import _extend_unique_ids, _pop_platform_msg_ids
from .graph_identity import bind_delivery
from .reply_metadata import _build_reply_sent_metadata
from .turn_lifecycle import SessionStamp

if TYPE_CHECKING:
    from ..models import GroupChatMode, RoutingResult
    from .scheduler import CoreDialogueScheduler, UMOSession


@dataclass(slots=True)
class DispatchTimes:
    """Only successful calls contribute dispatch lower bounds, per real receipt alias."""

    first: float = 0.0
    starts: dict[str, float] = field(default_factory=dict)

    def confirmed(self, started: float, ids: list[str]) -> None:
        self.first = self.first or started
        for mid in ids:
            self.starts.setdefault(mid, started)


async def finalize_sent_reply(
    scheduler: CoreDialogueScheduler,
    *,
    sess: UMOSession, umo: str, group_id: str, msg_id: str, persona_id: str,
    vibe_mode: GroupChatMode, routing: RoutingResult, is_direct: bool, is_ongoing: bool,
    draft_text: str,
    sent_segments: list[str],
    sent_att_records: list[dict[str, Any]],
    first_sent_ts: float,
    reply_ctx: Any = None,
    platform_msg_ids: list[str] | None = None,
    defer_emit: bool = False,
    stamp: SessionStamp | None = None,
    dispatch: DispatchTimes | None = None,
) -> ReplySentEvent | None:
    """Record delivered reply into DAG, session store, room budget, and (unless deferred) `after_reply_sent` bus."""
    stamp = stamp or SessionStamp.capture(scheduler, sess)
    reply_ts = first_sent_ts or time.time()
    started = min(dispatch.first, reply_ts) if dispatch and dispatch.first else reply_ts
    collected_ids = _pop_platform_msg_ids(scheduler, umo, msg_id)
    extra = getattr(reply_ctx, "extra", None)
    _extend_unique_ids(collected_ids, platform_msg_ids, extra.get("_platform_msg_ids") if isinstance(extra, dict) else None)
    bot_msg_id = f"b_{uuid.uuid4().hex[:12]}"
    if isinstance(extra, dict) and extra.get("_local_catchup"):
        draft_text, sent_segments = "〔本群记录查询〕", ["〔本群记录查询〕"]
    sent_joined = "\n".join(s for s in sent_segments if s)
    async with sess.lock:
        if (stamp.sess is not sess or not stamp.current(scheduler) or stamp.persona_id != persona_id
                or sess.umo != umo or sess.group_id != group_id):
            # Count an already dispatched send without restoring its deleted context or notifying learners.
            scheduler.store.record_audit(actor="scheduler", domain="delivery", action="stale_receipt",
                                         detail={"segments": sum(bool(t) for t in sent_segments),
                                                 "attachments": len(sent_att_records), "receipts": len(collected_ids)})
            return None
        scheduler.room_budget.record_bot_reply(umo, now=reply_ts, is_ambient=(not is_direct and not is_ongoing))
        sess.reply_count += 1
        sess.last_reply_at = sess.last_activity = max(sess.last_activity, reply_ts)
        bot_node = sess.dag.add_message(
            msg_id=bot_msg_id, user_id=sess.bot_id, sender_name=sess.bot_id,
            text=sent_joined, timestamp=started, reply_to_id=msg_id, is_bot=True,
            metadata={"_confirmed_at": reply_ts, "_receipt_starts": dict(dispatch.starts) if dispatch else {}},
        )
        if routing.topic_id:
            sess.dag.assign_topic(bot_node, routing.topic_id)
        bind_delivery(sess.dag, bot_node, collected_ids, sent_segments, sent_att_records)
        scheduler._persist_session_locked(sess, vibe_mode)
    metadata = _build_reply_sent_metadata(
        sess=sess, bot_msg_id=bot_msg_id, msg_id=msg_id, vibe_mode=vibe_mode,
        is_direct=is_direct, is_ongoing=is_ongoing, draft_text=draft_text,
        sent_att_records=sent_att_records, reply_ctx=reply_ctx, platform_msg_ids=collected_ids,
    )
    sent_event = ReplySentEvent(
        umo=umo, group_id=group_id, reply_text=sent_joined or draft_text, segments=sent_segments,
        persona_id=persona_id, timestamp=reply_ts, metadata=metadata,
    )
    if not defer_emit:
        await scheduler.hub.bus.emit("after_reply_sent", sent_event)
    return sent_event
