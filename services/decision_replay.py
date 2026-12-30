"""Reproducible decision snapshot capture, counterfactual replay, and silence/reply labeling."""

from __future__ import annotations

import re
import time
import zlib
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from .. import scope
from ..defaults import (
    ACTION_GOALS_ZH,
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_PRIVATE_DELAY_SCALE,
)
from ..models import DecisionInput, GroupChatMode, ParticipationDecision, RoomTelemetrics, coerce_decision
from ..sdk.config_schema import _coerce_bool
from ..store.participation_archive import read_archive
from ..store.session_store import ALLOWED_DECISION_LABELS
from . import conversation, room_rhythm
from . import snapshot_privacy as privacy
from .debounce import DebounceBuffer, match_bot_call
from .decider import private_boundary_decision
from .decision_codec import peer_decision
from .graph_review import review_state
from .pacer import BuiltinPacer, StyleShaper, reply_rhythm
from .replay_routing import bot_identity, normalize_anchors, override_anchors, replay_direction

if TYPE_CHECKING:
    from .scheduler import CoreDialogueScheduler

_QUESTION_RE = re.compile(r"[?？]|(?:吗|呢|怎么|什么|为啥|为什么|谁知道|有没有|行不行|能不能)")
_BOUNDARY_REASONS = frozenset({
    "ambient_cooldown",
    "ambient_rate_limit",
    "ambient_budget_exhausted",
    "peer_bot_limit",
    "other_recipient",
    "boundary_or_sensitive",
    "low_confidence",
    "join_below_threshold",
})


def _is_private_umo(umo: str, group_id: str = "") -> bool:
    if group_id:
        return False
    low = str(umo or "").lower()
    if low.startswith("group:") or any(tok in low for tok in (":groupmessage:", ":group:")):
        return False
    return True


def _replay_scope(scheduler: CoreDialogueScheduler, umo: str, sess: Any) -> tuple[str, bool]:
    if sess is not None:
        return sess.group_id, bool(sess.is_private)
    if umo == "replay:sandbox":
        # The console's unsaved group simulation has no live group profile or private-chat bypass.
        return "", False
    saved = scheduler.store.get_session(umo)
    group_id = str((saved or {}).get("group_id") or scope.actual_group(umo))
    if scope.private_key(umo):
        return "", True
    return group_id, _is_private_umo(umo, group_id)


def _json_safe(val: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return str(val)[:200]
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val[:400]
    if isinstance(val, dict):
        return {str(k): _json_safe(v, depth=depth + 1) for k, v in list(val.items())[:24]}
    if isinstance(val, (list, tuple, set)):
        return [_json_safe(x, depth=depth + 1) for x in list(val)[:16]]
    return str(val)[:200]


def sanitize_history_window(history: list[dict[str, Any]] | None, *, limit: int = 12) -> list[dict[str, Any]]:
    """Produce a compact JSON-serializable last-N history snapshot at decision time."""
    out: list[dict[str, Any]] = []
    for row in list(history or ())[-max(1, min(limit, 12)) :]:
        if not isinstance(row, dict):
            continue
        ts_raw = row.get("timestamp", 0.0)
        try:
            ts = float(ts_raw) if ts_raw is not None else 0.0
        except (TypeError, ValueError, OverflowError):
            ts = 0.0
        if not 0 < ts < 10**14:
            ts = 0.0
        out.append(
            {
                "id": str(row.get("id") or row.get("msg_id") or ""),
                "user_id": str(row.get("user_id") or ""),
                "sender_name": str(row.get("sender_name") or row.get("user_id") or ""),
                "text": str(row.get("text") or "")[:300],
                "is_bot": bool(row.get("is_bot")),
                "reply_to_id": str(row.get("reply_to_id") or row.get("quote_id") or ""),
                "topic_id": str(row.get("topic_id") or ""), "thread_id": str(row.get("thread_id") or ""),
                "timestamp": ts,
            }
        )
    return out


def summarize_plugin_decision_blocks(dec_input: DecisionInput) -> dict[str, Any]:
    """Summarize `before_decision_context` outputs (`context_blocks` + `extra`) for replay/audit."""
    summary: dict[str, Any] = {}
    if isinstance(dec_input.context_blocks, dict):
        for k, v in dec_input.context_blocks.items():
            if v is not None:
                summary[str(k)] = _json_safe(v)
    if isinstance(dec_input.extra, dict):
        for k, v in dec_input.extra.items():
            if v is not None and str(k) not in summary:
                summary[str(k)] = _json_safe(v)
    return summary


def should_capture_snapshot(
    dec_input: DecisionInput,
    decision: ParticipationDecision,
    *,
    action_override: str = "",
) -> bool:
    """Capture ALL reply/wait/ambient_self_skip turns + boundary/question/quote/@ or 25% sampled ignore turns."""
    eff_action = (action_override or decision.action or "ignore").strip().lower()
    if eff_action in {"reply", "acknowledge", "clarify", "close", "wait", "ambient_self_skip"}:
        return True
    if decision.should_reply:
        return True
    # Boundary ignore checks
    if decision.join_probability >= 0.35 or decision.reason in _BOUNDARY_REASONS:
        return True
    meta = dec_input.metadata if isinstance(dec_input.metadata, dict) else {}
    has_quote = bool(
        meta.get("reply_to_id")
        or meta.get("reply_to_sender_id")
        or meta.get("reply_sender_id")
        or meta.get("reply_to_text")
        or meta.get("reply_text")
    )
    has_at = bool(dec_input.explicit_mention or meta.get("mentioned_ids") or meta.get("at_all"))
    if has_quote or has_at or dec_input.explicit_reply_to_bot or dec_input.vocative_mention:
        return True
    if _QUESTION_RE.search(dec_input.text or ""):
        return True
    # Deterministic ~25% sample for plain ignore chatter
    digest = zlib.crc32(f"{dec_input.umo}:{dec_input.msg_id}:{dec_input.text[:40]}".encode("utf-8", "ignore"))
    return (digest % 4) == 0


def capture_decision_snapshot(
    scheduler: CoreDialogueScheduler,
    dec_input: DecisionInput,
    decision: ParticipationDecision,
    *,
    action_override: str = "",
    force: bool = False,
    shadow: bool = False,
) -> int:
    """Persist a decision snapshot if eligible; returns new `decision_id` or 0 if skipped."""
    if not force and not should_capture_snapshot(dec_input, decision, action_override=action_override):
        return 0
    meta = dec_input.metadata if isinstance(dec_input.metadata, dict) else {}
    from ..sdk.member_preferences import excluded_users
    blocked = excluded_users(dec_input.umo, hub=getattr(scheduler, "hub", None))
    participants = {dec_input.user_id, str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "")}
    if blocked:
        participants.update(meta.get("speaker_ids") or ())
        participants.update(str(r.get("user_id", "")) for r in dec_input.recent_history or [] if isinstance(r, dict))
        if participants & blocked:
            return 0
    eff_action = (action_override or ("reply" if decision.should_reply else decision.action) or "ignore").strip()
    dec_dict = decision.to_dict()
    dec_dict["routing"] = dec_input.routing.to_dict()
    if dec_input.group_id and not dec_input.is_private:
        if shadow:
            dec_dict["delivery_status"] = "shadow"
        elif decision.should_reply and not action_override:
            dec_dict["delivery_status"] = "pending"
        else:
            dec_dict["delivery_status"] = "silent"
        dec_dict["graph"] = {**dec_input.routing.trace, "version": 1, "persona_id": dec_input.persona_id}
        if meta.get("speaker_ids"):
            dec_dict["graph"]["speaker_ids"] = meta["speaker_ids"]
        sess = getattr(scheduler, "_sessions", {}).get(dec_input.umo)
        if bot_id := getattr(sess, "bot_id", ""):
            dec_dict["graph"]["bot_id"] = bot_id
        if meta.get("at_all"):
            dec_dict["graph"]["at_all"] = True
    if action_override:
        dec_dict["action"] = eff_action
        if eff_action == "ambient_self_skip":
            dec_dict["should_reply"] = False
            dec_dict["reason"] = "ambient_self_skip"
    return scheduler.store.record_decision_snapshot(
        umo=dec_input.umo,
        msg_id=dec_input.msg_id,
        user_id=dec_input.user_id,
        sender_name=dec_input.sender_name,
        trigger_text=dec_input.text,
        reply_to_id=str(meta.get("reply_to_id") or ""),
        reply_to_sender_id=str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or ""),
        reply_to_sender_name=str(meta.get("reply_to_sender_name") or meta.get("reply_sender_name") or ""),
        reply_to_text=str(meta.get("reply_to_text") or meta.get("reply_text") or ""),
        explicit_mention=dec_input.explicit_mention,
        explicit_reply_to_bot=dec_input.explicit_reply_to_bot,
        mentioned_ids=list(meta.get("mentioned_ids") or ()),
        history_window=sanitize_history_window(dec_input.recent_history, limit=12),
        vibe_mode=dec_input.vibe_mode.value,
        mpm=float(getattr(dec_input.telemetrics, "mpm", 0.0) or 0.0),
        plugin_decision_blocks=summarize_plugin_decision_blocks(dec_input),
        decision_json=dec_dict,
        action=eff_action,
    )


def _replay_ambient(inp: DecisionInput, config: dict[str, Any], *, direct: bool) -> str:
    """Use only recorded counters. A missing interval says nothing about the last ambient reply."""
    rhythm = inp.context_blocks.get("rhythm_state")
    if not isinstance(rhythm, dict):
        rhythm = {}
    join, conf = rhythm.pop("join_delta", None), rhythm.pop("conf_delta", None)
    if direct or inp.ongoing_bot_thread:
        return ""
    if config["homeostatic_pacing_enabled"] and inp.presence_knob != "ghost":
        if type(join) in (int, float) and -0.12 <= join <= 0.20:
            inp.homeostatic_join_delta = rhythm["join_delta"] = join
        if type(conf) in (int, float) and -0.08 <= conf <= 0.10:
            inp.homeostatic_conf_delta = rhythm["conf_delta"] = conf
    elapsed = rhythm.get("seconds_since_ambient_reply")
    count = rhythm.get("ambient_replies_last_min")
    pending = rhythm.get("ambient_pending")
    tier = "lively" if inp.presence_knob == "lively" else "sensible"
    return room_rhythm.ambient_block_reason(
        presence_knob=inp.presence_knob,
        elapsed=elapsed if type(elapsed) in (int, float) and 0 <= elapsed < float("inf") else None,
        recent_count=count if type(count) is int and count >= 0 else 0,
        pending=pending if type(pending) is int and pending > 0 else 0,
        cooldown=config["ambient_cooldown_seconds"], budget=config[f"ambient_budget_per_minute_{tier}"],
    )


async def _evaluate_side(
    scheduler: CoreDialogueScheduler, *, cfg_map: dict[str, Any], text: str, umo: str,
    user_id: str, sender_name: str, mode: GroupChatMode, tm: RoomTelemetrics,
    history: list[dict[str, Any]], bot_id: str, group_id: str, is_private: bool, sample_reply: str,
    rebuild: bool = False, reply_meta: dict[str, Any] | None = None,
    plugin_blocks: dict[str, Any] | None = None, stored_route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    presence = str(cfg_map.get("presence_knob") or "sensible").strip().lower()
    if presence not in {"ghost", "sensible", "lively"}:
        presence = "sensible"
    shadow_mode = bool(cfg_map.get("shadow_mode", False))
    bot_names = tuple(str(x) for x in (cfg_map.get("bot_names") or ()) if str(x).strip())
    sess = scheduler._sessions.get(umo)
    meta = deepcopy(reply_meta or {})

    routing = replay_direction(meta, stored_route, bot=bot_id, names=bot_names, text=text, rebuild=rebuild)
    is_direct_tail = routing.explicit_mention or routing.explicit_reply_to_bot or routing.vocative_mention or is_private
    ctx_blocks = deepcopy(plugin_blocks or {})
    inp = DecisionInput(
        umo=umo, group_id=group_id, user_id=user_id, sender_name=sender_name or user_id,
        text=text, msg_id=meta.pop("_historical_msg_id", "replay_msg"), is_private=is_private,
        persona_id=meta.pop("_historical_persona", sess.persona_id if sess is not None else ""),
        vibe_mode=mode, telemetrics=deepcopy(tm), routing=routing, recent_history=deepcopy(history),
        explicit_mention=routing.explicit_mention, explicit_reply_to_bot=routing.explicit_reply_to_bot,
        vocative_mention=routing.vocative_mention, ongoing_bot_thread=routing.ongoing_bot_thread,
        presence_knob=presence, bot_names=bot_names, metadata=meta,
        context_blocks=ctx_blocks, extra=dict(ctx_blocks),
    )
    block = _replay_ambient(inp, cfg_map, direct=is_direct_tail)
    decision = private_boundary_decision(inp.text, inp.msg_id) if inp.is_private else None
    decision = decision or peer_decision(inp)
    if decision is None:
        temp_decider = scheduler.decider.for_replay(cfg_map)
        decision = await scheduler._invoke_slot(
            "chat.decider", lambda handler: handler(deepcopy(inp)), lambda raw: coerce_decision(raw, inp.msg_id),
            lambda: temp_decider(inp),
        )
    dec_dict = decision.to_dict()
    block = block or conversation.keep_quiet(inp, decision, cfg_map)
    if block and decision.should_reply:
        dec_dict.update(should_reply=False, action="ignore", state="observing", reason=block,
                        goal=ACTION_GOALS_ZH["ignore"], wait_for_completion=False)

    base = float(cfg_map.get("_base_debounce", cfg_map.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS)))
    extended = float(cfg_map.get("debounce_extended_cooldown", DEFAULT_EXTENDED_COOLDOWN))
    buffer = DebounceBuffer(base_cooldown=base, extended_cooldown=extended if extended > base else base + 1.5,
                            direct_tail_seconds=float(cfg_map.get("direct_tail_seconds", DEFAULT_DIRECT_TAIL_SECONDS)),
                            max_cap=float(cfg_map.get("debounce_max_cap", DEFAULT_DEBOUNCE_MAX_CAP)))
    call = match_bot_call(text, bot_names) if routing.vocative_mention else ""
    clause = buffer.addressed_clause(text, call, routing.explicit_mention)
    incomplete = buffer.detector.is_incomplete(text) or (is_direct_tail and buffer.detector.is_incomplete(clause))
    debounce_s = buffer.planned_wait(text, direct=is_direct_tail, incomplete=incomplete, bot_call=call, clause=clause,
                                    base_cooldown=cfg_map.get("debounce_seconds"))
    debounce_ms = int(round(max(0.0, debounce_s) * 1000))
    cps = max(1.0, float(cfg_map.get("chars_per_second", DEFAULT_CHARS_PER_SECOND)))
    max_frags = max(1, min(10, int(cfg_map.get("max_fragments", DEFAULT_MAX_REPLY_FRAGMENTS))))
    max_chars = max(30, min(500, int(cfg_map.get("max_fragment_chars", DEFAULT_MAX_FRAGMENT_CHARS))))
    temp_pacer = BuiltinPacer(
        style_shaper=StyleShaper(strip_markdown_in_banter=bool(cfg_map.get("strip_markdown_in_banter", True))),
        chars_per_second=cps,
        base_thinking_delay=max(0.0, float(cfg_map.get("base_thinking_delay", DEFAULT_BASE_THINKING_DELAY))),
        inter_burst_interval=max(0.0, float(cfg_map.get("inter_burst_interval", DEFAULT_INTER_BURST_INTERVAL))),
        max_fragments=max_frags,
        max_fragment_chars=max_chars,
        private_delay_scale=float(cfg_map.get("private_delay_scale", DEFAULT_PRIVATE_DELAY_SCALE)),
    )

    timeline: list[dict[str, Any]] = []
    total_ms = debounce_ms
    if dec_dict["should_reply"] and not shadow_mode:
        plan = temp_pacer(
            text=sample_reply,
            mode=mode,
            input_text=text,
            mpm=tm.mpm,
            target_length=decision.length,
            is_private=is_private,
            delay_scale=decision.delay_scale,
            rhythm=reply_rhythm(inp, decision) if cfg_map.get("pace_align_enabled", True) else None,
        )
        for seg in plan.segments:
            delay_ms = int(round(seg.delay_seconds * 1000))
            typing_ms = int(round((len(seg.text) / cps) * 1000))
            total_ms += delay_ms
            timeline.append({"text": seg.text, "delay_ms": delay_ms, "typing_ms": typing_ms})

    return {
        "decision": dec_dict,
        "routing": routing.to_dict(),
        "shadow_blocked": bool(dec_dict["should_reply"] and shadow_mode),
        "debounce_ms": debounce_ms,
        "timeline": timeline,
        "total_ms": total_ms,
    }


def _parse_vibe_mode(raw: str, fallback: GroupChatMode) -> GroupChatMode:
    clean = str(raw or "").strip().lower()
    if not clean:
        return fallback
    try:
        return GroupChatMode(clean)
    except ValueError:
        return fallback


def _extract_counterfactual_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    for key in ("override_reply_to_sender_id", "override_reply_to_sender_name", "override_reply_to_text", "override_vibe_mode"):
        if key in payload and payload[key] is not None:
            overrides[key] = str(payload[key]).strip()
    for key in ("override_explicit_reply_to_bot", "override_explicit_mention"):
        if key in payload and payload[key] is not None:
            overrides[key] = _coerce_bool(payload[key], False)
    return overrides


async def run_turn_replay(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    """Side-by-side historical/counterfactual replay + segmented pacing timeline."""
    from .console_ops import get_config_schema_manager, load_full_core_config

    text = str(payload.get("text") or "").strip()
    umo = str(payload.get("umo") or "").strip()
    user_id = str(payload.get("user_id") or "tester").strip()
    sender_name = str(payload.get("sender_name") or user_id).strip()
    decision_id = payload.get("decision_id")

    snapshot: dict[str, Any] | None = None
    from_historical = False
    base_reply_meta: dict[str, Any] = {}
    plugin_blocks: dict[str, Any] | None = None
    history: list[dict[str, Any]] | None = None
    mode: GroupChatMode | None = None
    tm: RoomTelemetrics | None = None
    explicit_mention = bool(payload.get("explicit_mention", False))
    explicit_reply = bool(payload.get("explicit_reply_to_bot", False))

    if decision_id is not None and str(decision_id).strip() != "":
        try:
            did = int(decision_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("'decision_id' 必须为整数。") from exc
        snap_row = scheduler.store.get_decision_snapshot(did)
        if snap_row is not None:
            snapshot = snap_row
            from_historical = True
            if umo and umo != snap_row["umo"]:
                raise ValueError("历史快照不允许移到其他会话回放。")
            text = text or str(snap_row.get("trigger_text") or "")
            umo = umo or str(snap_row.get("umo") or "")
            user_id = str(snap_row.get("user_id") or user_id)
            sender_name = str(snap_row.get("sender_name") or user_id)
            history = list(snap_row.get("history_window") or ())
            mode = _parse_vibe_mode(str(snap_row.get("vibe_mode") or ""), GroupChatMode.CHILL_FADE)
            tm = RoomTelemetrics(mpm=float(snap_row.get("mpm") or 0.0), sample_size=max(1, len(history)))
            explicit_mention = bool(snap_row.get("explicit_mention", False))
            explicit_reply = bool(snap_row.get("explicit_reply_to_bot", False))
            blocks = snap_row.get("plugin_decision_blocks")
            plugin_blocks = blocks if isinstance(blocks, dict) else {}
            graph = (snap_row.get("decision_json") or {}).get("graph") or {}
            base_reply_meta = {
                "_historical_persona": str(graph.get("persona_id") or ""),
                "_historical_msg_id": str(snap_row.get("msg_id") or "replay_msg"),
                "at_all": bool(graph.get("at_all")),
                "reply_to_id": str(snap_row.get("reply_to_id") or ""),
                "mentioned_ids": list(snap_row.get("mentioned_ids") or ()),
            }
            for field in ("sender_id", "sender_name", "text"):
                base_reply_meta[f"reply_to_{field}"] = base_reply_meta[f"reply_{field}"] = str(snap_row.get(f"reply_to_{field}") or "")
            if isinstance(graph.get("speaker_ids"), list):
                base_reply_meta["speaker_ids"] = graph["speaker_ids"]
        elif not text:
            row = scheduler.store.fetchone("SELECT * FROM decision_log WHERE id = ?", (did,))
            if row is None:
                raise KeyError(f"未找到决策记录 #{decision_id}。")
            umo = umo or str(row.get("umo") or "")
            user_id = str(row.get("user_id") or user_id)
            sess_ref = scheduler._sessions.get(umo)
            node = sess_ref.dag.nodes.get(str(row.get("msg_id") or "")) if sess_ref else None
            if node is not None:
                text, from_historical = node.text, True
                sender_name = node.sender_name or user_id
            else:
                text = f"[历史消息 {row.get('msg_id', '')}]"

    if not text:
        raise ValueError("回放消息 'text' 不能为空。")
    umo = umo or "replay:sandbox"
    sess = scheduler._sessions.get(umo)
    if mode is None:
        fallback_mode = scheduler.vibe.get_mode(umo) if sess else GroupChatMode.CHILL_FADE
        mode = _parse_vibe_mode(str(payload.get("vibe_mode") or ""), fallback_mode)
    if tm is None:
        tm = scheduler.vibe.get_telemetrics(umo) if sess else RoomTelemetrics(mpm=6.0, sample_size=4)
    if history is None:
        history = [
            {"id": n.msg_id, "user_id": n.user_id, "sender_name": n.sender_name, "text": n.text[:240], "is_bot": n.is_bot}
            for n in (sess.dag.get_recent_nodes(8) if sess else ())
        ]

    sample_reply = str(payload.get("sample_reply") or "收到啦，这边刚看了一下上下文。我觉得这个方向挺靠谱的，晚点我们再补一下细节就好。").strip()
    group_id, is_private = _replay_scope(scheduler, umo, sess)
    current_cfg = load_full_core_config(scheduler)
    base_debounce = current_cfg["debounce_seconds"]
    if not is_private and group_id:
        current_cfg.update(scope.profile(scheduler.get_group_profiles(), group_id, umo)[0])
    draft_patch = payload.get("draft_config") if isinstance(payload.get("draft_config"), dict) else {}
    draft_cfg = get_config_schema_manager().merge_patch(current_cfg, draft_patch)
    current_cfg["_base_debounce"] = base_debounce
    if "debounce_seconds" not in draft_patch:
        draft_cfg["_base_debounce"] = base_debounce

    overrides = _extract_counterfactual_overrides(payload)
    draft_mode = _parse_vibe_mode(overrides.get("override_vibe_mode", ""), mode)
    bot_id = bot_identity(snapshot or {}, sess)
    normalize_anchors(base_reply_meta, bot_id, explicit_mention, explicit_reply)
    draft_meta, rebuild = override_anchors(base_reply_meta, overrides, bot_id)
    recorded = (snapshot or {}).get("decision_json") or {}
    stored_route = recorded.get("routing")
    if snapshot and (text != snapshot.get("trigger_text") or umo != snapshot.get("umo")):
        stored_route = None
    if stored_route and not is_private:
        stored_route = {**stored_route, "recipient": (recorded.get("graph") or {}).get("recipient")}
    common = dict(
        text=text, umo=umo, group_id=group_id, is_private=is_private, user_id=user_id, sender_name=sender_name,
        tm=tm, history=history, bot_id=bot_id, sample_reply=sample_reply, plugin_blocks=plugin_blocks,
        stored_route=stored_route,
    )
    cur_res = await _evaluate_side(scheduler, cfg_map=current_cfg, mode=mode, reply_meta=base_reply_meta, **common)
    draft_res = await _evaluate_side(
        scheduler, cfg_map=draft_cfg, mode=draft_mode, reply_meta=draft_meta, rebuild=rebuild, **common,
    )
    changed = (
        cur_res["routing"] != draft_res["routing"]
        or cur_res["shadow_blocked"] != draft_res["shadow_blocked"]
        or cur_res["decision"]["should_reply"] != draft_res["decision"]["should_reply"]
        or cur_res["decision"]["action"] != draft_res["decision"]["action"]
        or cur_res["decision"].get("reason") != draft_res["decision"].get("reason")
        or cur_res["debounce_ms"] != draft_res["debounce_ms"]
        or len(cur_res["timeline"]) != len(draft_res["timeline"])
        or cur_res["total_ms"] != draft_res["total_ms"]
    )
    show_text = privacy.show_messages(scheduler)
    if not show_text and from_historical:
        cur_res, draft_res = privacy.replay_side(cur_res), privacy.replay_side(draft_res)
        overrides = {k: v for k, v in overrides.items() if k not in {"override_reply_to_text", "override_reply_to_sender_name"}}
        base_reply_meta = {**base_reply_meta, "reply_to_sender_name": ""}
    snapshot = privacy.project(snapshot, show_text)
    display_text = text if (show_text or not from_historical) else f"[正文已隐藏 · {len(text)}字]"
    return {
        "input": {
            "text": display_text,
            "umo": umo,
            "vibe_mode": mode.value,
            "explicit_mention": explicit_mention,
            "explicit_reply_to_bot": explicit_reply,
            "reply_to_sender_id": base_reply_meta.get("reply_to_sender_id", ""),
            "reply_to_sender_name": base_reply_meta.get("reply_to_sender_name", ""),
            "reply_to_text": base_reply_meta.get("reply_to_text", "") if (show_text or not from_historical) else "",
        },
        "current": cur_res,
        "draft": draft_res,
        "changed": changed,
        "snapshot": snapshot,
        "counterfactual_overrides": overrides,
        "historical_routing": bool(stored_route),
        "evaluation": "current_config_on_snapshot" if snapshot else "live_or_synthetic",
        "historical_decision": (snapshot or {}).get("decision_json") if snapshot else None,
    }


def query_decision_snapshots(
    scheduler: CoreDialogueScheduler, *, umo: str = "", action: str = "", label: str = "", limit: int = 50
) -> dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    items = scheduler.store.list_decision_snapshots(umo=umo, action=action, label=label, limit=lim)
    counts = scheduler.store.count_decision_snapshot_labels(umo=umo, action=action)
    return {
        "items": [privacy.project(row, privacy.show_messages(scheduler)) for row in items],
        "content_hidden": not privacy.show_messages(scheduler),
        "total": len(items),
        "label_counts": counts,
        "participation_archive": read_archive(scheduler.store, umo, action=action),
        "allowed_labels": list(ALLOWED_DECISION_LABELS),
    }


def get_decision_snapshot_detail(scheduler: CoreDialogueScheduler, decision_id: Any) -> dict[str, Any]:
    try:
        did = int(decision_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("'decision_id' 必须为整数。") from exc
    snap = scheduler.store.get_decision_snapshot(did)
    if snap is None:
        raise KeyError(f"未找到决策快照 #{did}。")
    snap["graph_review"],snap["graph_review_revision"] = review_state(scheduler.store, snap)
    return {"snapshot": privacy.project(snap, privacy.show_messages(scheduler))}


def label_decision_snapshot_op(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    raw_id = payload.get("decision_id")
    try:
        did = int(raw_id)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("'decision_id' 必须为整数。") from exc
    label = str(payload.get("label") or "").strip()
    if label and label not in ALLOWED_DECISION_LABELS:
        raise ValueError("请选择有效的决策标签。")
    note = str(payload.get("label_note") or "").strip()
    # A hidden note cannot be round-tripped by the UI. Keep it until the label is cleared.
    with scheduler.store.transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        if label and not note and not privacy.show_messages(scheduler):
            note = (scheduler.store.get_decision_snapshot(did) or {}).get("label_note", "")
        updated = scheduler.store.label_decision_snapshot(did, label=label, label_note=note if label else "")
    if updated is None:
        raise KeyError(f"未找到决策快照 #{did}。")
    return {"ok": True, "snapshot": privacy.project(updated, privacy.show_messages(scheduler))}


def export_decision_snapshots(
    scheduler: CoreDialogueScheduler,
    *,
    umo: str = "",
    action: str = "",
    label: str = "",
    labeled_only: bool = False,
    limit: int = 500,
    include_content: bool = False,
) -> dict[str, Any]:
    lim = max(1, min(int(limit), 2000))
    visible = include_content is True and bool(umo.strip()) and privacy.show_messages(scheduler)
    items = scheduler.store.list_decision_snapshots(
        umo=umo, action=action, label=label, labeled_only=labeled_only, limit=lim
    )
    return {
        "items": [privacy.project(row, visible) for row in items],
        "content_hidden": not visible,
        "total": len(items),
        "exported_at": time.time(),
        "participation_archive": read_archive(scheduler.store, umo, action=action, label=label, limit=lim),
    }
