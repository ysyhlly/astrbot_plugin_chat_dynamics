"""Runtime tuning synchronization and batch turn helpers for scheduler & console_ops."""

from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING, Any

from ..defaults import (
    AMBIENT_BUDGET_PER_MINUTE,
    DEFAULT_AMBIENT_COOLDOWN_SECONDS,
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_BG_IDLE_GRACE_SECONDS,
    DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_BARGE_IN_COALESCES,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_FRAGMENTS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_ONGOING_THREAD_WINDOW_SECONDS,
    DEFAULT_OPENING_FLOOR_WAIVE_ON_SLOW_GEN,
    DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
    DEFAULT_PENDING_INPUT_TIMEOUT,
    DEFAULT_PRIVATE_DELAY_SCALE,
    DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS,
    DEFAULT_REPLY_HISTORY_MESSAGES,
    DEFAULT_SPECULATIVE_PREFETCH_ENABLED,
    DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED,
    DEFAULT_TIERED_TOOL_ROUTING_ENABLED,
    LENGTH_GOALS_ZH,
    REPLY_HYGIENE_PROMPT_ZH,
)
from ..sdk.member_preferences import excluded_users
from .autonomy_config import autonomy_tuning_from_config
from .decision_codec import is_public_turn, public_invitation
from .delivery_control import (
    ActiveDelivery,
    await_cancellable,
    cancel_active_delivery,
    deliver_paced_segments,
    register_active_delivery,
    resolve_auto_quote_msg_id,
    trigger_user_barge_in,
    unregister_active_delivery,
)
from .graph_identity import ALL
from .room_rhythm import SINGLE_POINT_BATCH_PROMPT_ZH
from .turn_lifecycle import current_turn
from .turn_resolution import resolve_batch_dag_node

__all__ = ["ActiveDelivery", "apply_homeostatic_context", "apply_post_decision_gates", "await_cancellable", "build_reply_goal_block", "cancel_active_delivery", "canonicalize_turn_metadata", "collect_staged_attachments", "configure_budget_safe", "default_runtime_tuning", "deliver_paced_segments", "emit_idle_ticks", "evict_session_runtime", "handle_post_decision_wait", "is_ambient_skip_reply", "register_active_delivery", "resolve_auto_quote_msg_id", "resolve_batch_dag_node", "restore_persisted_state", "sync_runtime_tuning", "trigger_user_barge_in", "unregister_active_delivery"]

if TYPE_CHECKING:
    from ..models import DebounceResult, ParticipationDecision
    from .room_rhythm import BatchPlan
    from .scheduler import CoreDialogueScheduler


def restore_persisted_state(scheduler: CoreDialogueScheduler) -> None:
    """Restore diff-v2 config overrides and slot selections from store on startup."""
    from ..models import CoreConfig

    if saved_cfg := scheduler.store.load_config_override():
        base = scheduler._base_config.to_dict()
        clean = {k: v for k, v in saved_cfg.items() if k in base}
        if saved_cfg.get("_diff_version") != 2:
            clean = {k: v for k, v in clean.items() if v != base.get(k)}
            scheduler.store.save_config_override({**clean, "_diff_version": 2})
        if clean:
            scheduler.apply_config(CoreConfig.from_mapping({**base, **clean}), persist=False)
    for slot_id, active in scheduler.store.load_slot_selections().items():
        try:
            scheduler.hub.slots.set_desired_active(slot_id, active)
        except (KeyError, ValueError):
            pass


def default_runtime_tuning() -> dict[str, Any]:
    """Return initial runtime_tuning dictionary with all latency optimization defaults."""
    return {
        "natural_dialogue_personas": [],
        "reply_prompt": "", "peer_bot_ids": [], "peer_bot_max_rounds": 3, "peer_bot_reset_seconds": 1800.0,
        "proactive_quota_enabled": True, "proactive_quota_per_hour": 2, "console_show_message_content": False,
        "discussion_llm_provider": "", "private_reply_provider_id": "", "deep_cooling_minutes": 15.0,
        "reply_timeout": 60.0, "command_prefix": "/",
        "bg_idle_grace_seconds": DEFAULT_BG_IDLE_GRACE_SECONDS,
        "bg_preempt_local_same_origin": DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN,
        "tiered_tool_routing_enabled": DEFAULT_TIERED_TOOL_ROUTING_ENABLED,
        "tiered_context_budget_enabled": DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED,
        "reply_context_timeout_seconds": DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS,
        "speculative_prefetch_enabled": DEFAULT_SPECULATIVE_PREFETCH_ENABLED,
        "direct_complete_tail_seconds": DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
        "opening_floor_waive_on_slow_gen": DEFAULT_OPENING_FLOOR_WAIVE_ON_SLOW_GEN,
        "pace_align_enabled": True,
    }


async def emit_idle_ticks(scheduler: CoreDialogueScheduler, *, default_persona_id: str = "") -> int:
    """Broadcast `on_idle_tick` events across active sessions and fallback persona heartbeat."""
    import time as _time

    from ..sdk import IdleTickEvent

    now, fallback_pid = _time.time(), str(default_persona_id or "").strip()
    # Keep the per-session SDK events. Persona clocks need the complete sample,
    # including default persona aliases that only the World plugin can resolve.
    ticks = [IdleTickEvent(umo=s.umo, persona_id=s.persona_id, now=now,
                           idle_seconds=max(0.0, now - s.last_activity), metadata={"group_id": s.group_id})
             for s in list(scheduler._sessions.values())]
    if not ticks or (fallback_pid and not any(t.persona_id == fallback_pid for t in ticks)):
        ticks.append(IdleTickEvent(persona_id=fallback_pid or "default", now=now, metadata={"heartbeat": True}))
    for tick in ticks:
        tick.metadata["idle_batch_end"] = tick is ticks[-1]
        await scheduler.hub.bus.emit("on_idle_tick", tick)
    return len(ticks)


def configure_budget_safe(
    budget: Any,
    *,
    capacity: int,
    bg_idle_grace_seconds: float,
    preempt_local_same_origin: bool = DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN,
) -> None:
    """Configure `AgentBudgetScheduler` defensively across SDK versions (optional `preempt_local_same_origin`)."""
    params = inspect.signature(budget.configure).parameters
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {
        "capacity": capacity,
        "bg_idle_grace_seconds": max(0.0, float(bg_idle_grace_seconds)),
    }
    if has_varkw or "preempt_local_same_origin" in params:
        kwargs["preempt_local_same_origin"] = bool(preempt_local_same_origin)
    budget.configure(**kwargs)


def sync_runtime_tuning(scheduler: CoreDialogueScheduler, cfg: dict[str, Any]) -> None:
    """Apply extended runtime knobs from schema keys to live scheduler components."""
    base_db = float(cfg.get("debounce_seconds", scheduler.config.debounce_seconds))
    raw_ext = float(cfg.get("debounce_extended_cooldown", DEFAULT_EXTENDED_COOLDOWN))
    ext_db = max(base_db + 1.5, raw_ext) if raw_ext <= base_db else raw_ext
    cap_db = max(0.05, float(cfg.get("debounce_max_cap", DEFAULT_DEBOUNCE_MAX_CAP)))
    dir_complete_tail = float(cfg.get("direct_complete_tail_seconds", DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS))
    scheduler.debounce.configure(
        base_cooldown=base_db,
        extended_cooldown=ext_db,
        max_cap=cap_db,
        max_fragments=DEFAULT_MAX_FRAGMENTS,
        room_batch_enabled=bool(cfg.get("room_batch_debounce_enabled", True)),
        direct_tail_seconds=float(cfg.get("direct_tail_seconds", DEFAULT_DIRECT_TAIL_SECONDS)),
        direct_complete_tail_seconds=dir_complete_tail,
        pending_input_timeout=float(cfg.get("pending_input_timeout", DEFAULT_PENDING_INPUT_TIMEOUT)),
        pending_input_soft_timeout=float(cfg.get("pending_input_soft_timeout", DEFAULT_PENDING_INPUT_SOFT_TIMEOUT)),
    )
    scheduler.vibe.configure(
        window_seconds=float(cfg.get("telemetrics_window_seconds", 60.0)),
        fast_banter_enter_mpm=float(cfg.get("fast_banter_enter_mpm", 12.0)),
        chill_fade_enter_mpm=float(cfg.get("chill_fade_enter_mpm", 3.0)),
    )
    scheduler.router.recipient_enabled = bool(cfg.get("recipient_routing_enabled", True))
    scheduler.router.recipient_review_enabled = bool(cfg.get("recipient_review_enabled", True))
    scheduler.router.threadlm_enabled = bool(cfg.get("threadlm_enabled", True))
    scheduler.router.configure(
        topic_window_seconds=float(cfg.get("topic_window_seconds", 900.0)),
        rerank_threshold=float(cfg.get("discussion_rerank_threshold", 0.65)),
        rerank_margin=float(cfg.get("discussion_rerank_margin", 0.10)),
        rerank_timeout=float(cfg.get("topic_reranker_timeout", 6.0)),
        llm_timeout=float(cfg.get("discussion_llm_timeout", 4.0)),
        enabled=bool(cfg.get("conversation_router_enabled", True)),
        ongoing_thread_window=float(cfg.get("ongoing_thread_window_seconds", DEFAULT_ONGOING_THREAD_WINDOW_SECONDS)),
        history_messages=int(cfg.get("reply_history_messages", DEFAULT_REPLY_HISTORY_MESSAGES)),
    )
    scheduler.decider.configure_from_mapping(cfg, scheduler.config.participation_backend)
    waive_floor = bool(cfg.get("opening_floor_waive_on_slow_gen", DEFAULT_OPENING_FLOOR_WAIVE_ON_SLOW_GEN))
    scheduler.pacer.configure(
        chars_per_second=float(cfg.get("chars_per_second", DEFAULT_CHARS_PER_SECOND)),
        base_thinking_delay=float(cfg.get("base_thinking_delay", DEFAULT_BASE_THINKING_DELAY)),
        inter_burst_interval=float(cfg.get("inter_burst_interval", DEFAULT_INTER_BURST_INTERVAL)),
        max_fragments=int(cfg.get("max_fragments", DEFAULT_MAX_REPLY_FRAGMENTS)),
        max_fragment_chars=int(cfg.get("max_fragment_chars", DEFAULT_MAX_FRAGMENT_CHARS)),
        private_delay_scale=float(cfg.get("private_delay_scale", DEFAULT_PRIVATE_DELAY_SCALE)),
        strip_markdown_in_banter=bool(cfg.get("strip_markdown_in_banter", True)),
        waive_floor_on_slow_gen=waive_floor,
    )
    scheduler.room_budget.configure(
        ambient_cooldown_seconds=float(cfg.get("ambient_cooldown_seconds", DEFAULT_AMBIENT_COOLDOWN_SECONDS)),
        budget_sensible=int(cfg.get("ambient_budget_per_minute_sensible", AMBIENT_BUDGET_PER_MINUTE["sensible"])),
        budget_lively=int(cfg.get("ambient_budget_per_minute_lively", AMBIENT_BUDGET_PER_MINUTE["lively"])),
        homeostatic_enabled=bool(cfg.get("homeostatic_pacing_enabled", True)),
    )
    bg_grace = max(0.0, float(cfg.get("bg_idle_grace_seconds", DEFAULT_BG_IDLE_GRACE_SECONDS)))
    bg_preempt = bool(cfg.get("bg_preempt_local_same_origin", DEFAULT_BG_PREEMPT_LOCAL_SAME_ORIGIN))
    configure_budget_safe(
        scheduler.budget,
        capacity=scheduler.config.max_concurrent_agents,
        bg_idle_grace_seconds=bg_grace,
        preempt_local_same_origin=bg_preempt,
    )
    scheduler.hub.llm.configure(concurrency_limit=scheduler.config.max_concurrent_agents)
    scheduler.runtime_tuning.update(
        {
            "reply_prompt": str(cfg.get("reply_prompt") or "").strip(),
            "vision_provider": str(cfg.get("vision_provider") or "").strip(),
            "astra_vision_scope": cfg.get("astra_vision_scope", "off"),
            "astra_group_video": cfg.get("astra_group_video", "off"),
            "media_understand_reply_enabled": bool(cfg.get("media_understand_reply_enabled", False)),
            "media_privacy_strict": bool(cfg.get("media_privacy_strict", True)),
            "media_input_mode": str(cfg.get("media_input_mode") or "off"),
            "media_video_vision": cfg.get("media_video_vision") is True,
            "core_local_text": cfg.get("core_local_text") is True,
            "natural_dialogue_personas": [p.strip() for p in cfg["natural_dialogue_personas"] if isinstance(p, str) and p.strip()]
            if isinstance(cfg.get("natural_dialogue_personas"), list) else [],
            "peer_bot_ids": [str(x).strip() for x in (cfg.get("peer_bot_ids") or ()) if str(x).strip()],
            "peer_bot_max_rounds": max(1, int(cfg.get("peer_bot_max_rounds", 3))),
            "peer_bot_reset_seconds": max(60.0, float(cfg.get("peer_bot_reset_seconds", 1800.0))),
            "proactive_quota_enabled": bool(cfg.get("proactive_quota_enabled", True)),
            "proactive_quota_per_hour": max(1, int(cfg.get("proactive_quota_per_hour", 2))),
            "console_show_message_content": bool(cfg.get("console_show_message_content", False)),
            "discussion_llm_provider": str(cfg.get("discussion_llm_provider") or "").strip(),
            "private_reply_provider_id": str(cfg.get("private_reply_provider_id") or "").strip(),
            "deep_cooling_minutes": max(1.0, float(cfg.get("deep_cooling_minutes", 15.0))),
            "reply_timeout": max(5.0, float(cfg.get("reply_timeout", 60.0))),
            "command_prefix": str(cfg.get("command_prefix") or "/").strip() or "/",
            "debounce_extended_cooldown": ext_db,
            "direct_complete_tail_seconds": dir_complete_tail,
            "opening_floor_waive_on_slow_gen": waive_floor,
            "pace_align_enabled": bool(cfg.get("pace_align_enabled", True)),
            "bg_idle_grace_seconds": bg_grace,
            "bg_preempt_local_same_origin": bg_preempt,
            "tiered_tool_routing_enabled": bool(cfg.get("tiered_tool_routing_enabled", DEFAULT_TIERED_TOOL_ROUTING_ENABLED)),
            "tiered_context_budget_enabled": bool(cfg.get("tiered_context_budget_enabled", DEFAULT_TIERED_CONTEXT_BUDGET_ENABLED)),
            "reply_context_timeout_seconds": max(0.3, min(30.0, float(cfg.get("reply_context_timeout_seconds", DEFAULT_REPLY_CONTEXT_TIMEOUT_SECONDS)))),
            "speculative_prefetch_enabled": bool(cfg.get("speculative_prefetch_enabled", DEFAULT_SPECULATIVE_PREFETCH_ENABLED)),
            "max_context_images": max(1, min(8, int(cfg.get("max_context_images", 4)))),
            "image_lookback_seconds": max(15.0, float(cfg.get("image_lookback_seconds", 180.0))),
            "image_lead_in_seconds": max(5.0, float(cfg.get("image_lead_in_seconds", 60.0))),
        }
    )
    scheduler.runtime_tuning.update(autonomy_tuning_from_config(cfg))


def apply_homeostatic_context(
    scheduler: CoreDialogueScheduler,
    dec_input: Any,
    *,
    umo: str,
    presence_knob: str,
    is_direct: bool,
    is_ongoing: bool,
    now: float,
    shadow: bool = False,
) -> bool:
    """Attach replayable pacing data and identify a possible public turn for later accounting."""
    ctx_blocks = getattr(dec_input, "context_blocks", None)
    extra = getattr(dec_input, "extra", None)
    world_state = ctx_blocks.get("world_state") if isinstance(ctx_blocks, dict) else None
    timing_miss_rate: Any = extra.get("timing_miss_rate") if isinstance(extra, dict) else None
    if timing_miss_rate is None and isinstance(ctx_blocks, dict):
        timing_miss_rate = ctx_blocks.get("timing_miss_rate")
        if timing_miss_rate is None and isinstance(mem_sig := ctx_blocks.get("memory_signals"), dict):
            timing_miss_rate = mem_sig.get("timing_miss_rate")
    feedback = None
    if isinstance(extra, dict) and "ambient_feedback" in extra:
        feedback = extra["ambient_feedback"] or {}
    elif timing_miss_rate is not None:
        # Legacy Memory reports a pooled rate without a reliable sample size or audience.
        try:
            rate = float(timing_miss_rate)
            timing_miss_rate = min(0.25, rate) if 0 <= rate <= 1 else None
        except (TypeError, ValueError, OverflowError):
            timing_miss_rate = None
    eligible = is_public_turn(dec_input) and not shadow and not is_direct and not is_ongoing
    if eligible:
        speakers = {dec_input.user_id, *dec_input.metadata.get("speaker_ids", ())}
        eligible = speakers.isdisjoint(scheduler.runtime_tuning.get("peer_bot_ids") or ()) and speakers.isdisjoint(
            excluded_users(umo, "proactive", hub=scheduler.hub)
        )
    join_delta, conf_delta, rhythm_ctx = scheduler.room_budget.compute_homeostatic_adjustment(
        umo,
        presence_knob=presence_knob,
        is_direct=is_direct,
        is_ongoing=is_ongoing,
        world_state=world_state,
        timing_miss_rate=timing_miss_rate,
        ambient_feedback=feedback,
        telemetrics=dec_input.telemetrics,
        invitation=eligible and public_invitation(dec_input),
        eligible=eligible,
        now=now,
    )
    dec_input.homeostatic_join_delta = join_delta
    dec_input.homeostatic_conf_delta = conf_delta
    if isinstance(ctx_blocks, dict):
        ctx_blocks["rhythm_state"] = rhythm_ctx
    return eligible and scheduler.room_budget.homeostatic_enabled


def apply_post_decision_gates(
    scheduler: CoreDialogueScheduler,
    decision: ParticipationDecision,
    *,
    umo: str,
    target_uid: str,
    presence_knob: str,
    is_direct: bool,
    is_ongoing: bool,
    now: float,
) -> tuple[bool, set[str]]:
    """Apply room ambient cooldown/budget and peer-bot limits; returns `(blocked, peer_bots)`."""
    peer_bots = set(scheduler.runtime_tuning.get("peer_bot_ids") or ())
    if not decision.should_reply:
        return False, peer_bots
    allowed, block_reason = scheduler.room_budget.check_ambient_allowed(
        umo, presence_knob=presence_knob, is_direct=is_direct, is_ongoing=is_ongoing, now=now,
    )
    if not allowed:
        decision.should_reply, decision.action, decision.reason = False, "ignore", block_reason
        return True, peer_bots
    if target_uid in peer_bots:
        pkey = (umo, target_uid)
        used, last_ts = scheduler._peer_bot_rounds.get(pkey, (0, 0.0))
        reset_sec = max(60.0, float(scheduler.runtime_tuning.get("peer_bot_reset_seconds", 1800.0)))
        if last_ts and (now - last_ts) >= reset_sec:
            scheduler._peer_bot_rounds.pop(pkey, None)
            used = 0
        if used >= int(scheduler.runtime_tuning.get("peer_bot_max_rounds", 3)):
            scheduler._peer_bot_rounds[pkey] = (used, now)
            decision.should_reply, decision.action, decision.reason = False, "ignore", "peer_bot_limit"
            return True, peer_bots
    return False, peer_bots


_AMBIENT_SKIP_RE = re.compile(
    r"^\s*(?:\[\s*(?:skip|silent|pass|silence|沉默|跳过)\s*\]|<\s*(?:skip|silent)\s*>|【\s*(?:skip|沉默|跳过)\s*】|skip)\s*[。!！.?？~～]*\s*$",
    re.IGNORECASE,
)
AMBIENT_SKIP_PROMPT_ZH = (
    "【宁缺毋滥兜底】本轮为非点名主动插话：若你对当前话题不熟、或只想得出客套附和/换词复读，请只输出 [SKIP] 保持沉默，绝不硬凑附和。"
)


_GROUP_CLOSE_PROMPT_ZH = (
    "【当前话题收尾】只回一句自然的 1–5 字确认或告别（如「嗯」「行」「去吧」「晚安」），"
    "或者只输出 [SKIP] 保持沉默。省略追问、叮嘱、建议、复述和附件。"
)
_SHORT_CLOSURE_RE = re.compile(
    r"(?:嗯+[呐啊哼]?|好(?:的|嘞|呀|啊|啦|哦)?|行[呀啊吧]?|成|可以|收到|了解|明白|知道了|没事|"
    r"不客气|不用谢|去吧|去睡吧|睡吧|拜拜|回见|晚点聊|回头聊|晚安[呀啦]?|安|稳[了啦]?|ok)[。！!～~.]*",
    re.IGNORECASE,
)


def is_ambient_skip_reply(text: str) -> bool:
    """Return True when the reply model intentionally invoked the ambient silence escape hatch."""
    return bool(text and _AMBIENT_SKIP_RE.match(text))


def is_short_group_closure(text: str) -> bool:
    text = text.strip()
    return 1 <= len(text) <= 5 and bool(_SHORT_CLOSURE_RE.fullmatch(text))


def build_reply_goal_block(
    decision: ParticipationDecision,
    *,
    multi_speaker_ambient: bool = False,
    allow_ambient_skip: bool = False,
    group_close: bool = False,
    expression: str = "",
) -> str:
    """Compose the `dynamics_goal` block with action goal, length cap, and batch focus cue."""
    if group_close:
        return _GROUP_CLOSE_PROMPT_ZH
    if expression:
        lines = [f"action={decision.action}", expression]
        if decision.length == "detailed" or (multi_speaker_ambient and decision.length == "brief"):
            lines.append(LENGTH_GOALS_ZH[decision.length])
    else:
        lines = [f"action={decision.action} length={decision.length}"]
        if decision.goal:
            lines.append(decision.goal)
        if length_hint := LENGTH_GOALS_ZH.get(decision.length):
            lines.append(f"篇幅要求：{length_hint}")
    if multi_speaker_ambient:
        lines.append(SINGLE_POINT_BATCH_PROMPT_ZH)
    if allow_ambient_skip:
        lines.append(AMBIENT_SKIP_PROMPT_ZH)
    if len(lines) > 1:
        lines.append(REPLY_HYGIENE_PROMPT_ZH)
        return "\n".join(lines)
    return ""


def canonicalize_turn_metadata(
    extra_meta: dict[str, Any],
    *,
    reply_to_id: str,
    mentioned_users: list[str],
    is_private: bool,
    quoted_node: Any = None,
    bot_id: str = "",
    quoted_bot: bool = False,
) -> tuple[dict[str, Any], str]:
    """Populate canonical `reply_to_*`, `mentioned_ids`, `bot_id`, `reply_to_bot`, `mentions_bot` for TurnEvent & DAG."""
    meta = dict(extra_meta or {})
    r_sid = str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "").strip()
    r_sname = str(meta.get("reply_to_sender_name") or meta.get("reply_sender_name") or "").strip()
    r_text = str(meta.get("reply_to_text") or meta.get("reply_text") or "").strip()
    if quoted_node is not None:
        r_sid = r_sid or str(getattr(quoted_node, "user_id", "") or "").strip()
        r_sname = r_sname or str(getattr(quoted_node, "sender_name", "") or "").strip()
        r_text = r_text or str(getattr(quoted_node, "text", "") or "").strip()[:400]
    if r_sid:
        meta["reply_to_sender_id"] = meta["reply_sender_id"] = r_sid
    if r_sname:
        meta["reply_to_sender_name"] = meta["reply_sender_name"] = r_sname
    if r_text:
        meta["reply_to_text"] = meta["reply_text"] = r_text
    raw_mentions = list(mentioned_users or ())
    if isinstance(meta.get("mentioned_ids"), (list, tuple)):
        for m in meta["mentioned_ids"]:
            if (s := str(m or "").strip()) and s not in raw_mentions:
                raw_mentions.append(s)
    clean_mentions = list(dict.fromkeys(str(m).strip() for m in raw_mentions if str(m).strip()))
    if any(uid.casefold() in ALL for uid in clean_mentions):
        meta["at_all"] = True
        clean_mentions = [uid for uid in clean_mentions if uid.casefold() not in ALL]
    clean_bot_id = str(bot_id or "").strip()
    meta["mentioned_ids"] = clean_mentions
    meta["reply_to_id"] = str(reply_to_id or "").strip()
    meta["is_private"] = bool(is_private)
    meta["bot_id"] = clean_bot_id
    meta["mentions_bot"] = bool(clean_bot_id and clean_bot_id in clean_mentions)
    meta["reply_to_bot"] = bool(quoted_bot or (clean_bot_id and r_sid and r_sid == clean_bot_id))
    return meta, r_sid


def collect_staged_attachments(staged_turn: Any, ctx_extra: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect deduplicated tool-staged attachments from ActiveTurnStaging and ctx.extra."""
    raw: list[dict[str, Any]] = []
    if staged_turn is not None and isinstance(getattr(staged_turn, "attachments", None), list):
        raw.extend(a for a in staged_turn.attachments if isinstance(a, dict))
    for key in ("staged_attachments", "_staged_attachments"):
        if isinstance(vals := ctx_extra.get(key), list):
            raw.extend(a for a in vals if isinstance(a, dict))
    return unique_attachments(raw)


def unique_attachments(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep first metadata and order, including distinct inline images."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for att in raw:
        if not isinstance(att, dict):
            continue
        sig = tuple(str(att.get(key) or "").strip() for key in ("type", "sticker_id", "file_path"))
        if not sig[-1]:
            sig += (str(att.get("url") or ""), str(att.get("base64") or ""))
        if not any(sig[1:]) or sig not in seen:
            seen.add(sig)
            out.append(dict(att))
    return out


def evict_session_runtime(scheduler: CoreDialogueScheduler, umo: str) -> None:
    """Clear per-UMO runtime caches (vibe, budget, outreach, peer-bot counters)."""
    scheduler.vibe.reset_session(umo)
    scheduler.room_budget.reset_session(umo)
    scheduler._outreach_timestamps.pop(umo, None)
    for scope in tuple(getattr(scheduler, "_speaker_activity", {})):
        if scope[0] == umo:
            scheduler._speaker_activity.pop(scope, None)
    for pkey in [k for k in scheduler._peer_bot_rounds if k[0] == umo]:
        scheduler._peer_bot_rounds.pop(pkey, None)


async def handle_post_decision_wait(
    scheduler: CoreDialogueScheduler,
    sess: Any,
    turn: DebounceResult,
    plan: BatchPlan,
    decision: ParticipationDecision,
    *,
    msg_id: str,
    target_uid: str,
    is_direct: bool,
    is_ongoing: bool,
    eff_shadow: bool,
    vibe_mode: Any,
    keep_judging_on_reply: bool = False,
    dec_input: Any = None,
) -> bool:
    """Handle superseding or semantic `wait_for_completion` deferral; returns True if turn stops here."""
    if not current_turn(scheduler, sess, turn):
        return True
    if not decision.wait_for_completion:
        if not (keep_judging_on_reply and decision.should_reply and not eff_shadow):
            scheduler.debounce.finish_judging(turn)
        return False

    coalesce_n = int(turn.metadata.get("coalesce_count") or 0)
    if eff_shadow or plan.multi_speaker_ambient or coalesce_n >= DEFAULT_MAX_BARGE_IN_COALESCES:
        scheduler.debounce.finish_judging(turn)
        return False
    own_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid] or [plan.primary_item]
    deferred = scheduler.debounce.defer_pending_turn(
        turn,
        target_user_id=target_uid,
        target_items=own_items,
        use_soft_timeout=(is_direct or is_ongoing),
        on_soft_timeout=scheduler._on_turn_flushed,
    )
    action = "wait" if deferred else "ignore"
    reason = "waiting_for_completion" if deferred else "incomplete_expired"
    decision.should_reply = False
    decision.action = action
    decision.reason = reason
    scheduler.store.record_decision(
        track_activity=False, umo=turn.umo, msg_id=msg_id, user_id=target_uid, should_reply=False, action=action, reason=reason,
        backend=f"{decision.backend}:shadow" if eff_shadow else decision.backend, confidence=decision.confidence,
    )
    if dec_input is not None:
        from .decision_replay import capture_decision_snapshot

        capture_decision_snapshot(scheduler, dec_input, decision, action_override=action)
    async with sess.lock:
        if not current_turn(scheduler, sess, turn):
            return True
        sess.last_decision = decision
        scheduler._persist_session_locked(sess, vibe_mode)
    return True
