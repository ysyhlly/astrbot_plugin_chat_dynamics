"""Decision prompt/state serialization, strict closed-vocabulary parser, and policy floor mapping."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from ..defaults import (
    ACTION_CRITERIA,
    ACTION_GOALS_ZH,
    ACTIONS,
    COMPLETION_CRITERIA,
    COMPLETION_INSTRUCTIONS,
    DEFAULT_CALIBRATED_AMBIENT_ENABLED,
    DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
    DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
    DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
    DEFAULT_DECISION_PROMPT,
    DEFAULT_JOIN_FLOOR,
    LENGTH_CRITERIA,
    LENGTHS,
    MAX_DECISION_OUTPUT_CHARS,
    MAX_DECISION_REQUEST_CHARS,
    MAX_PERSONA_CONTEXT_CHARS,
    PRESENCE_THRESHOLDS,
    REASON_CRITERIA,
    REASONS,
    STATE_CRITERIA,
    STATES,
)
from ..models import DecisionInput, ParticipationDecision
from .graph import unwrap_fenced_json
from .recipient_candidates import addresses_room
from .topic_state import ending

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)(api[_-]?key|authorization|x-api-key|access[_-]?token|secret|token)(\s*[:=]\s*[\"']?)[^\s\"',;{}]+([\"']?)"),
        r"\1\2[REDACTED]\3",
    ),
)

_IMAGE_TAG_RE = re.compile(r"\[(?:图片|表情|动画表情|贴纸|视频|语音|文件|合并转发)[^\]]*\]")
_OPEN_QUESTION = re.compile(r"[?？]|求助|请教|求推荐|有没有人|有谁|怎么|为何|为什么|咋办|(?:吗|呢)[啊呀~～。！!]*$")
_SPEAKER_PREFIX_RE = re.compile(r"(?m)^\[[^\]]{1,32}\]:\s*")
_LEGACY_TIMING_SUMMARY = re.compile(r"^近\d+次发言误插话/冷场率 [^｜]*｜?")
_FEEDBACK_FIELDS = frozenset({"ambient_feedback", "timing_miss_rate", "timing_miss_count", "cold_room_rate", "cold_room_count"})
_TRIVIAL_AMBIENT_RE = re.compile(
    r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$",
    re.IGNORECASE,
)

__all__ = [
    "build_decision_questions",
    "build_decision_state",
    "clean_ambient_text",
    "directed_elsewhere",
    "is_public_turn",
    "is_substantive_ambient_text",
    "map_answers_to_decision",
    "parse_decision_answers",
    "peer_decision",
    "public_invitation",
    "sanitize_error_detail",
]


def clean_ambient_text(text: str) -> str:
    """Strip image tags and multi-speaker prefixes to expose substantive text."""
    stripped = _SPEAKER_PREFIX_RE.sub("", text or "")
    stripped = _IMAGE_TAG_RE.sub("", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def is_substantive_ambient_text(text: str, *, min_chars: int = 4) -> bool:
    """Return True when cleaned ambient text is non-trivial and meets `min_chars`."""
    clean = clean_ambient_text(text)
    if len(clean) < max(1, int(min_chars)):
        return False
    return any(not _TRIVIAL_AMBIENT_RE.fullmatch(word) for word in clean.split())


def directed_elsewhere(inp: DecisionInput) -> bool:
    """Treat platform anchors and corroborated peer answers as stronger than a participation vote."""
    route = inp.routing
    if inp.is_private or inp.explicit_mention or inp.explicit_reply_to_bot:
        return False
    if route.explicit_mention or route.explicit_reply_to_bot:
        return False
    if inp.metadata.get("mentioned_ids") or route.reason in {"rule_peer_vocative", "rule_explicit_mention"}:
        return True
    author = inp.metadata.get("reply_to_sender_id") or inp.metadata.get("reply_sender_id")
    if author and str(author) != inp.user_id:
        return True
    if route.bot_is_addressee or not route.addressee_ids:
        return False
    if route.reason in {"rule_recent_peer_exchange", "recipient_pair"}:
        return False
    if route.reason == "rule_explicit_quote" or route.addressee_confidence >= 0.85:
        return True
    recipient = route.trace.get("recipient") or {}
    return bool(route.reason in {"recipient_exchange", "recipient_answer"} and isinstance(recipient, dict)
                and recipient.get("evidence"))


def peer_decision(inp: DecisionInput) -> ParticipationDecision | None:
    if not directed_elsewhere(inp):
        return None
    return ParticipationDecision(
        False, "ignore", "observing", "brief", "other_recipient",
        inp.routing.addressee_confidence or 1.0, 0.0, inp.msg_id, "builtin:rule", ACTION_GOALS_ZH["ignore"],
    )


def public_invitation(inp: DecisionInput) -> bool:
    """A public question, invitation or a current match to a declared interest."""
    text = clean_ambient_text(inp.text)
    return bool(addresses_room(text) or _OPEN_QUESTION.search(text) or inp.context_blocks.get("agency"))


def is_public_turn(inp: DecisionInput) -> bool:
    """Only ordinary group topics can build up or receive an ambient adjustment."""
    route = inp.routing
    if (inp.is_private or inp.presence_knob not in {"sensible", "lively"} or inp.explicit_mention
            or inp.explicit_reply_to_bot or inp.vocative_mention or inp.ongoing_bot_thread or route.bot_is_addressee
            or route.explicit_mention or route.explicit_reply_to_bot or route.ongoing_bot_thread or route.vocative_mention):
        return False
    if route.reason == "recipient_self" or route.trace.get("quote") or route.trace.get("at_all"):
        return False
    if any(inp.metadata.get(k) for k in ("at_all", "mentioned_ids", "reply_to_id", "reply_to_sender_id",
                                         "reply_sender_id", "reply_to_text", "reply_text")):
        return False
    if route.addressee_ids and route.reason not in {"recipient_pair", "rule_recent_peer_exchange"}:
        return False
    if route.addressee_ids and not public_invitation(inp):
        return False
    return is_substantive_ambient_text(inp.text) and not ending(clean_ambient_text(inp.text))


def sanitize_error_detail(exc: BaseException, *, max_len: int = 240) -> str:
    """Format a concise, single-line error summary with credentials/tokens redacted."""
    parts = [str(exc).strip()]
    for attr in ("body", "response_text", "detail"):
        extra = getattr(exc, attr, None)
        if isinstance(extra, (bytes, bytearray)):
            extra = extra.decode("utf-8", errors="replace")
        if isinstance(extra, str) and extra.strip() and extra.strip() not in parts[0]:
            parts.append(extra.strip())
    text = " | ".join(p for p in parts if p) or type(exc).__name__
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def build_decision_questions(
    *, include_completion: bool = True, completion_only: bool = False
) -> dict[str, dict[str, Any]]:
    """Closed-vocabulary question schema shared by both Jev and LLM backends."""
    comp_q = {"type": "choice", "instructions": COMPLETION_INSTRUCTIONS, "criteria": COMPLETION_CRITERIA}
    if completion_only:
        return {"completion": comp_q}
    qs: dict[str, dict[str, Any]] = {"completion": comp_q} if include_completion else {}
    qs.update({
        "join": {"type": "noul", "instructions": "Probability this participant should join and reply now."},
        "action": {"type": "choice", "instructions": "Choose conversational action.", "criteria": ACTION_CRITERIA},
        "state": {"type": "choice", "instructions": "Choose resulting interaction state.", "criteria": STATE_CRITERIA},
        "length": {"type": "choice", "instructions": "Choose target reply length.", "criteria": LENGTH_CRITERIA},
        "reason": {"type": "choice", "instructions": "Choose primary decision reason.", "criteria": REASON_CRITERIA},
    })
    return qs


def _bound_persona_context(context_blocks: dict[str, Any], *, max_chars: int = MAX_PERSONA_CONTEXT_CHARS) -> Any:
    """Serialize ``context_blocks`` into a compact JSON-safe value capped to <= ``max_chars`` when JSON-encoded."""
    encoded = json.dumps(context_blocks, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded) <= max_chars:
        return json.loads(encoded)
    budget = max(0, max_chars - 5)
    candidate = (encoded[:budget].rstrip() + "...") if budget > 0 else ""
    while candidate and len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))) > max_chars:
        overflow = len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))) - max_chars
        budget = max(0, budget - max(1, overflow))
        candidate = (encoded[:budget].rstrip() + "...") if budget > 0 else ""
    return candidate


def _slim_routing(routing: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if routing.addressee_ids:
        out["to"] = list(routing.addressee_ids)
        out["to_conf"] = round(routing.addressee_confidence, 2)
    for attr, key in (
        ("bot_is_addressee", "to_bot"),
        ("explicit_mention", "at_bot"),
        ("vocative_mention", "called"),
        ("explicit_reply_to_bot", "reply_bot"),
        ("ongoing_bot_thread", "ongoing"),
    ):
        if getattr(routing, attr, False):
            out[key] = True
    if routing.topic_id:
        out["topic"] = routing.topic_id
    if routing.reason and routing.reason != "rule_default":
        out["reason"] = routing.reason
    return out


def _compact_history(rows: list[dict[str, Any]], *, limit: int = 8) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in list(rows or ())[-limit:]:
        if not isinstance(row, dict):
            continue
        txt = str(row.get("text") or "").strip()[:200]
        if not txt:
            continue
        item: dict[str, Any] = {"u": str(row.get("sender_name") or row.get("user_id") or "user")[:24], "t": txt}
        if row.get("is_bot"):
            item["bot"] = True
        out.append(item)
    return out


def build_decision_state(inp: DecisionInput, *, decision_prompt: str = DEFAULT_DECISION_PROMPT) -> dict[str, Any]:
    """Build slimmed, bounded JSON state payload for Jev / LLM participation judgment."""
    conv: dict[str, Any] = {
        "author": f"{inp.sender_name or inp.user_id}({inp.user_id})" if inp.sender_name and inp.sender_name != inp.user_id else inp.user_id,
        "text": inp.text[:1200],
    }
    meta = inp.metadata if isinstance(inp.metadata, dict) else {}
    q_sid = str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "").strip()
    q_sname = str(meta.get("reply_to_sender_name") or meta.get("reply_sender_name") or "").strip()
    q_text = str(meta.get("reply_to_text") or meta.get("reply_text") or "").strip()[:180]
    if q_sid or q_text:
        conv["quote"] = {k: v for k, v in (("to_id", q_sid), ("to_name", q_sname), ("text", q_text)) if v}
    if mentions := [str(m).strip() for m in (meta.get("mentioned_ids") or ()) if str(m).strip()]:
        conv["mentions"] = mentions[:8]
    if meta.get("at_all"):
        conv["at_all"] = True
    # Keep conversation & routing first so short-window (512-token) classifiers never truncate recipient/text cues.
    conv["history"] = _compact_history(inp.recent_history, limit=8)
    state: dict[str, Any] = {
        "conversation": conv,
        "routing": _slim_routing(inp.routing),
        "policy": inp.presence_knob,
        "vibe": inp.vibe_mode.value,
        "mpm": round(float(getattr(inp.telemetrics, "mpm", 0.0) or 0.0), 1),
    }
    if inp.persona_id:
        state["persona_id"] = inp.persona_id
    if inp.previous_state and inp.previous_state != "observing":
        state["prev_state"] = inp.previous_state
    merged_ctx: dict[str, Any] = {}
    if isinstance(inp.context_blocks, dict):
        for k, v in inp.context_blocks.items():
            # Replay merges extra into context_blocks. Keep feedback in the audit record only,
            # otherwise a single cold-room observation can be counted again by the model.
            if k in _FEEDBACK_FIELDS:
                continue
            if k == "memory_signals" and isinstance(v, str):
                v = _LEGACY_TIMING_SUMMARY.sub("", v)
            if k in {"memory_signals", "rhythm_state"} and isinstance(v, dict):
                v = {key: value for key, value in v.items() if key not in _FEEDBACK_FIELDS
                     and key not in {"adaptive_join_delta", "join_delta", "conf_delta"}}
            if v is not None and v != "" and v != [] and v != {}:
                merged_ctx[str(k)] = v
    if isinstance(inp.extra, dict):
        for ek in ("familiarity", "steam_playing"):
            if (ev := inp.extra.get(ek)) is not None and ev != "" and ev != [] and ev != {} and ek not in merged_ctx:
                merged_ctx[ek] = ev
    if merged_ctx:
        # Middleware finishes concurrently. Retain the compact agency cue even if the world card is large.
        if "agency" in merged_ctx:
            merged_ctx = {"agency": merged_ctx.pop("agency"), **merged_ctx}
        state["persona_context"] = _bound_persona_context(merged_ctx)
    state["decision_prompt"] = decision_prompt[:1000]
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    if len(raw) > MAX_DECISION_REQUEST_CHARS:
        state["conversation"]["history"] = _compact_history(inp.recent_history, limit=4)
        state["conversation"]["text"] = inp.text[:600]
    return state


def _unique_dict(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"Duplicate JSON key: {k}")
        out[k] = v
    return out


def parse_decision_answers(raw_output: str, questions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Strictly validate closed-vocabulary JSON answers; reject malformed output wholly."""
    if not isinstance(raw_output, str) or len(raw_output) > MAX_DECISION_OUTPUT_CHARS:
        raise ValueError("Decision output invalid or too large.")
    envelope = json.loads(unwrap_fenced_json(raw_output), object_pairs_hook=_unique_dict)
    if not isinstance(envelope, dict) or set(envelope) != {"answers"}:
        raise ValueError("Decision envelope must contain only 'answers'.")
    answers = envelope["answers"]
    required_keys = set(questions) - ({"completion"} if len(questions) > 1 else set())
    if not isinstance(answers, dict) or not set(answers).issubset(questions) or not required_keys.issubset(answers):
        raise ValueError("Decision answer keys mismatch declared questions.")

    validated: dict[str, dict[str, Any]] = {}
    for qid, spec in questions.items():
        if qid not in answers:
            continue
        ans = answers[qid]
        kind = spec["type"]
        if not isinstance(ans, dict) or ans.get("type") != kind:
            raise ValueError(f"Answer '{qid}' has wrong type.")
        if kind == "noul":
            prob = ans.get("noul")
            if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not math.isfinite(prob) or not 0.0 <= prob <= 1.0:
                raise ValueError(f"Invalid noul probability for '{qid}'.")
            validated[qid] = {"type": "noul", "noul": float(prob)}
        elif kind == "choice":
            criteria = set(spec["criteria"])
            choice = ans.get("choice")
            conf = ans.get("confidence")
            probs = ans.get("probabilities")
            if choice not in criteria:
                raise ValueError(f"Unknown choice '{choice}' for '{qid}'.")
            if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or not 0.0 <= conf <= 1.0:
                raise ValueError(f"Invalid confidence for '{qid}'.")
            if not isinstance(probs, dict) or set(probs) != criteria:
                raise ValueError(f"Probabilities keys mismatch for '{qid}'.")
            norm_probs: dict[str, float] = {}
            for k, v in probs.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                    raise ValueError(f"Invalid probability value for '{qid}.{k}'.")
                norm_probs[k] = float(v)
            if not math.isclose(sum(norm_probs.values()), 1.0, abs_tol=0.05):
                raise ValueError(f"Probabilities for '{qid}' do not sum to 1.")
            if norm_probs[choice] + 1e-6 < max(norm_probs.values()):
                raise ValueError(f"Choice '{choice}' contradicts probability distribution for '{qid}'.")
            validated[qid] = {
                "type": "choice",
                "choice": choice,
                "confidence": float(conf),
                "probabilities": norm_probs,
            }
    return validated


def map_answers_to_decision(
    answers: dict[str, dict[str, Any]],
    inp: DecisionInput,
    *,
    backend: str,
    join_floor: float | None = None,
    min_confidence: float | None = None,
    global_join_floor: float | None = None,
    calibrated_ambient_enabled: bool = DEFAULT_CALIBRATED_AMBIENT_ENABLED,
    calibrated_ambient_lively_floor: float = DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
    calibrated_ambient_sensible_floor: float = DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
    calibrated_ambient_quote_penalty: float = DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
) -> ParticipationDecision:
    """Convert validated closed-vocabulary answers into a ParticipationDecision with policy floors."""
    if peer := peer_decision(inp):
        return peer
    thresholds = PRESENCE_THRESHOLDS.get(inp.presence_knob, PRESENCE_THRESHOLDS["sensible"])
    eff_join = (
        (thresholds["join_floor"] if not inp.explicit_reply_to_bot else min(DEFAULT_JOIN_FLOOR, 0.55))
        if join_floor is None
        else float(join_floor)
    )
    eff_conf = thresholds["min_confidence"] if min_confidence is None else float(min_confidence)

    if not getattr(inp, "force_complete", False) and (comp := answers.get("completion")) is not None:
        comp_choice, comp_conf = str(comp["choice"]), float(comp["confidence"])
        wait_floor = max(0.50, eff_conf)
        direct_or_called = inp.is_private or inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention
        peer_or_stop = (
            "action" in answers
            and str(answers["action"]["choice"]) == "ignore"
            and str(answers.get("reason", {}).get("choice", "")) in {"other_recipient", "boundary_or_sensitive"}
            and not direct_or_called
        )
        if comp_choice == "wait" and comp_conf >= wait_floor and not peer_or_stop:
            return ParticipationDecision(
                should_reply=False, action="wait", state="observing", length="brief",
                reason="waiting_for_completion", confidence=comp_conf,
                join_probability=float(answers["join"]["noul"]) if "join" in answers else 1.0,
                target_msg_id=inp.msg_id, backend=backend, goal=ACTION_GOALS_ZH["wait"],
                wait_for_completion=True,
            )

    join_prob = float(answers["join"]["noul"])
    action = str(answers["action"]["choice"])
    action_conf = float(answers["action"]["confidence"])
    state = str(answers["state"]["choice"])
    length = str(answers["length"]["choice"])
    reason = str(answers["reason"]["choice"])

    if action not in ACTIONS:
        action = "ignore"
    if state not in STATES:
        state = "observing"
    if length not in LENGTHS:
        length = "normal"
    if reason not in REASONS:
        reason = "low_value_chatter"

    if reason in {"other_recipient", "boundary_or_sensitive"} and not (inp.is_private or inp.explicit_mention or inp.explicit_reply_to_bot):
        action = "ignore"
    below = action != "ignore" and not (join_prob >= eff_join and action_conf >= eff_conf)
    should_reply = action != "ignore" and not below
    if not should_reply:
        if calibrated_ambient_enabled and _eligible_for_calibrated_ambient(inp, answers, eff_conf):
            base = calibrated_ambient_lively_floor if inp.presence_knob == "lively" else calibrated_ambient_sensible_floor
            if join_prob >= _calibration_floor(inp, float(base), global_join_floor, join_floor):
                # An ignore vote is evidence for silence, never confidence in sending a reply.
                confidence = min(join_prob, float(answers["reason"]["confidence"])) if action == "ignore" else action_conf
                return ParticipationDecision(
                    True, "reply", "casual", "normal", "open_group_topic", confidence, join_prob,
                    inp.msg_id, f"{backend}:ambient_calibrated", ACTION_GOALS_ZH["reply"],
                )
        if below:
            reason = "below_threshold"
        action = "ignore"
        state = "observing"

    return ParticipationDecision(
        should_reply=should_reply,
        action=action,
        state=state,
        length=length,
        reason=reason,
        confidence=action_conf,
        join_probability=join_prob,
        target_msg_id=inp.msg_id,
        backend=backend,
        goal=ACTION_GOALS_ZH.get(action, ""),
    )


def _calibration_floor(inp: DecisionInput, base: float, global_join_floor: float | None, join_floor: float | None) -> float:
    """Calculate the configured floor before pacing, independent of the strict floor's saturation."""
    normal = PRESENCE_THRESHOLDS[inp.presence_knob]["join_floor"]
    if global_join_floor is None:
        # Standalone codec callers may supply only a strict floor.
        shift = 0.0 if join_floor is None else join_floor - normal
    else:
        shift = global_join_floor - DEFAULT_JOIN_FLOOR
    stricter = min(1.0, max(0.0, shift / (1.0 - DEFAULT_JOIN_FLOOR)))
    configured = base + shift + stricter * max(0.0, normal - base)
    return round(min(1.0, max(0.05, configured + inp.homeostatic_join_delta)), 6)


def _eligible_for_calibrated_ambient(inp: DecisionInput, answers: dict[str, dict[str, Any]], min_conf: float) -> bool:
    if not is_public_turn(inp):
        return False
    reason = answers["reason"]["choice"]
    action = answers["action"]["choice"]
    confidence = float(answers["action"]["confidence"])
    if action == "ignore":
        # Only reconsider a contradictory vote when the public-topic signal is stronger.
        public_conf = float(answers["reason"].get("confidence", 0.0))
        return (reason == "open_group_topic" and confidence < 0.90 and public_conf > confidence
                and public_conf >= max(0.65, min_conf))
    if action not in {"reply", "clarify"} or confidence < min_conf:
        return False
    return reason == "open_group_topic" or (reason in {"addressed_question", "addressed_request"} and public_invitation(inp))
