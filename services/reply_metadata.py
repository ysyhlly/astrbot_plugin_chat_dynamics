"""Durable, bounded reply metadata produced only after delivery."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..models import GroupChatMode
    from .scheduler import UMOSession


def _coerce_int_list(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[int] = []
    for item in raw:
        if not isinstance(item, bool):
            with contextlib.suppress(TypeError, ValueError):
                out.append(int(item))
    return out


def _coerce_unique_ints(*sources: Any) -> list[int]:
    return list(dict.fromkeys(v for raw in sources for v in _coerce_int_list(raw)))


def _coerce_unique_strs(*sources: Any) -> list[str]:
    return list(dict.fromkeys(s for raw in sources if isinstance(raw, (list, tuple, set)) for item in raw if (s := str(item or "").strip())))


def _sanitize_rollout_history(raw_history: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_history, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_history[-12:]:
        if not isinstance(row, dict):
            continue
        is_bot = bool(row.get("is_bot"))
        try:
            ts = float(row.get("timestamp")) if row.get("timestamp") is not None else 0.0
        except (TypeError, ValueError):
            ts = 0.0
        out.append({
            "role": str(row.get("role") or ("assistant" if is_bot else "user")),
            "user_id": str(row.get("user_id") or ""), "sender_name": str(row.get("sender_name") or ""),
            "is_bot": is_bot, "text": str(row.get("text") or "")[:400], "timestamp": ts,
        })
    return out


def _batch_receipt(sess: UMOSession, msg_id: str, ctx: Any) -> dict[str, list[str]]:
    """Only the DAG records actual merge membership. Never infer it from nearby text."""
    dag = getattr(sess, "dag", None)
    if (sess.is_private or not msg_id or not getattr(ctx, "group_id", "")
            or getattr(dag, "umo", None) != ctx.umo or "\n" not in ctx.trigger_text):
        return {}
    nodes = getattr(dag, "nodes", {})
    primary = nodes.get(msg_id)
    if not primary or primary.metadata.get("multi_speaker_ambient") or primary.text != ctx.trigger_text:
        return {}
    parts = [n for n in nodes.values() if n is primary or n.metadata.get("merged_into") == msg_id]
    if len(parts) < 2:
        return {}
    if len(parts) > 16 or any(n.is_bot or n.user_id != ctx.sender_id or not n.msg_id or any(
        n.metadata.get(k) for k in ("deleted", "recalled", "hidden", "image_blocked", "no_learning")
    ) for n in parts):
        return {}
    return {"trigger_msg_ids": [n.msg_id for n in sorted(parts, key=lambda n: n.timestamp)]}


def _build_reply_sent_metadata(
    *, sess: UMOSession, bot_msg_id: str, msg_id: str, vibe_mode: GroupChatMode, is_direct: bool, is_ongoing: bool,
    draft_text: str, sent_att_records: list[dict[str, Any]], reply_ctx: Any = None, platform_msg_ids: list[str] | None = None,
) -> dict[str, Any]:
    extra = getattr(reply_ctx, "extra", None)
    extra_map = extra if isinstance(extra, dict) else {}
    raw_rollout = extra_map.get("_rl_rollout")
    rollout = dict(raw_rollout) if isinstance(raw_rollout, dict) else {}
    rollout["history"] = _sanitize_rollout_history(getattr(reply_ctx, "history", None))
    rollout["reply_quote"] = str(extra_map.get("reply_text") or "")[:300]
    staged_sticker_ids = _coerce_unique_strs([a.get("sticker_id") for a in sent_att_records if isinstance(a, dict)])
    injected_memory_ids = _coerce_unique_ints(extra_map.get("injected_memory_ids"), extra_map.get("memory_injected_ids"))
    return {
        "bot_msg_id": bot_msg_id, "trigger_msg_id": msg_id, "platform_msg_ids": list(platform_msg_ids or ()),
        **_batch_receipt(sess, msg_id, reply_ctx),
        "attachments": sent_att_records, "staged_sticker_ids": staged_sticker_ids, "injected_memory_ids": injected_memory_ids,
        "trigger_sender_id": str(getattr(reply_ctx, "sender_id", "") or ""),
        **({"speaker_ids": _coerce_unique_strs(extra_map["speaker_ids"])} if extra_map.get("speaker_ids") else {}),
        **({"no_learning": True} if extra_map.get("no_learning") else {}),
        "trigger_sender_name": str(getattr(reply_ctx, "sender_name", "") or ""),
        "trigger_text": str(getattr(reply_ctx, "trigger_text", "") or "")[:1000],
        "vibe_mode": vibe_mode.value, "is_direct": bool(is_direct), "is_ongoing": bool(is_ongoing), "is_private": bool(sess.is_private),
        "draft_text": str(draft_text or "")[:4000],
        **({"natural_group": True, "conversation_scene": extra_map.get("conversation_scene", "")} if extra_map.get("natural_group") else {}),
        "followup_cue_id": extra_map.get("followup_cue_id", 0),
        **({"trigger_mentioned_ids": _coerce_unique_strs(extra_map.get("mentioned_ids"))}
           if extra_map.get("followup_cue_id") and extra_map.get("mentioned_ids") else {}),
        **({"memory_injected_evidence_ids": _coerce_int_list(extra_map["memory_injected_evidence_ids"])}
           if extra_map.get("memory_injected_evidence_ids") else {}),
        **({"shared_moment_evidence_ids": _coerce_int_list(extra_map["shared_moment_evidence_ids"]),
            "shared_moment_event_id": extra_map.get("shared_moment_event_id", 0)}
           if extra_map.get("shared_moment_evidence_ids") else {}),
        **({"_memory_sources": _coerce_unique_strs(extra_map.get("_memory_sources"))}
           if extra_map.get("shared_moment_evidence_ids") or extra_map.get("memory_injected_evidence_ids") else {}),
        "feedback_injected_case_ids": _coerce_int_list(extra_map.get("feedback_injected_case_ids")),
        "feedback_injected_lesson_ids": _coerce_int_list(extra_map.get("feedback_injected_lesson_ids")),
        "rl_rollout": rollout,
    }
