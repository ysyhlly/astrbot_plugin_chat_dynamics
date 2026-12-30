"""Core UMO-isolated dialogue scheduler orchestrating debounce, DAG, SDK slots, and pacing."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .. import defaults as d
from .. import models as m
from .. import scope
from ..models import CoreConfig, GroupChatMode, ParticipationDecision
from ..sdk import BUILTIN_PROVIDER_ID, ExtensionHandle, ReplyContext, ReplySentEvent
from ..store import CoreSessionStore, RecentImageStore
from . import conversation, recipient_route
from . import decision_replay as dr
from . import delivery_control as dc
from . import latency_trace as lt
from . import prefetch as pf
from . import tuning_sync as ts
from .budget import AgentBudgetScheduler
from .debounce import DebounceBuffer
from .debounce_state import member_metadata
from .decider import BuiltinParticipationDecider, private_boundary_decision
from .decision_codec import peer_decision
from .graph import ConversationDAG, ConversationRouter
from .jev_vision import decision_images
from .pacer import BuiltinPacer, ReplyRhythm, reply_rhythm
from .room_rhythm import BatchPlan, RoomBudgetTracker, amend_plan, plan_batch_turns
from .scheduler_ingress import ingest_message
from .social_voice import SocialVoice
from .turn_lifecycle import SessionStamp, current_turn, emit_if_current, same_session
from .vibe import VibeAnalyzer

logger = logging.getLogger("chat_dynamics.scheduler")

ReplyGenerator = Callable[[ReplyContext, ParticipationDecision], Awaitable[str]]
SegmentSender = Callable[[str, str, str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class UMOSession:
    """Per-UMO isolated runtime state; locks guard state only, NEVER model I/O."""

    umo: str
    group_id: str
    is_private: bool = False
    persona_id: str = ""
    persona_prompt: str = ""
    persona_prompt_at: float = 0.0
    bot_id: str = "bot"
    dag: ConversationDAG = field(init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cooldown_until: float = 0.0
    last_activity: float = field(default_factory=time.time)
    last_reply_at: float = 0.0
    last_dispatch_async: bool = False
    turn_count: int = 0
    reply_count: int = 0
    previous_state: str = "observing"
    last_decision: ParticipationDecision | None = None
    recent_forwards: dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.dag = ConversationDAG(self.umo)


class CoreDialogueScheduler:
    """Filter-First Core dialogue orchestrator backed by Dynamics SDK v2."""

    def __init__(self, *, handle: ExtensionHandle, config: CoreConfig, store: CoreSessionStore, image_store: RecentImageStore | None = None, reply_generator: ReplyGenerator | None = None, segment_sender: SegmentSender | None = None, sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.handle, self.hub, self.image_store = handle, handle.hub, image_store
        self._base_config = self.config = config
        self.store, self._reply_generator, self._segment_sender, self._sleep = store, reply_generator, segment_sender, sleep_fn
        self.vibe, self.router, self.room_budget = VibeAnalyzer(), ConversationRouter(), RoomBudgetTracker()
        self.debounce = DebounceBuffer(base_cooldown=config.debounce_seconds, extended_cooldown=config.extended_debounce_seconds)
        self.budget = AgentBudgetScheduler(capacity=config.max_concurrent_agents, bg_idle_grace_seconds=d.DEFAULT_BG_IDLE_GRACE_SECONDS)
        ts.configure_budget_safe(
            self.budget, capacity=config.max_concurrent_agents,
            bg_idle_grace_seconds=d.DEFAULT_BG_IDLE_GRACE_SECONDS, preempt_local_same_origin=d.DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN,
        )
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.hub.llm.bind_budget(self.budget)
        self.decider = BuiltinParticipationDecider(self.hub.llm, backend=config.participation_backend, decision_provider=config.decision_provider)
        self.pacer = BuiltinPacer()
        self.latency_tracker = lt.LatencyTracker()
        self.social_voice = SocialVoice(store)
        self._sessions: dict[str, UMOSession] = {}
        self._last_ingest_ms: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._group_profiles_cache: dict[str, dict[str, Any]] | None = None
        self._group_profiles_ver: int = -1
        self._started_at = time.time()
        self.runtime_tuning: dict[str, Any] = ts.default_runtime_tuning()
        self._peer_bot_rounds: dict[tuple[str, str], tuple[int, float]] = {}
        self._outreach_timestamps: dict[str, list[float]] = {}
        self._active_deliveries: dict[tuple[str, str], set[dc.ActiveDelivery]] = {}
        self.handle.register_slot("chat.decider", BUILTIN_PROVIDER_ID, self.decider, label="内置 Jev / LLM 参与决策器", description="基于封闭词表的参与决策器，支持 Jev 原生抉择模型与普通 LLM 切换。", is_builtin=True)
        self.handle.register_slot("chat.pacer", BUILTIN_PROVIDER_ID, self.pacer, label="内置自然分段节奏器", description="结合群聊氛围的去模板化分段与拟人化打字节奏控制。", is_builtin=True)
        ts.restore_persisted_state(self)

    def _spawn_bg_task(self, coro: Awaitable[Any], *, name: str = "") -> asyncio.Task[Any]:
        async def _guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background scheduler task '%s' failed: %s", name or "bg", exc)

        task = asyncio.create_task(_guarded(), name=name or None)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def get_group_profiles(self) -> dict[str, dict[str, Any]]:
        ver = self.store.kv_version("group_profiles") if hasattr(self.store, "kv_version") else -1
        if self._group_profiles_cache is None or ver != self._group_profiles_ver:
            raw = self.store.get_kv("group_profiles", {})
            self._group_profiles_cache = dict(raw) if isinstance(raw, dict) else {}
            self._group_profiles_ver = ver
        return self._group_profiles_cache

    def invalidate_group_profiles(self) -> None:
        self._group_profiles_cache = None
        self._group_profiles_ver = -1

    def is_shadow_mode_for(self, group_id: str, *, umo: str = "") -> bool:
        return bool(scope.profile(self.get_group_profiles(), group_id, umo)[0].get("shadow_mode", self.config.shadow_mode))

    def apply_config(self, config: CoreConfig, *, persist: bool = True) -> CoreConfig:
        center = getattr(self, "model_center", None)
        if persist and center:
            center.protect(config.to_dict())
        if persist:
            base = self._base_config.to_dict()
            values = center.persisted(config.to_dict()) if center else config.to_dict()
            diff = {k: v for k, v in values.items() if v != base.get(k)}
            self.store.save_config_override({**diff, "_diff_version": 2})
        self.config = config
        tuned_ext = self.runtime_tuning.get("debounce_extended_cooldown")
        base_ext = float(tuned_ext) if isinstance(tuned_ext, (int, float)) else config.extended_debounce_seconds
        ext = max(config.debounce_seconds + 1.5, base_ext) if base_ext <= config.debounce_seconds else base_ext
        self.debounce.configure(base_cooldown=config.debounce_seconds, extended_cooldown=ext)
        ts.configure_budget_safe(
            self.budget, capacity=config.max_concurrent_agents,
            bg_idle_grace_seconds=float(self.runtime_tuning.get("bg_idle_grace_seconds", d.DEFAULT_BG_IDLE_GRACE_SECONDS)),
            preempt_local_same_origin=bool(self.runtime_tuning.get("bg_preempt_local_same_origin", d.DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN)),
        )
        self.hub.llm.configure(concurrency_limit=config.max_concurrent_agents)
        self.decider.configure(backend=config.participation_backend, decision_provider=config.decision_provider)
        return self.config

    def _get_or_create_session(self, umo: str, *, group_id: str, is_private: bool = False, persona_id: str = "", bot_id: str = "bot") -> UMOSession:
        sess = self._sessions.get(umo)
        if sess is None:
            if len(self._sessions) >= d.DEFAULT_SESSION_MAX_COUNT:
                oldest = min(self._sessions.values(), key=lambda s: s.last_activity)
                self.cancel_user_delivery(oldest.umo)
                self._sessions.pop(oldest.umo, None)
                self._last_ingest_ms.pop(oldest.umo, None)
                self.debounce.evict_session(oldest.umo)
                ts.evict_session_runtime(self, oldest.umo)
            sess = UMOSession(umo=umo, group_id=group_id, is_private=is_private, persona_id=persona_id, bot_id=bot_id)
            if persisted := self.store.get_session(umo):
                sess.cooldown_until = float(persisted.get("cooldown_until", 0.0))
                sess.turn_count, sess.reply_count = int(persisted.get("turn_count", 0)), int(persisted.get("reply_count", 0))
            self._sessions[umo] = sess
        return sess

    # Recipient and broadcast metadata are normalized in scheduler_ingress.
    async def ingest_message(
        self, *, umo: str, group_id: str, user_id: str, sender_name: str, text: str,
        msg_id: str = "", reply_to_id: str = "", mentioned_users: list[str] | None = None,
        persona_id: str | None = None, persona_prompt: str | None = None, bot_id: str = "bot", is_private: bool = False, event: Any = None,
        timestamp: float | None = None, immediate: bool = False, dispatch_async: bool = False,
        metadata: dict[str, Any] | None = None,
        observe_only: bool = False, session_generation: int | None = None,
    ) -> bool:
        """Admit a platform message in its original session and host takeover mode."""
        return await ingest_message(
            self, umo=umo, group_id=group_id, user_id=user_id, sender_name=sender_name, text=text, msg_id=msg_id,
            reply_to_id=reply_to_id, mentioned_users=mentioned_users, persona_id=persona_id, persona_prompt=persona_prompt,
            bot_id=bot_id, is_private=is_private, event=event, timestamp=timestamp, immediate=immediate,
            dispatch_async=dispatch_async, metadata=metadata, observe_only=observe_only, session_generation=session_generation,
        )

    async def _on_turn_flushed(self, turn: m.DebounceResult) -> None:
        """Process a consolidated turn strictly out-of-lock for all model & SDK I/O."""
        sess = self._sessions.get(turn.umo)
        if (sess is None or turn.metadata.get("stop_requested") or not turn.consolidated_text.strip()
                or not current_turn(self, sess, turn)):
            return
        dispatch_async = sess.last_dispatch_async
        if not self.config.is_scope_enabled(sess.group_id, is_private=sess.is_private, umo=turn.umo):
            return
        now = time.time()
        async with sess.lock:
            if not current_turn(self, sess, turn):
                return
            plans = plan_batch_turns(turn, bot_id=sess.bot_id, bot_names=tuple(self.config.bot_names), dag=sess.dag)
            # Freeze identity for all speakers before the first plan can block on generation.
            anchors = {plan.primary_item.msg_id: sess.dag.nodes.get(plan.primary_item.msg_id) for plan in plans}
            if sess.cooldown_until > now:
                p_mid, p_uid = plans[0].primary_item.msg_id or turn.last_msg_id, plans[0].primary_item.user_id or turn.user_id
                sess.last_decision = ParticipationDecision(False, "ignore", "disengaging", "brief", "cooldown_active", 1.0, 0.0, p_mid, "cooldown")
                self.store.record_decision(track_activity=False, umo=turn.umo, msg_id=p_mid, user_id=p_uid, should_reply=False, action="ignore", reason="cooldown_active", backend="cooldown", confidence=1.0)
                self._persist_session_locked(sess, self.vibe.get_mode(sess.umo, now=now))
                return

        # Limit event and quote fallbacks to the selected speaker, even for a single anchor with bystanders.
        members = turn.metadata.get("_members", {})
        targets = {it.user_id for plan in plans for it in plan.target_items}
        self.debounce.queue.finish_members(turn, members.keys() - targets)
        for plan in plans:
            if not current_turn(self, sess, turn):
                break
            speakers = {item.user_id for item in plan.target_items}
            if any(members[uid].cancelled for uid in speakers if uid in members):
                self.debounce.queue.finish_members(turn, speakers)
                continue
            sub_turn = turn
            if len(plans) > 1 or plan.background_items:
                uid = plan.primary_item.user_id or turn.user_id
                sub_turn = m.DebounceResult(
                    umo=turn.umo, user_id=uid, consolidated_text=plan.consolidated_text,
                    items=list(plan.target_items), metadata=member_metadata(turn, uid),
                )
            sub_turn.metadata["_quote_anchor"] = anchors.get(plan.primary_item.msg_id)
            pending_sent: list[ReplySentEvent] = []
            async with sess.turn_lock:
                if not current_turn(self, sess, sub_turn):
                    self.debounce.queue.finish_members(turn, speakers)
                    continue
                if not self.config.is_scope_enabled(sess.group_id, is_private=sess.is_private, umo=turn.umo):
                    break
                await self.debounce.set_umo_busy(turn.umo, True)
                try:
                    await self._process_planned_turn(sess, sub_turn, plan, parent=turn, now=time.time(), pending_sent=pending_sent)
                finally:
                    self.debounce.finish_judging(sub_turn)
                    self.debounce.queue.finish_members(turn, speakers)
                    if same_session(self, sess, turn):
                        await self.debounce.set_umo_busy(turn.umo, False)
            for ev in pending_sent:
                if not same_session(self, sess, turn):
                    return
                self.social_voice.record(ev)
                if dispatch_async and len(plans) == 1:
                    stamp = turn.metadata.get("_session_stamp") or SessionStamp.capture(self, sess)
                    self._spawn_bg_task(emit_if_current(self, stamp, "after_reply_sent", ev), name=f"after-sent:{turn.umo}")
                else:
                    await self.hub.bus.emit("after_reply_sent", ev)

    async def _process_planned_turn(
        self, sess: UMOSession, turn: m.DebounceResult, plan: BatchPlan, *, parent: m.DebounceResult,
        now: float, pending_sent: list[ReplySentEvent]
    ) -> None:
        async with sess.lock:
            if not current_turn(self, sess, turn):
                return
            changes = self.debounce.ready.take(parent, plan.primary_item.user_id)
            if changes:
                plan = amend_plan(plan, changes)
                turn.items = list(plan.target_items)
                turn.consolidated_text = plan.consolidated_text
                turn.metadata["end_time"] = changes[-1].timestamp
                turn.metadata["duration"] = max(0.0, turn.end_time - turn.start_time)
            plan.consolidated_text = self.debounce.bound_text(plan.consolidated_text)
            trace = lt.init_turn_trace(turn.umo, ingest_ms=self._last_ingest_ms.get(turn.umo, 0.0), turn_metadata=turn.metadata, items=plan.target_items or turn.items)
            node, target_uid, target_text, reply_meta = ts.resolve_batch_dag_node(sess.dag, plan, turn, bot_id=sess.bot_id, now=now,
                                                                                max_chars=self.debounce.max_turn_chars)
            if plan.multi_speaker_ambient:
                reply_meta["speaker_ids"] = sorted(turn.speaker_ids)
            vibe_mode = self.vibe.get_mode(sess.umo, now=now)
            telemetrics = self.vibe.get_telemetrics(sess.umo, now=now)
            recipient_route.mark_fragments(sess.dag, node, plan, target_uid)
            base_routing, candidates, history = self.router.route_deterministic(
                sess.dag, plan.routing_node(node), bot_id=sess.bot_id, bot_names=tuple(self.config.bot_names), exclude_msg_ids=plan.merged_msg_ids,
            )
            recipients = recipient_route.prepare_turn(self, sess, node, plan, base_routing)
            snap = (node.msg_id, node.sender_name, sess.persona_id, sess.bot_id, sess.previous_state, sess.is_private, sess.group_id)

        msg_id, sender_name, persona_id, bot_id, prev_state, is_private, group_id = snap
        target_speakers = {it.user_id for it in plan.target_items if it.user_id} | ({target_uid} if target_uid else set())
        coalesce_n = int(turn.metadata.get("coalesce_count") or 0)
        umo = turn.umo
        eff_shadow = bool(turn.metadata.get("observe_only")) or self.is_shadow_mode_for(group_id, umo=umo)
        can_barge_in = not (eff_shadow or plan.multi_speaker_ambient) and coalesce_n < d.DEFAULT_MAX_BARGE_IN_COALESCES
        delivery, dkeys = dc.register_active_delivery(self, umo=turn.umo, target_speakers=target_speakers, is_private=is_private, can_barge_in_pre_send=can_barge_in)
        delivery.turn = turn
        g_prof = scope.profile(self.get_group_profiles(), group_id, umo)[0]
        eff_presence = str(g_prof.get("presence_knob")) if isinstance(g_prof, dict) and g_prof.get("presence_knob") else self.config.presence_knob
        trigger_event = plan.primary_item.event or next((it.event for it in reversed(plan.target_items) if it.event is not None), turn.last_event)
        boundary = private_boundary_decision(plan.target_items[-1].text, msg_id) if is_private and plan.target_items else None
        prefetch_job: pf.PrefetchJob | None = None
        pending_snapshot = 0
        release_ambient = None
        outcome = "unknown"
        try:
            if can_barge_in:
                own_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid] or plan.target_items
                self.debounce.begin_judging(turn, user_id=target_uid, items=own_items)

            if boundary is None and recipient_route.can_prefetch(recipients):
                prefetch_job = pf.maybe_start_prefetch(
                    self, sess, umo=turn.umo, group_id=group_id, persona_id=persona_id, target_text=target_text,
                    target_uid=target_uid, sender_name=sender_name, msg_id=msg_id, history=history, vibe_mode_value=vibe_mode.value,
                    base_routing=base_routing, image_attachments=plan.image_attachments, trigger_event=trigger_event,
                    is_private=is_private, multi_speaker_ambient=plan.multi_speaker_ambient, reply_meta=reply_meta, eff_shadow=eff_shadow,
                )

            t_route0 = time.monotonic()
            if is_private or base_routing.explicit_mention or base_routing.explicit_reply_to_bot or node.metadata.get("image_blocked"):
                routing: m.RoutingResult = base_routing
            else:
                routing_chat_pid = str(self.runtime_tuning.get("discussion_llm_provider") or ("" if recipients else self.config.reply_provider))
                cancelled, routing = await dc.await_cancellable(
                    self.router.attribute_out_of_lock(
                        base=base_routing, text=target_text, author_id=target_uid, bot_id=bot_id,
                        candidates=candidates, history=history, backend=self.config.routing_backend, llm=self.hub.llm,
                        rerank_provider=self.config.rerank_provider, chat_provider=routing_chat_pid, umo=turn.umo,
                        recipients=recipients, busy=self.budget.foreground_busy,
                    ),
                    delivery.cancel_ev,
                )
                if cancelled or not current_turn(self, sess, turn):
                    return
            async with sess.lock:
                if sess.dag.nodes.get(msg_id) is not node or delivery.cancel_ev.is_set() or not current_turn(self, sess, turn):
                    return
                routing = recipient_route.commit(sess.dag, node, routing, recipients)
                if routing.topic_id:
                    sess.dag.assign_topic(node, routing.topic_id)
                    if self.image_store is not None:
                        self.image_store.update_topic(turn.umo, msg_id, routing.topic_id)
                allow_state = bool(group_id and not is_private and not plan.multi_speaker_ambient)
                sess.dag.threads.commit(node, routing, bot_id=bot_id, allow=allow_state)
                if allow_state:
                    routing.trace.update(thread_id=node.thread_id, parent=node.metadata.get("resolved_parent_id")
                                         or node.metadata.get("inferred_parent_id") or routing.trace.get("parent",""),
                                         state=sess.dag.threads.state_for(routing.topic_id, node.timestamp))
            trace.routing_ms = (time.monotonic() - t_route0) * 1000.0

            dec_input = m.DecisionInput(
                umo=turn.umo, group_id=group_id, user_id=target_uid, sender_name=sender_name, text=target_text, msg_id=msg_id,
                persona_id=persona_id, vibe_mode=vibe_mode, telemetrics=telemetrics, routing=routing, recent_history=history,
                explicit_mention=routing.explicit_mention, vocative_mention=routing.vocative_mention,
                explicit_reply_to_bot=routing.explicit_reply_to_bot, ongoing_bot_thread=routing.ongoing_bot_thread,
                is_private=is_private, presence_knob=eff_presence, previous_state=prev_state, bot_names=tuple(self.config.bot_names),
                force_complete=bool(turn.metadata.get("force_complete")) or coalesce_n >= d.DEFAULT_MAX_BARGE_IN_COALESCES, metadata=reply_meta,
            )
            t_dctx0 = time.monotonic()
            dec_input = await self.hub.bus.run_middleware("before_decision_context", dec_input, timeout=0.5, concurrent=True)
            if delivery.cancel_ev.is_set() or not current_turn(self, sess, turn):
                return
            trace.decision_ctx_ms = (time.monotonic() - t_dctx0) * 1000.0
            is_direct = routing.explicit_mention or routing.explicit_reply_to_bot or routing.vocative_mention or is_private
            is_ongoing = routing.ongoing_bot_thread
            if not is_private:
                self.room_budget.bind_split_session(umo, group_id=group_id, bot_id=bot_id, persona_id=persona_id)
            public_turn = ts.apply_homeostatic_context(
                self, dec_input, umo=turn.umo, presence_knob=eff_presence, is_direct=is_direct,
                is_ongoing=is_ongoing, shadow=eff_shadow, now=now,
            )
            t_dec0 = time.monotonic()
            if boundary is None:
                if self.decider.backend == "jev" and self.decider.jev_vision_enabled:
                    images = decision_images(self.runtime_tuning, plan, node, sess.dag, dec_input)
                    if images:
                        dec_input.metadata = {**dec_input.metadata, "_jev_images": images}
                cancelled, decision = await dc.await_cancellable(self._invoke_decider(dec_input, msg_id), delivery.cancel_ev)
            else:
                cancelled, decision = delivery.cancel_ev.is_set(), boundary
            trace.decision_ms = (time.monotonic() - t_dec0) * 1000.0
            if cancelled or delivery.cancel_ev.is_set() or not current_turn(self, sess, turn):
                return
            eff_shadow = eff_shadow or self.is_shadow_mode_for(group_id, umo=umo)
            if await ts.handle_post_decision_wait(
                self, sess, turn, plan, decision, msg_id=msg_id, target_uid=target_uid, is_direct=is_direct,
                is_ongoing=is_ongoing, eff_shadow=eff_shadow, vibe_mode=vibe_mode, keep_judging_on_reply=can_barge_in, dec_input=dec_input,
            ):
                return
            if public_turn and not eff_shadow and decision.reason not in {"other_recipient", "boundary_or_sensitive", "low_value_chatter"}:
                self.room_budget.record_human_turn(turn.umo, now=now)
            gate_blocked, peer_bots = ts.apply_post_decision_gates(
                self, decision, umo=turn.umo, target_uid=target_uid, presence_knob=eff_presence, is_direct=is_direct, is_ongoing=is_ongoing, now=now,
            )
            if reason := conversation.keep_quiet(dec_input, decision, self.runtime_tuning):
                decision.should_reply, decision.action, decision.reason = False, "ignore", reason
                decision.state, decision.goal = "observing", d.ACTION_GOALS_ZH["ignore"]
            self.store.record_decision(
                track_activity=False, umo=turn.umo, msg_id=msg_id, user_id=target_uid, should_reply=decision.should_reply, action=decision.action,
                reason=decision.reason, backend=f"{decision.backend}:shadow" if (eff_shadow and decision.should_reply) else decision.backend, confidence=decision.confidence,
            )
            if allow_state and decision.action == "close" and not sess.dag.threads.acknowledged_trial(node, routing):
                sess.dag.threads.close(routing.topic_id, node.timestamp)
                routing.trace["state"] = sess.dag.threads.state_for(routing.topic_id, node.timestamp)
            snapshot_id = dr.capture_decision_snapshot(self, dec_input, decision, shadow=eff_shadow)
            if group_id and not is_private and decision.should_reply and not eff_shadow:
                pending_snapshot = snapshot_id
                if not (is_direct or is_ongoing) and self._reply_generator is not None:
                    release_ambient = self.room_budget.reserve_ambient(umo)
            async with sess.lock:
                if delivery.cancel_ev.is_set() or not current_turn(self, sess, turn):
                    return
                sess.last_decision, sess.previous_state = decision, decision.state
                self._persist_session_locked(sess, vibe_mode)

            if not decision.should_reply or eff_shadow or gate_blocked or self._reply_generator is None:
                return
            delivery.decided_to_reply = True
            if self.runtime_tuning.get("pace_align_enabled", True):
                delivery.rhythm = reply_rhythm(dec_input, decision, multi=plan.multi_speaker_ambient)
            # Only an internally derived flag crosses to the delivery gate. Never copy a draft or a member's quote.
            reply_meta = {**reply_meta, "_agency_match": bool(dec_input.context_blocks.get("agency"))}
            delivered = await self._generate_and_deliver(
                sess=sess, turn=turn, batch_plan=plan, delivery=delivery, umo=turn.umo, target_uid=target_uid, target_text=target_text,
                msg_id=msg_id, sender_name=sender_name, persona_id=persona_id, group_id=group_id, vibe_mode=vibe_mode, mpm=telemetrics.mpm,
                history=history, routing=routing, decision=decision, image_attachments=plan.image_attachments, trigger_event=trigger_event,
                multi_speaker_ambient=plan.multi_speaker_ambient, is_direct=is_direct, is_ongoing=is_ongoing, reply_meta=reply_meta,
                snapshot_id=snapshot_id, prefetch_job=prefetch_job, trace=trace, pending_sent=pending_sent,
            )
            if delivered and target_uid in peer_bots and same_session(self, sess, turn):
                pkey = (turn.umo, target_uid)
                used, _ = self._peer_bot_rounds.get(pkey, (0, 0.0))
                self._peer_bot_rounds[pkey] = (used + 1, time.time())
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "failed"
            raise
        finally:
            if release_ambient:
                release_ambient()
            if pending_snapshot:
                self._settle_snapshot(pending_snapshot, delivery, outcome)
            if prefetch_job is not None and not prefetch_job.consumed:
                await prefetch_job.cancel()
            self.debounce.finish_judging(turn)
            dc.unregister_active_delivery(self, delivery, dkeys)

    def _settle_snapshot(self, snapshot_id: int, delivery: dc.ActiveDelivery, outcome: str) -> None:
        # A confirmed first bubble counts even if the remaining segments are interrupted.
        patch = {}
        if delivery.sent_any and self._segment_sender is not None:
            outcome = "sent"
        elif delivery.cancel_ev.is_set():
            outcome = "cancelled"
        elif delivery.silence_reason and outcome == "unknown":
            outcome = "silent"
            patch.update(should_reply=False, reason=delivery.silence_reason)
        patch["delivery_status"] = outcome
        try:
            # Generation failures and reply gates write their own terminal decision. Never replace it.
            self.store.execute(
                "UPDATE decision_snapshots SET decision_json=json_patch(decision_json, ?) "
                "WHERE decision_id=? AND json_extract(decision_json,'$.delivery_status')='pending'",
                (self.store.dumps_json(patch), snapshot_id),
            )
        except Exception as exc:
            logger.warning("Could not settle participation snapshot %s (%s)", snapshot_id, type(exc).__name__)

    def resolve_reply_provider_id(self, *, is_private: bool = False) -> str:
        """Resolve effective reply provider ID (honoring `private_reply_provider_id` in private chats)."""
        if is_private and (priv := str(self.runtime_tuning.get("private_reply_provider_id") or "").strip()):
            return priv
        return str(self.config.reply_provider or "").strip()

    async def _invoke_slot(self, slot_id: str, invoke: Callable[[Any], Any], coerce: Callable[[Any], Any], fallback: Callable[[], Any]) -> Any:
        cands = self.hub.slots.get_active_candidates(slot_id)
        if cands and cands[0].provider_id != BUILTIN_PROVIDER_ID:
            cand = cands[0]
            try:
                raw = await self.hub.slots.invoke_selected(cand, invoke)
                out = coerce(raw)
                self.hub.slots.record_success(slot_id, cand.provider_id, candidate=cand)
                return out
            except Exception as exc:
                self.hub.slots.record_failure(slot_id, cand.provider_id, exc, candidate=cand)
                logger.warning("Slot '%s' provider '%s' failed (%s); falling back to builtin.", slot_id, cand.provider_id, exc)
        res = fallback()
        return await res if inspect.isawaitable(res) else res

    async def _invoke_decider(self, dec_input: m.DecisionInput, msg_id: str) -> ParticipationDecision:
        if dec_input.is_private and (boundary := private_boundary_decision(dec_input.text, msg_id)):
            return boundary
        if peer := peer_decision(dec_input):
            return peer
        return await self._invoke_slot("chat.decider", lambda h: h(dec_input), lambda r: m.coerce_decision(r, msg_id), lambda: self.decider(dec_input))

    async def _invoke_pacer(self, *, text: str, mode: GroupChatMode, rhythm: ReplyRhythm | None = None,
                            **kwargs: Any) -> m.PacedPlan:
        return await self._invoke_slot(
            "chat.pacer", lambda h: h(text=text, mode=mode, **kwargs), lambda r: m.coerce_plan(r, mode),
            lambda: self.pacer(text=text, mode=mode, rhythm=rhythm, **kwargs),
        )

    def cancel_user_delivery(self, umo: str, user_id: str = "") -> bool:
        """Signal in-flight reply generations/pacings for `(umo, user_id)` or whole room (`""` / `__room__`) to stop."""
        return dc.cancel_active_delivery(self, umo, user_id)

    async def _generate_and_deliver(self, **kwargs: Any) -> bool:
        from .scheduler_delivery import generate_and_deliver
        return await generate_and_deliver(self, **kwargs)

    def _persist_session_locked(self, sess: UMOSession, vibe_mode: GroupChatMode) -> None:
        if self._sessions.get(sess.umo) is not sess:
            return
        self.store.upsert_session(
            sess.umo, group_id=sess.group_id, persona_id=sess.persona_id, vibe_mode=vibe_mode.value,
            cooldown_until=sess.cooldown_until, last_activity=sess.last_activity,
            turn_count=sess.turn_count, reply_count=sess.reply_count, state={"previous_state": sess.previous_state},
        )

    async def tick_idle(self, *, default_persona_id: str = "") -> int:
        return await ts.emit_idle_ticks(self, default_persona_id=default_persona_id)

    async def set_cooldown(self, umo: str, seconds: float) -> dict[str, Any]:
        sess = self._sessions.get(umo)
        if sess is None:
            persisted = self.store.get_session(umo)
            if persisted is None:
                raise KeyError(f"Unknown session '{umo}'.")
            gid = str(persisted.get("group_id") or "")
            sess = self._get_or_create_session(umo, group_id=gid, is_private=not bool(gid), persona_id=str(persisted.get("persona_id") or ""))
        async with sess.lock:
            sess.cooldown_until = (time.time() + float(seconds)) if seconds > 0 else 0.0
            self._persist_session_locked(sess, self.vibe.get_mode(umo))
        return self.session_summary(sess)

    async def reset_session(self, umo: str) -> None:
        self.cancel_user_delivery(umo, "")
        await self.debounce.reset_session(umo)
        self._sessions.pop(umo, None)
        self._last_ingest_ms.pop(umo, None)
        ts.evict_session_runtime(self, umo)
        self.store.delete_session(umo)

    def session_summary(self, sess: UMOSession) -> dict[str, Any]:
        from .admin_ops import build_session_summary
        return build_session_summary(self, sess)

    def list_sessions(self) -> list[dict[str, Any]]:
        return [self.session_summary(s) for s in sorted(self._sessions.values(), key=lambda s: s.last_activity, reverse=True)]

    def get_session_detail(self, umo: str) -> dict[str, Any]:
        from .admin_ops import build_session_detail
        return build_session_detail(self, umo)

    def overview_snapshot(self) -> dict[str, Any]:
        from .admin_ops import build_overview_snapshot
        return build_overview_snapshot(self)

    async def send_proactive_outreach(self, **kwargs: Any) -> dict[str, Any]:
        from .console_ops import dispatch_proactive_outreach
        return await dispatch_proactive_outreach(self, **kwargs)

    async def close(self) -> None:
        for k_umo, _ in list(self._active_deliveries):
            dc.cancel_active_delivery(self, k_umo, "")
        self._active_deliveries.clear()
        await self.debounce.close()
        await lt.drain_background_tasks(self._bg_tasks)
        if self.image_store is not None:
            await self.image_store.aclose()
        await self.hub.io.shutdown()
        await self.hub.llm.shutdown()
