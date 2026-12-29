"""Reply generation & delivery pipeline for CoreDialogueScheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from chat_dynamics.sdk.snapshot_turn import bind as bind_snapshot

from .. import defaults as d
from .. import models as m
from .. import scope
from ..models import GroupChatMode, ParticipationDecision
from ..sdk import ReplyContext, ReplySentEvent
from ..sdk.agency import growth_flags
from ..sdk.member_preferences import excluded_users, get_preferences
from ..sdk.project_progress import grounded_progress
from . import comfort, conversation, snapshot_intent
from . import delivery_control as dc
from . import group_interaction as gi
from . import host_providers as hp
from . import latency_trace as lt
from . import prefetch as pf
from . import tool_profiles as tp
from . import tuning_sync as ts
from .budget import BudgetBusyError
from .decider import PRIVATE_BOUNDARY_BACKEND
from .provider_failure import auth_failure
from .reply_output import public_text
from .room_rhythm import BatchPlan
from .topic_history import select_history
from .turn_lifecycle import current_turn

if TYPE_CHECKING:
    from .scheduler import UMOSession

logger = logging.getLogger("chat_dynamics.scheduler")


async def generate_and_deliver(
    self, *, sess: UMOSession, turn: m.DebounceResult, batch_plan: BatchPlan, delivery: dc.ActiveDelivery,
    umo: str, target_uid: str, target_text: str, msg_id: str, sender_name: str, persona_id: str,
    group_id: str, vibe_mode: GroupChatMode, mpm: float, history: list[dict[str, Any]],
    routing: m.RoutingResult, decision: ParticipationDecision, image_attachments: list[dict[str, Any]],
    trigger_event: Any, multi_speaker_ambient: bool = False, is_direct: bool = False,
    is_ongoing: bool = False, reply_meta: dict[str, Any] | None = None, snapshot_id: int = 0,
    prefetch_job: pf.PrefetchJob | None = None, trace: lt.TurnLatencyTrace | None = None,
    pending_sent: list[ReplySentEvent] | None = None,
) -> bool:
    cancel_ev, tr = delivery.cancel_ev, trace or lt.TurnLatencyTrace(umo=umo)

    def eligible() -> bool:
        return (not cancel_ev.is_set() and current_turn(self, sess, turn)
                and not turn.metadata.get("observe_only") and not self.is_shadow_mode_for(group_id, umo=umo)
                and self.config.is_scope_enabled(group_id, is_private=sess.is_private, umo=umo))

    if not eligible():
        return False
    if decision.backend == PRIVATE_BOUNDARY_BACKEND:
        ctx = ReplyContext(
            umo=umo, group_id=group_id, persona_id=persona_id, trigger_text=target_text,
            sender_id=target_uid, sender_name=sender_name, history=history, extra=reply_meta or {},
        )
        return await dc.build_and_deliver_draft(
            self, sess=sess, turn=turn, batch_plan=batch_plan, delivery=delivery, ctx=ctx, umo=umo, group_id=group_id,
            msg_id=msg_id, target_uid=target_uid, target_text=target_text, persona_id=persona_id, vibe_mode=vibe_mode,
            mpm=mpm, routing=routing, decision=decision, draft_text="好啦", staged_atts=[],
            short_close=True, allow_ambient_skip=False, is_direct=is_direct, is_ongoing=is_ongoing,
            snapshot_id=snapshot_id, budget_enter=time.monotonic(), trace=tr, pending_sent=pending_sent,
        )
    allow_ambient_skip = not is_direct and not is_ongoing and not sess.is_private and not routing.explicit_reply_to_bot
    choices = get_preferences(umo, target_uid, hub=self.hub)
    if allow_ambient_skip and not choices["proactive"]:
        return False
    group_close = decision.action == "close" and not sess.is_private
    reply_text = str((reply_meta or {}).get("reply_text") or "")
    final_tier = tp.select_context_tier(
        action=decision.action, state=decision.state, length=decision.length, is_private=sess.is_private,
        trigger_text=target_text, reply_text=reply_text,
        tiered_enabled=bool(self.runtime_tuning.get("tiered_context_budget_enabled", d.DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED)),
    )
    tr.context_tier = final_tier
    voice = None
    if group_id and not sess.is_private and not group_close:
        voice = self.social_voice.plan(
            umo=umo, persona=persona_id, uid=target_uid, text=target_text, decision=decision,
            tier=final_tier, multi=multi_speaker_ambient, ongoing=is_ongoing,
        )
    agentic = (group_id and not sess.is_private and not group_close and not multi_speaker_ambient
               and growth_flags(self.runtime_tuning) and self.runtime_tuning.get("autonomy_mode") == "live"
               and self.runtime_tuning.get("autonomy_actions_enabled", True)
               and self.runtime_tuning.get("autonomy_actions_write_enabled")
               and (not self.runtime_tuning.get("autonomy_groups") or scope.matches(self.runtime_tuning["autonomy_groups"], group_id, umo)))
    natural = not sess.is_private and persona_id in self.runtime_tuning.get("natural_dialogue_personas", ())
    if natural and voice and not multi_speaker_ambient:
        if conversation.skip_empty_interjection(target_text, voice.mode, ambient=allow_ambient_skip, routing=routing,
                                                attachments=image_attachments, reply_meta=reply_meta):
            self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False,
                                       action='ignore', reason='conversation_finished', backend='delivery', confidence=1.0)
            if snapshot_id > 0:
                self.store.update_decision_snapshot_action(snapshot_id, action='ignore', decision_json={
                    **decision.to_dict(), 'should_reply': False, 'action': 'ignore', 'reason': 'conversation_finished'})
            return False
        voice = conversation.tune_plan(voice, target_text, direct=is_direct or is_ongoing)
    if agentic and voice:
        voice = self.social_voice.free_expression(voice, target_text, ongoing=is_ongoing)
    motive = ""
    if voice and allow_ambient_skip and not multi_speaker_ambient:
        motive = gi.motive(target_text, routing, sess.dag, time.time())
        if agentic and not motive and (reply_meta or {}).get("_agency_match") and not gi.STOP.search(target_text):
            motive = "此话题与你已有的兴趣相关。能接才接，别为了提起旧事打断别人。"
        if gi.skip_unmotivated(decision, motive):
            delivery.silence_reason = "no_public_motive"
            self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False,
                                       action="ignore", reason="no_public_motive", backend="delivery", confidence=1.0)
            return False
    goal_block = ts.build_reply_goal_block(
        decision, multi_speaker_ambient=multi_speaker_ambient, allow_ambient_skip=allow_ambient_skip,
        group_close=group_close, expression=voice.hint + motive if voice else "",
    )
    fresh_persona = sess.persona_prompt if (sess.persona_prompt and (time.monotonic() - sess.persona_prompt_at) <= d.DEFAULT_PERSONA_CACHE_TTL_SECONDS) else ""
    cancelled, ctx = await pf.resolve_reply_context(
        bus=self.hub.bus, prefetch=prefetch_job, cancel_ev=cancel_ev, final_tier=final_tier, decision=decision,
        routing=routing, umo=umo, group_id=group_id, persona_id=persona_id, target_text=target_text, target_uid=target_uid,
        sender_name=sender_name, msg_id=msg_id, history=history, vibe_mode_value=vibe_mode.value,
        image_attachments=image_attachments, trigger_event=trigger_event, is_private=sess.is_private,
        multi_speaker_ambient=multi_speaker_ambient, reply_meta=reply_meta or {}, dag=sess.dag, image_store=self.image_store,
        runtime_tuning=self.runtime_tuning, goal_block=goal_block,
        timeout=float(self.runtime_tuning.get("reply_context_timeout_seconds", d.DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS)),
        trace=tr, cached_persona_prompt=fresh_persona, cached_persona_at=sess.persona_prompt_at if fresh_persona else 0.0,
    )
    if cancelled or ctx is None or not eligible():
        return False

    if voice:
        ctx.extra["expression_mode"] = voice.mode
        if agentic:
            ctx.extra["agency_expression"] = True
    if (group_id and not sess.is_private and not group_close and not multi_speaker_ambient
            and not image_attachments and not any((ctx.extra.get("_image_context") or {}).get(k)
            for k in ("attached_count", "available_by_msg", "attached_by_msg", "blocked", "text_takes_priority"))):
        limit = tp.resolve_history_limit(self.config.reply_history_messages, final_tier)
        ctx.history = select_history(ctx.history, sess.dag, routing, msg_id, target_uid, limit, batch_plan.merged_msg_ids)
    tool_profile = tp.select_tool_profile(
        action=decision.action, state=decision.state, length=decision.length, is_private=sess.is_private,
        multi_speaker_ambient=multi_speaker_ambient, trigger_text=target_text, reply_text=reply_text,
        has_unattached_images=tp.has_unattached_recent_images(ctx.extra),
        has_current_images=bool(image_attachments) and not (ctx.extra.get("_image_context") or {}).get("text_takes_priority"),
        tiered_enabled=bool(self.runtime_tuning.get("tiered_tool_routing_enabled", d.DEFAULT_TIERED_TOOL_ROUTING_ENABLED)),
    )
    if voice and tool_profile == "lean" and not image_attachments and decision.length != "detailed" and final_tier != "full":
        self.social_voice.prepare_comfort(ctx, direct=is_direct, ongoing=is_ongoing, multi=multi_speaker_ambient)
    quiet = bool(voice and self.social_voice.respects_distance(umo, persona_id, target_uid))
    if natural and voice and conversation.active(ctx):
        conversation.prepare(ctx, direct=is_direct, ongoing=is_ongoing, multi=multi_speaker_ambient,
                             quiet=quiet, mode=voice.mode)
    if natural and allow_ambient_skip and not (quiet or group_close or multi_speaker_ambient):
        ctx.extra["_agency_match"] = bool((reply_meta or {}).get("_agency_match"))
        if hint := conversation.room_hint(ctx, sess.dag, now=time.time()):
            ctx.extra["conversation_hint"] = str(ctx.extra.get("conversation_hint") or "") + hint
    if natural and routing.explicit_reply_to_bot and not (group_close or multi_speaker_ambient or quiet):
        conversation.link_opener(ctx, sess.dag, msg_id, now=time.time())
    ctx.extra.update(_vision_direct=is_direct or is_ongoing, _vision_ambient=allow_ambient_skip)
    ctx.extra["_vision_tuning"] = {k: self.runtime_tuning.get(k) for k in (
        "vision_provider", "astra_vision_scope", "media_understand_reply_enabled", "media_privacy_strict",
        "astra_group_video", "media_input_mode", "media_video_vision") if k in self.runtime_tuning}
    ctx.extra["_tiered_tools"] = bool(self.runtime_tuning.get("tiered_tool_routing_enabled", d.DEFAULT_TIERED_TOOL_ROUTING_ENABLED))
    ctx.extra["tool_profile"] = tr.tool_profile = tool_profile
    # A prefetched context does not yet know the final voice, recipient or comfort plan.
    if group_id and not sess.is_private:
        ctx.extra["suppress_optional_media"] = bool(
            quiet or group_close or gi.STOP.search(target_text) or gi.SOFT_BOUNDARY.search(target_text) or gi.VENT.search(target_text)
            or gi.SERIOUS.search(target_text) or ctx.extra.get("comfort_kind")
        )
        snapshot_intent.prepare(ctx, sess.dag, batch_plan, msg_id, sess.bot_id)
        cancelled, ctx = await dc.await_cancellable(
            self.hub.bus.run_middleware("finalize_reply_context", ctx, timeout=0.15), cancel_ev,
        )
        if cancelled or ctx is None or not eligible():
            return False
    from . import group_video
    from .media_intake import inject
    if group_video.bind(ctx, batch_plan) or inject(ctx):
        ctx.extra["no_learning"] = True
    ctx.extra["_models_local_text"] = bool(self.runtime_tuning.get("_models_local_text"))
    ctx.extra["_core_local_text"] = ctx.extra["_models_local_text"] or (bool(self.runtime_tuning.get("core_local_text")) and not sess.is_private)
    if choices["brief"] and not multi_speaker_ambient and not group_close:
        ctx.add_block("member_preference", "对方喜欢简洁回答。先用一两句说明要点，明确要求详细解释时按要求展开。")
    excluded = excluded_users(umo, hub=self.hub)
    if excluded and (target_uid in excluded or not excluded.isdisjoint(ctx.extra.get("speaker_ids", ()))
                     or any(str(r.get("user_id", "")) in excluded for r in ctx.history if isinstance(r, dict))):
        ctx.extra["no_learning"] = True
    budget_enter, gen_enter = time.monotonic(), []

    async def _timed_gen() -> str:
        if not eligible():
            return ""
        gen_enter.append(time.monotonic())
        if ctx.extra.get("_local_catchup"):
            return "请用 /补课 查看本群可见记录。"
        await pf.validate_continuity(ctx, self.hub, quiet=quiet)
        if not eligible():
            return ""
        return await self._reply_generator(ctx, decision)  # type: ignore[misc]

    with self.hub.open_turn_staging(umo, ctx.extra) as staged_turn, bind_snapshot(staged_turn, target_uid, persona_id):
        try:
            primary = self.resolve_reply_provider_id(is_private=sess.is_private) or "host_default"
            admission = hp.text_reply_fallback(self.budget, ctx, primary) or primary
            cancelled, draft_text = await dc.await_cancellable(
                self.budget.run("reply", _timed_gen, provider_id=admission, acquire_timeout=45.0),
                cancel_ev,
            )
            if cancelled:
                self.latency_tracker.generation_stopped("cancelled", budget_enter, gen_enter)
                return False
        except asyncio.CancelledError:
            self.latency_tracker.generation_stopped("cancelled", budget_enter, gen_enter)
            raise
        except Exception as exc:
            if not eligible():
                return False
            self.latency_tracker.generation_stopped("failed", budget_enter, gen_enter)
            failure = auth_failure(exc)
            code = failure.reason if failure else type(exc).__name__
            details: dict[str, Any] = {}
            if isinstance(exc, BudgetBusyError):
                code = exc.reason
                details = {"budget_reason": code, "retry_after_seconds": round(exc.retry_after, 2),
                           "failure_stage": "generation" if gen_enter else "admission"}
            logger.warning("Reply generation failed for %s: %s", umo, code)
            reason = f"reply_error:{code}"
            self.store.record_decision(umo=umo, msg_id=msg_id, user_id=target_uid, should_reply=False,
                                       action="generation_failed", reason=reason, backend="delivery",
                                       confidence=1.0, track_activity=False)
            if snapshot_id > 0:
                self.store.update_decision_snapshot_action(snapshot_id, action="generation_failed", decision_json={
                    **decision.to_dict(), "action": "generation_failed", "reason": reason,
                    "planned_action": decision.action, "planned_reason": decision.reason,
                    "should_reply": False, "generated": False, **details,
                })
            if sess.cooldown_until > time.time():
                return False
            if (not group_close and target_uid not in (self.runtime_tuning.get("peer_bot_ids") or ())
                    and (decision.backend == "builtin:direct" or sess.is_private or routing.explicit_reply_to_bot)
                    and self._segment_sender and eligible()):
                with contextlib.suppress(Exception):
                    await self._segment_sender(umo, group_id, "刚才走神了一下，稍等再叫我～", {"fallback_notice": True})
            return False
    gen_done = time.monotonic()
    draft_text = public_text(draft_text)
    if ctx.extra.get("comfort_kind"):
        draft_text = comfort.finish(ctx, draft_text)
    draft_text = grounded_progress(ctx, conversation.ground(ctx, draft_text))
    tr.reply_cleanup_ms = max(0.0, (time.monotonic() - gen_done) * 1000)
    gen_start = gen_enter[0] if gen_enter else budget_enter
    tr.budget_wait_ms, tr.llm_gen_ms = max(0.0, (gen_start - budget_enter) * 1000.0), max(0.0, (gen_done - gen_start) * 1000.0)
    staged_atts = ts.collect_staged_attachments(staged_turn, ctx.extra)
    if not eligible() or (not (draft_text or "").strip() and not staged_atts):
        return False
    return await dc.build_and_deliver_draft(
        self, sess=sess, turn=turn, batch_plan=batch_plan, delivery=delivery, ctx=ctx, umo=umo, group_id=group_id,
        msg_id=msg_id, target_uid=target_uid, target_text=target_text, persona_id=persona_id, vibe_mode=vibe_mode,
        mpm=mpm, routing=routing, decision=decision, draft_text=draft_text or "", staged_atts=staged_atts,
        short_close=group_close, allow_ambient_skip=allow_ambient_skip, is_direct=is_direct, is_ongoing=is_ongoing,
        snapshot_id=snapshot_id, budget_enter=budget_enter, trace=tr, pending_sent=pending_sent,
    )
