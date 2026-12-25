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

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)(api[_-]?key|authorization|x-api-key|access[_-]?token|secret|token)(\s*[:=]\s*[\"']?)[^\s\"',;{}]+([\"']?)"),
        r"\1\2[REDACTED]\3",
    ),
)

_IMAGE_TAG_RE = re.compile(r"\[图片[^\]]*\]")
_SPEAKER_PREFIX_RE = re.compile(r"(?m)^\[[^\]]{1,32}\]:\s*")
_TRIVIAL_AMBIENT_RE = re.compile(
    r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$",
    re.IGNORECASE,
)

__all__ = [
    "build_decision_questions",
    "build_decision_state",
    "clean_ambient_text",
    "is_substantive_ambient_text",
    "map_answers_to_decision",
    "parse_decision_answers",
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
    return _TRIVIAL_AMBIENT_RE.match(clean) is None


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
            if v is not None and v != "" and v != [] and v != {}:
                merged_ctx[str(k)] = v
    if isinstance(inp.extra, dict):
        for ek in ("timing_miss_rate", "familiarity", "steam_playing"):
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
    calibrated_ambient_enabled: bool = DEFAULT_CALIBRATED_AMBIENT_ENABLED,
    calibrated_ambient_lively_floor: float = DEFAULT_CALIBRATED_AMBIENT_LIVELY_FLOOR,
    calibrated_ambient_sensible_floor: float = DEFAULT_CALIBRATED_AMBIENT_SENSIBLE_FLOOR,
    calibrated_ambient_quote_penalty: float = DEFAULT_CALIBRATED_AMBIENT_QUOTE_PENALTY,
) -> ParticipationDecision:
    """Convert validated closed-vocabulary answers into a ParticipationDecision with policy floors."""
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

    raw_reason = reason
    below = action != "ignore" and not (join_prob >= eff_join and action_conf >= eff_conf)
    should_reply = action != "ignore" and not below
    if not should_reply:
        if calibrated_ambient_enabled and _eligible_for_calibrated_ambient(inp, raw_reason=raw_reason):
            is_other_quote = inp.routing.reason == "rule_explicit_quote" and not inp.routing.bot_is_addressee
            base_floor = (
                float(calibrated_ambient_lively_floor)
                if inp.presence_knob == "lively"
                else float(calibrated_ambient_sensible_floor)
            )
            j_delta = float(getattr(inp, "homeostatic_join_delta", 0.0) or 0.0)
            eff_cal_floor = max(0.15, min(0.55, base_floor + j_delta))
            if is_other_quote:
                eff_cal_floor = min(0.60, eff_cal_floor + max(0.0, float(calibrated_ambient_quote_penalty)))
            if join_prob >= eff_cal_floor:
                return ParticipationDecision(
                    should_reply=True,
                    action="reply",
                    state="casual",
                    length="normal",
                    reason="open_group_topic",
                    confidence=max(action_conf, join_prob),
                    join_probability=join_prob,
                    target_msg_id=inp.msg_id,
                    backend=f"{backend}:ambient_calibrated",
                    goal=ACTION_GOALS_ZH["reply"],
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


def _eligible_for_calibrated_ambient(inp: DecisionInput, *, raw_reason: str) -> bool:
    """Check strict safety guards before promoting an ambient turn via calibrated `join_prob`."""
    if inp.is_private or inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention:
        return False
    if inp.presence_knob not in {"lively", "sensible"}:
        return False
    if raw_reason == "boundary_or_sensitive":
        return False
    # A directed peer exchange isn't public chatter. Keep Jev's original outcome and normal thresholds.
    if (inp.routing.reason.startswith("recipient_") and inp.routing.addressee_ids
            and not inp.routing.bot_is_addressee):
        return False
    if inp.routing.reason == "rule_explicit_mention" and not inp.routing.bot_is_addressee:
        return False
    if inp.routing.reason == "rule_explicit_quote" and not inp.routing.bot_is_addressee:
        return inp.presence_knob == "lively" and is_substantive_ambient_text(inp.text, min_chars=6)
    return is_substantive_ambient_text(inp.text, min_chars=4)
