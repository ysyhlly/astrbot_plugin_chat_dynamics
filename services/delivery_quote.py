"""Resolve first-bubble references against the live, bounded session DAG."""

from __future__ import annotations

from typing import Any

_INVALID = ("recalled", "deleted", "hidden", "withdrawn", "revoked", "retracted", "is_deleted",
            "is_recalled", "expired", "merged_into", "synthetic", "image_blocked")
_INTERNAL = ("m_", "t_", "b_", "quote:")


def resolve_auto_quote_msg_id(
    sess: Any, *, msg_id: str, target_msg_ids: set[str], split_multi_direct: bool,
    anchor: Any = None, target_uid: str = "",
) -> str:
    """Revalidate the original platform node immediately before the first group bubble."""
    mid = (msg_id or "").strip()
    if (getattr(sess, "is_private", False) or not mid or mid not in target_msg_ids or mid.startswith(_INTERNAL)):
        return ""
    dag = sess.dag
    if mid in getattr(getattr(dag, "receipts", None), "aliases", {}):
        return ""
    # The DAG is bounded independently of the short window shown in the chat UI.
    interleaved = False
    for node in reversed(dag.get_recent_nodes(0)):
        if node.msg_id != mid:
            interleaved |= node.msg_id not in target_msg_ids
            continue
        if (anchor is not None and node is not anchor) or getattr(node, "is_bot", False):
            return ""
        if target_uid and getattr(node, "user_id", "") != target_uid:
            return ""
        meta = getattr(node, "metadata", {}) or {}
        if any(meta.get(key) for key in _INVALID):
            return ""
        return mid if split_multi_direct or interleaved else ""
    return ""


def lost_quote_prefix(dag: Any, anchor: Any, target_msg_ids: set[str], text: str) -> str:
    """Use only fixed phrases if the original reference is no longer available in a busy room."""
    if anchor is None or anchor.msg_id.startswith(_INTERNAL) or anchor.is_bot:
        return ""
    if dag.nodes.get(anchor.msg_id) is anchor and not any(anchor.metadata.get(k) for k in _INVALID):
        return ""
    if not any(n.msg_id not in target_msg_ids and n.timestamp >= anchor.timestamp for n in dag.nodes.values()):
        return ""
    if any(anchor.metadata.get(k) for k in _INVALID):
        return "接着刚才的问题，"
    if "开会" in text or "会议" in text:
        return "关于刚才的会议，"
    if "几点" in text or "什么时候" in text:
        return "关于刚才问的时间，"
    return "接着刚才的问题，"
