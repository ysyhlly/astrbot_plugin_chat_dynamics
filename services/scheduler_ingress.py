"""Admission of one platform input, before any debounce or model work."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from .. import defaults as d
from .. import scope
from ..models import DebounceItem, DebounceResult
from ..sdk import PersonaChangedEvent, TurnEvent
from ..store.group_activity import note_input
from . import autonomy_feedback, media_intake
from . import delivery_control as dc
from . import image_context as img_ctx
from . import tuning_sync as ts
from .command_guard import is_command_text
from .conversation_dag import ConversationDAG
from .graph_identity import match_bot_call, quote_author
from .image_intent import shield_incoming
from .qq_sticker import collection_metadata, is_incoming_sticker
from .room_rhythm import calls_peer
from .turn_input import explicit_stop, standalone_stop
from .turn_lifecycle import SessionStamp, emit_if_current

if TYPE_CHECKING:
    from .scheduler import CoreDialogueScheduler

logger = logging.getLogger("chat_dynamics.scheduler")


async def ingest_message(
    self: CoreDialogueScheduler, *, umo: str, group_id: str, user_id: str, sender_name: str, text: str,
    msg_id: str = "", reply_to_id: str = "", mentioned_users: list[str] | None = None,
    persona_id: str | None = None, persona_prompt: str | None = None, bot_id: str = "bot", is_private: bool = False, event: Any = None,
    timestamp: float | None = None, immediate: bool = False, dispatch_async: bool = False,
    metadata: dict[str, Any] | None = None,
    observe_only: bool = False, session_generation: int | None = None,
) -> bool:
    """Ingest an incoming platform message into UMO state and debounce buffer."""
    t_ingest0 = time.monotonic()
    if not self.config.is_scope_enabled(group_id, is_private=is_private, umo=umo):
        return False
    generation = self.debounce.generation(umo)
    if session_generation is not None and generation != session_generation:
        return False
    observe_only = observe_only or self.is_shadow_mode_for(group_id, umo=umo)
    extra_meta = dict(metadata or {})
    meta_prompt = extra_meta.pop("_persona_prompt", None)
    if persona_prompt is None:
        persona_prompt = meta_prompt
    resolved_p_prompt = str(persona_prompt or "").strip()
    clean = (text or "").strip() or ("[图片]" if extra_meta.get("image_attachments") else "")
    cmd_prefix = str(self.runtime_tuning.get("command_prefix") or "/")
    if not clean or is_command_text(clean, prefixes=(cmd_prefix, "/")):
        return False

    now = time.time() if timestamp is None else float(timestamp)
    mid = str(msg_id or "").strip()
    if mid and not self.store.claim_inbound(umo, mid):
        # A replay is already handled. Acknowledge it without re-emitting
        # the user turn or repeating side effects such as a quoted stop.
        return True
    mid = mid or f"m_{uuid.uuid4().hex[:12]}"
    mentions = list(mentioned_users or ())
    sess = self._get_or_create_session(umo, group_id=group_id, is_private=is_private, persona_id=persona_id or "", bot_id=bot_id)
    async with sess.lock:
        if self._sessions.get(umo) is not sess or generation != self.debounce.generation(umo):
            return False
        changed = persona_id is not None and sess.persona_id != persona_id
        if changed or (sess.bot_id and bot_id and sess.bot_id != bot_id and (sess.turn_count or sess.dag.nodes)):
            self.cancel_user_delivery(umo)
            self.debounce.evict_session(umo)
            self.room_budget.reset_session(umo)
            self.vibe.reset_session(umo)
            sess.dag = ConversationDAG(umo)
            sess.recent_forwards.clear()
            sess.last_reply_at = 0.0
            sess.previous_state, sess.last_decision = "observing", None
            sess.persona_prompt, sess.persona_prompt_at = "", 0.0
        sess.dag.threads.lifetime = min(self.router.topic_window_seconds, sess.dag.ttl_seconds)
        quoted = sess.dag.receipts.resolve(sess.dag, reply_to_id, now, quote_author(extra_meta))
        # The host inferred a wake before the quote author was available. Once
        # resolved, let the quote itself determine the audience (including bot replies).
        if extra_meta.pop("_inferred_quote_wake", False) and quoted and quoted.user_id:
            mentions = [uid for uid in mentions if uid != bot_id]
            extra_meta["mentioned_ids"] = [uid for uid in extra_meta.get("mentioned_ids", ()) if uid != bot_id]
        blocked = shield_incoming(self.runtime_tuning, clean, extra_meta, quoted)
        node_meta = img_ctx.record_ingested_images(self.image_store, umo=umo, msg_id=mid, user_id=user_id, sender_name=sender_name, extra_meta=extra_meta, reply_to_id=reply_to_id, timestamp=now)

        if blocked:
            node_meta["image_blocked"] = True
        elif group_id and not is_private and is_incoming_sticker(event, extra_meta.get("image_attachments")):
            node_meta["is_sticker"] = True
        persona_changed: PersonaChangedEvent | None = None
        if changed and sess.persona_id:
            persona_changed = PersonaChangedEvent(umo=umo, old_persona_id=sess.persona_id, new_persona_id=persona_id or "", timestamp=now)
        if persona_id is not None:
            sess.persona_id = persona_id
        if persona_prompt is not None:
            sess.persona_prompt, sess.persona_prompt_at = resolved_p_prompt, time.monotonic() if resolved_p_prompt else 0.0
        if bot_id:
            sess.bot_id = bot_id
        sess.last_activity, sess.last_dispatch_async = now, bool(dispatch_async)
        sess.turn_count += 1
        last_reply_at = sess.last_reply_at
        quoted_bot = bool(quoted and (quoted.is_bot or (bot_id and quoted.user_id == bot_id)))
        turn_meta, reply_sender_id = ts.canonicalize_turn_metadata(
            extra_meta, reply_to_id=reply_to_id, mentioned_users=mentions, is_private=is_private, quoted_node=quoted, bot_id=bot_id, quoted_bot=quoted_bot,
        )
        mentions = turn_meta["mentioned_ids"]
        for rk in ("at_all", "reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text"):
            if turn_meta.get(rk):
                node_meta[rk] = turn_meta[rk]
        note_input(self, sess, user_id, mid, now)
        self.vibe.record_message(umo, clean, timestamp=now, user_id=user_id)
        node = sess.dag.add_message(
            msg_id=mid, user_id=user_id, sender_name=sender_name, text=clean,
            timestamp=now, reply_to_id=reply_to_id, mentioned_users=mentions, is_bot=False, metadata=node_meta or None,
        )

        explicit_mention = bool(bot_id and bot_id in mentions)
        is_reply_to_bot = (not (mentions or turn_meta.get("at_all")) or explicit_mention) and (quoted_bot or bool(bot_id and reply_sender_id == bot_id))
        stamp = SessionStamp.capture(self, sess)
        continues_self = (reply_sender_id == user_id and bool(reply_to_id)
                          and self.debounce.owns_fragment(umo, user_id, reply_to_id))
        addressed_elsewhere = not (is_private or explicit_mention or is_reply_to_bot) and bool(
            turn_meta.get("at_all") or mentions or (reply_sender_id and not continues_self)
            or calls_peer(sess.dag, node, bot_id, tuple(self.config.bot_names))
        )
        if not observe_only and not addressed_elsewhere and not blocked and not extra_meta.get("image_attachments"):
            media_intake.link_forward(sess, event, node, self.runtime_tuning)
        bot_call = match_bot_call(clean, self.config.bot_names) if group_id and not is_private and not addressed_elsewhere and not reply_to_id and not mentions else ""
        turn_meta["feedback_target"] = self.router.feedback_target(
            sess.dag, node, bot_id=bot_id, direct=bool(is_private or explicit_mention or bot_call), bot_names=tuple(self.config.bot_names),
        )

    stop_names = (*self.config.bot_names, bot_id) if explicit_mention else self.config.bot_names

    def interrupt(claimed: DebounceResult | None = None) -> None:
        replied: list[bool] = []
        if not addressed_elsewhere and dc.trigger_user_barge_in(
            self, umo=umo, user_id=user_id, is_private=is_private, replied_out=replied,
            incoming_text=clean, bot_names=stop_names, claimed_turn=claimed,
        ) and replied:
            self.room_budget.record_barge_in(umo, now=now)

    # Check the sender's own fragment before a hook or a previous question can mask it.
    stop = not addressed_elsewhere and standalone_stop(clean, stop_names)
    discarded: list[DebounceItem] = []
    if not addressed_elsewhere and (stop or explicit_stop(clean, stop_names)):
        interrupt()
        if user_id:
            await self.debounce.discard_user(umo, user_id, discarded=discarded)
            if not stamp.current(self):
                return False
            if stop:
                for tid, state in list(sess.dag.threads.previous(node, bot_id)):
                    if state.owner == user_id:
                        sess.dag.threads.close(tid, now)
    ticket = self.debounce.queue.reserve(umo, user_id)
    try:
        if persona_changed is not None:
            await self.hub.bus.emit("on_persona_changed", persona_changed)
            if not stamp.current(self) or ticket.cancelled:
                return False

        if group_id and not is_private and (explicit_mention or is_reply_to_bot) and not observe_only:
            self.social_voice.note_boundary(umo, sess.persona_id, user_id, clean, now)
        is_active_chat = last_reply_at > 0.0 and (now - last_reply_at) <= d.DEFAULT_ONGOING_THREAD_WINDOW_SECONDS
        if (is_private or explicit_mention or is_reply_to_bot or bot_call or (is_active_chat and not addressed_elsewhere)) and not observe_only:
            self.budget.mark_foreground_activity()

        if (node_meta.get("is_sticker") and not blocked and not is_private and not observe_only
                and persona_id and resolved_p_prompt and user_id != bot_id):
            turn_meta.update(collection_metadata(event, extra_meta.get("image_attachments"), group_id, user_id, resolved_p_prompt))
        turn_event = TurnEvent(
            umo=umo, group_id=group_id, sender_id=user_id, sender_name=sender_name, text=clean, timestamp=now,
            message_id=mid, is_bot=False, mentions_bot=explicit_mention, persona_id=stamp.persona_id, metadata=turn_meta,
        )
        # Resolve an explicit stop before a reply can prefetch this work. Ordinary turns retain the original bus timing.
        if reply_to_id and group_id and not is_private and getattr(self, "autonomy_service", None):
            try:
                await autonomy_feedback.stop_on_quote(self.autonomy_service, turn_event)
            except Exception:
                logger.exception("Work retraction unavailable at ingress, will recheck the feedback window")
            if not stamp.current(self) or ticket.cancelled:
                return False
        g_prof = scope.profile(self.get_group_profiles(), group_id, umo)[0]
        raw_db = g_prof.get("debounce_seconds") if isinstance(g_prof, dict) else None
        try:
            eff_debounce = float(raw_db) if raw_db is not None else None
        except (TypeError, ValueError):
            eff_debounce = None
        direct_tail = bool(explicit_mention or is_private or is_reply_to_bot or bot_call)
        if stop:
            # Keep the raw cancellation trace for buffer observers without merging it into a new question.
            if discarded:
                item = DebounceItem(clean, event, self.debounce._clock(), mid, reply_to_id, mentions,
                                    user_id=user_id, sender_name=sender_name)
                await self._on_turn_flushed(DebounceResult(
                    umo, user_id, clean, [*discarded, item],
                    {"stop_requested": True, "has_direct_tail": True, "session_generation": stamp.generation,
                     "_session_stamp": stamp},
                ))
            if stamp.current(self):
                await self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True)
            return True
        debounce_kw: dict[str, Any] = {
            "umo": umo, "user_id": user_id, "text": clean, "event": event, "on_flush": self._on_turn_flushed,
            "sender_name": sender_name, "msg_id": mid, "reply_to_id": reply_to_id, "mentioned_users": mentions,
            "image_attachments": extra_meta.get("image_attachments"), "immediate": immediate,
            "bot_call": bot_call, "addressed_elsewhere": addressed_elsewhere,
            "stamp": stamp, "observe_only": observe_only, "on_claim": interrupt,
            "room_batch": not is_private, "direct_tail": direct_tail, "base_cooldown": eff_debounce, "dispatch_async": dispatch_async,
        }
        if immediate and not dispatch_async:
            await self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True)
            if not stamp.current(self) or ticket.cancelled:
                return False
            self._last_ingest_ms[umo] = (time.monotonic() - t_ingest0) * 1000.0
    finally:
        self.debounce.queue.release(umo, user_id, ticket)
    # From here ownership moves to the slot and then to the dequeued plans.
    debounce_kw["observe_only"] = observe_only or self.is_shadow_mode_for(group_id, umo=umo)
    await self.debounce.ingest(**debounce_kw)
    if immediate and not dispatch_async:
        return True
    if not stamp.current(self) or ticket.cancelled:
        return False
    self._last_ingest_ms[umo] = (time.monotonic() - t_ingest0) * 1000.0
    if dispatch_async:
        task = self._spawn_bg_task(emit_if_current(self, stamp, "on_turn_ingested", turn_event, concurrent=True), name=f"ingest:{umo}")
        if asyncio.isfuture(task) and self.hub.bus.has_sync_listener("on_turn_ingested"):
            # Give fast synchronous observers a bounded handoff to the worker
            # pool. A slower plugin keeps running without holding up ingress.
            await asyncio.wait({task}, timeout=0.02)
        else:
            await asyncio.sleep(0)
    else:
        await self.hub.bus.emit("on_turn_ingested", turn_event, concurrent=True)
    return True
