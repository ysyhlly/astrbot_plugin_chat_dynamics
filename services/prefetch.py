"""Targeted speculative reply-context prefetching for direct and ongoing turns."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ..defaults import (
    DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS,
    DEFAULT_SPECULATIVE_PREFETCH_ENABLED,
    DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED,
)
from ..sdk import ReplyContext
from ..sdk.member_preferences import excluded_users
from . import conversation
from . import delivery_control as dc
from . import image_context as img_ctx
from . import latency_trace as lt
from . import tool_profiles as tp

logger = logging.getLogger("chat_dynamics.prefetch")

_HISTORY_BLOCKS = ("[shared_moment]", "[past_exchange]", "[followup_cue]")


_MEMORY_BLOCKS = (*_HISTORY_BLOCKS, "[memory]", "[member_impression]", "[learning]", "[expression_feedback]")


async def validate_memory(ctx: ReplyContext) -> bool:
    """Guard all evidence-derived blocks independently of optional continuity hints."""
    guard = getattr(ctx, "memory_valid", None)
    if guard is None:
        return True
    try:
        if await asyncio.to_thread(guard):
            return True
    except Exception as exc:
        logger.warning("Memory source validation unavailable (%s)", type(exc).__name__)
    ctx.system_blocks[:] = [b for b in ctx.system_blocks if not b.startswith(_MEMORY_BLOCKS)]
    for key in ("memory_hits", "memory_injected_ids", "injected_memory_ids", "memory_injected_evidence_ids", "_memory_sources",
                "feedback_injected_case_ids", "feedback_injected_lesson_ids", "conversation_trace",
                "shared_moment_event_id", "shared_moment_evidence_ids", "followup_cue_id", "_rl_rollout",
                "comfort_history", "_address_pending"):
        ctx.extra.pop(key, None)
    ctx.extra["no_learning"] = True
    ctx.memory_valid = ctx.prefetch_valid = None
    return False


async def validate_continuity(ctx: ReplyContext, hub: Any, *, quiet: bool) -> None:
    """Drop revoked history and its delivery attribution together after any budget wait."""
    extra = ctx.extra
    if not await validate_memory(ctx):
        return
    check, ctx.prefetch_valid = ctx.prefetch_valid, None
    if not (extra.get("shared_moment_evidence_ids") or extra.get("followup_cue_id")
            or any(block.startswith(_HISTORY_BLOCKS) for block in ctx.system_blocks)):
        return
    route = extra.get("routing") or {}
    targets = route.get("addressee_ids") or []
    owners = {ctx.sender_id, *extra.get("_memory_sources", [])}
    blocked = (quiet or extra.get("no_learning") or extra.get("multi_speaker_ambient")
               or (extra.get("decision") or {}).get("action") in {"close", "ignore"}
               or (targets and (not route.get("bot_is_addressee") or len(targets) > 1))
               or not owners.isdisjoint(excluded_users(ctx.umo, hub=hub)))
    if not blocked:
        try:
            if not check or await asyncio.to_thread(check):
                return
        except Exception:
            logger.warning("Conversation source check failed, dropping optional history", exc_info=True)
    ctx.system_blocks[:] = [block for block in ctx.system_blocks if not block.startswith(_HISTORY_BLOCKS)]
    for key in ("followup_cue_id", "shared_moment_event_id", "shared_moment_evidence_ids"):
        extra.pop(key, None)


def _prepare_context(ctx: ReplyContext, dag: Any, msg_id: str, routing: Any, image_store: Any, runtime_tuning: dict[str, Any]) -> None:
    """Keep optional media signals out of participation decisions and persistent member profiles."""
    node = dag.nodes.get(msg_id)
    if node is not None:
        img_ctx.prepare_reply_image_context(ctx, dag=dag, node=node, routing=routing, image_store=image_store, runtime_tuning=runtime_tuning)
    if ctx.group_id and not ctx.extra.get("is_private"):
        ctx.extra["defer_reply_selection"] = True
        if node is not None:
            ctx.extra["trigger_is_sticker"] = bool(node.metadata.get("is_sticker"))
            ctx.extra["room_sticker_count"] = sum(
                1 for n in dag.get_recent_nodes(8)
                if not n.is_bot and 0 <= node.timestamp - n.timestamp <= 90 and n.metadata.get("is_sticker")
            )
    conversation.configure(ctx, runtime_tuning)
    if reply_prompt := str(runtime_tuning.get("reply_prompt") or "").strip():
        ctx.add_block("dynamics_style", reply_prompt[:2000])


@dataclass(slots=True)
class PrefetchJob:
    """In-flight speculative `before_reply_context` middleware task."""

    tier: str
    task: asyncio.Task[ReplyContext]
    started_mono: float
    hook_timings: dict[str, float] = field(default_factory=dict)
    timed_out_plugins: list[str] = field(default_factory=list)
    consumed: bool = False

    async def cancel(self) -> None:
        if not self.task.done():
            self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self.task


def start_speculative_prefetch(
    *,
    bus: Any, umo: str, group_id: str, persona_id: str, target_text: str, target_uid: str, sender_name: str,
    msg_id: str, history: list[dict[str, Any]], vibe_mode_value: str, base_routing: Any,
    image_attachments: list[dict[str, Any]], trigger_event: Any, is_private: bool, is_direct: bool,
    multi_speaker_ambient: bool, reply_meta: dict[str, Any], dag: Any, image_store: Any,
    runtime_tuning: dict[str, Any], timeout: float, tiered_context_enabled: bool,
) -> PrefetchJob:
    """Launch a speculative `before_reply_context` run in parallel with routing + decision."""
    tier = tp.predict_prefetch_tier(
        is_private=is_private, is_direct=is_direct, trigger_text=target_text,
        reply_text=str(reply_meta.get("reply_text") or ""), tiered_enabled=tiered_context_enabled,
    )
    ctx = ReplyContext(
        umo=umo, group_id=group_id, persona_id=persona_id, trigger_text=target_text,
        sender_id=target_uid, sender_name=sender_name, history=history,
        extra={
            "vibe_mode": vibe_mode_value, "routing": base_routing.to_dict(),
            "image_attachments": list(image_attachments), "event": trigger_event,
            "is_private": is_private, "multi_speaker_ambient": multi_speaker_ambient,
            "context_tier": tier, "speculative_prefetch": True, **reply_meta,
        },
    )
    _prepare_context(ctx, dag, msg_id, base_routing, image_store, runtime_tuning)

    hook_timings: dict[str, float] = {}
    timed_out: list[str] = []
    started = time.monotonic()

    async def _run() -> ReplyContext:
        return await lt.run_reply_context_middleware(
            bus, ctx, timeout=timeout, concurrent=True, hook_timings=hook_timings, timed_out_plugins=timed_out
        )

    task = asyncio.create_task(_run(), name=f"reply-ctx-prefetch:{umo}")
    return PrefetchJob(tier=tier, task=task, started_mono=started, hook_timings=hook_timings, timed_out_plugins=timed_out)


def maybe_start_prefetch(
    scheduler: Any, sess: Any, *, umo: str, group_id: str, persona_id: str, target_text: str, target_uid: str,
    sender_name: str, msg_id: str, history: list[dict[str, Any]], vibe_mode_value: str, base_routing: Any,
    image_attachments: list[dict[str, Any]], trigger_event: Any, is_private: bool,
    multi_speaker_ambient: bool, reply_meta: dict[str, Any], eff_shadow: bool,
) -> PrefetchJob | None:
    """Start speculative prefetch ONLY for direct or ongoing non-shadow turns when enabled."""
    spec_direct = is_private or base_routing.explicit_mention or base_routing.explicit_reply_to_bot or base_routing.vocative_mention
    if not (spec_direct or base_routing.ongoing_bot_thread) or eff_shadow or scheduler._reply_generator is None:
        return None
    if not bool(scheduler.runtime_tuning.get("speculative_prefetch_enabled", DEFAULT_SPECULATIVE_PREFETCH_ENABLED)):
        return None
    return start_speculative_prefetch(
        bus=scheduler.hub.bus, umo=umo, group_id=group_id, persona_id=persona_id, target_text=target_text,
        target_uid=target_uid, sender_name=sender_name, msg_id=msg_id, history=history, vibe_mode_value=vibe_mode_value,
        base_routing=base_routing, image_attachments=image_attachments, trigger_event=trigger_event,
        is_private=is_private, is_direct=spec_direct, multi_speaker_ambient=multi_speaker_ambient,
        reply_meta=reply_meta, dag=sess.dag, image_store=scheduler.image_store, runtime_tuning=scheduler.runtime_tuning,
        timeout=float(scheduler.runtime_tuning.get("reply_context_timeout_seconds", DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS)),
        tiered_context_enabled=bool(scheduler.runtime_tuning.get("tiered_context_budget_enabled", DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED)),
    )


async def resolve_reply_context(
    *,
    bus: Any, prefetch: PrefetchJob | None, cancel_ev: asyncio.Event | None, final_tier: str,
    decision: Any, routing: Any, umo: str, group_id: str, persona_id: str, target_text: str,
    target_uid: str, sender_name: str, msg_id: str, history: list[dict[str, Any]], vibe_mode_value: str,
    image_attachments: list[dict[str, Any]], trigger_event: Any, is_private: bool,
    multi_speaker_ambient: bool, reply_meta: dict[str, Any], dag: Any, image_store: Any,
    runtime_tuning: dict[str, Any], goal_block: str, timeout: float, trace: lt.TurnLatencyTrace,
    cached_persona_prompt: str = "", cached_persona_at: float = 0.0, tool_profile: str = "",
) -> tuple[bool, ReplyContext | None]:
    """Consume matching speculative prefetch or run concurrent `before_reply_context` fresh."""
    t0 = time.monotonic()
    ctx: ReplyContext | None = None

    if prefetch is not None:
        reusable = prefetch.tier == final_tier and decision.action != "close"
        if reusable:
            prefetch.consumed = True
            try:
                cancelled, prefetched_ctx = await dc.await_cancellable(prefetch.task, cancel_ev)
                if cancelled:
                    return True, None
                ctx = prefetched_ctx
                if (ctx.umo, ctx.group_id, ctx.persona_id, ctx.sender_id, ctx.trigger_text) != (
                    umo, group_id, persona_id, target_uid, target_text
                ) or bool(ctx.extra.get("multi_speaker_ambient")) != multi_speaker_ambient:
                    ctx = None
                else:
                    # Guards must see the resolved recipient, not the preliminary graph route.
                    ctx.extra.update(decision=decision.to_dict(), routing=routing.to_dict(), context_tier=final_tier)
                    if ctx.prefetch_valid and not await asyncio.to_thread(ctx.prefetch_valid):
                        ctx = None
                    elif not (ctx.extra.get("shared_moment_evidence_ids") or ctx.extra.get("followup_cue_id")):
                        ctx.prefetch_valid = None
                trace.prefetch_hit = ctx is not None
                trace.reply_ctx_plugins = dict(prefetch.hook_timings)
                trace.reply_ctx_timeouts = list(prefetch.timed_out_plugins)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Speculative prefetch failed for %s (%s); falling back to live context.", umo, exc)
                ctx = None
        else:
            await prefetch.cancel()

    if ctx is not None:
        if tool_profile:
            ctx.extra["tool_profile"] = tool_profile
        ctx.extra.pop("speculative_prefetch", None)
        if cached_persona_prompt:
            ctx.extra["_cached_persona_prompt"] = cached_persona_prompt
            ctx.extra["_cached_persona_at"] = cached_persona_at
        if goal_block and goal_block.strip():
            insert_idx = 1 if (ctx.system_blocks and ctx.system_blocks[0].startswith("[dynamics_style]\n")) else 0
            ctx.system_blocks.insert(insert_idx, f"[dynamics_goal]\n{goal_block.strip()}")
        trace.reply_ctx_ms = (time.monotonic() - t0) * 1000.0
        return False, ctx

    ctx = ReplyContext(
        umo=umo, group_id=group_id, persona_id=persona_id, trigger_text=target_text,
        sender_id=target_uid, sender_name=sender_name, history=history,
        extra={
            "vibe_mode": vibe_mode_value, "decision": decision.to_dict(), "routing": routing.to_dict(),
            "image_attachments": image_attachments, "event": trigger_event, "is_private": is_private,
            "multi_speaker_ambient": multi_speaker_ambient, "context_tier": final_tier, **reply_meta,
        },
    )
    if tool_profile:
        ctx.extra["tool_profile"] = tool_profile
    if cached_persona_prompt:
        ctx.extra["_cached_persona_prompt"] = cached_persona_prompt
        ctx.extra["_cached_persona_at"] = cached_persona_at
    _prepare_context(ctx, dag, msg_id, routing, image_store, runtime_tuning)
    if goal_block:
        ctx.add_block("dynamics_goal", goal_block)

    hook_timings: dict[str, float] = {}
    timed_out: list[str] = []
    cancelled, result_ctx = await dc.await_cancellable(
        lt.run_reply_context_middleware(bus, ctx, timeout=timeout, concurrent=True, hook_timings=hook_timings, timed_out_plugins=timed_out),
        cancel_ev,
    )
    trace.reply_ctx_ms = (time.monotonic() - t0) * 1000.0
    trace.reply_ctx_plugins, trace.reply_ctx_timeouts = hook_timings, timed_out
    return (True, None) if cancelled else (False, result_ctx)
