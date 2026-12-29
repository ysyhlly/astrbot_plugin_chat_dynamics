"""Resolve a debounce plan against the current graph, retaining original recipient evidence."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from ..defaults import DEFAULT_MAX_TURN_CHARS
from .debounce import DebounceBuffer

if TYPE_CHECKING:
    from ..models import ConversationNode, DebounceResult
    from .conversation_dag import ConversationDAG
    from .room_rhythm import BatchPlan


def resolve_batch_dag_node(
    dag: ConversationDAG,
    plan: BatchPlan,
    turn: DebounceResult,
    *,
    bot_id: str,
    now: float,
    max_chars: int = DEFAULT_MAX_TURN_CHARS,
) -> tuple[ConversationNode, str, str, dict[str, Any]]:
    """Resolve/update the primary DAG node for a planned batch without polluting multi-speaker nodes."""
    primary = plan.primary_item
    target_uid = primary.user_id or turn.user_id
    primary_mid = primary.msg_id or turn.last_msg_id
    target_text = plan.consolidated_text or turn.consolidated_text
    same_items = [it for it in plan.target_items if not it.user_id or it.user_id == target_uid]
    # An internal self-quote is a fragment link, never the address of the merged question.
    own_ids = {it.msg_id for it in same_items if it.msg_id}
    first_reply_id = next((it.reply_to_id for it in same_items if it.reply_to_id and it.reply_to_id not in own_ids), "")
    merged_mentions = list(dict.fromkeys(u for it in same_items for u in it.mentioned_users))
    if plan.has_direct_anchor and bot_id and bot_id not in merged_mentions:
        if any(bot_id in it.mentioned_users for it in plan.target_items):
            merged_mentions.append(bot_id)

    node = dag.nodes.get(primary_mid)
    if node is None:
        node = dag.add_message(
            msg_id=primary_mid or f"t_{uuid.uuid4().hex[:10]}",
            user_id=target_uid,
            sender_name=primary.sender_name or target_uid,
            text=target_text,
            timestamp=now,
            reply_to_id=first_reply_id,
            mentioned_users=merged_mentions,
        )
    else:
        target_speakers = {it.user_id for it in plan.target_items if it.user_id}
        if not plan.multi_speaker_ambient and len(target_speakers) <= 1:
            # Exclude items kept as standalone nodes in DAG (e.g. unmerged `[图片]` nodes) so
            # `[Recent Conversation]` does not duplicate `[图片]` or inject synthetic `[图片]\n<text>`.
            dag_items = [
                it
                for it in plan.target_items
                if it.msg_id == primary_mid
                or it.msg_id in plan.merged_msg_ids
                or not (it.msg_id and it.msg_id in dag.nodes)
            ]
            node.text = target_text
            if len(dag_items) != len(plan.target_items):
                node.text = DebounceBuffer._merge_texts([it.text for it in dag_items], max_chars=max_chars) or target_text
        node.mentioned_users = list(dict.fromkeys([*node.mentioned_users, *merged_mentions]))
        if not node.reply_to_id and first_reply_id:
            node.reply_to_id = first_reply_id
        if not (node.metadata.get("reply_to_sender_id") or node.metadata.get("reply_sender_id")):
            for it in same_items:
                if it.reply_to_id and it.reply_to_id in own_ids:
                    continue
                if it.msg_id and (prev_n := dag.nodes.get(it.msg_id)) is not None and (prev_n.metadata.get("reply_to_sender_id") or prev_n.metadata.get("reply_sender_id") or prev_n.metadata.get("reply_image_attachments")):
                    for rk in ("reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text", "reply_image_attachments"):
                        if prev_n.metadata.get(rk):
                            node.metadata.setdefault(rk, prev_n.metadata[rk])
                    break

    if not plan.multi_speaker_ambient and any(
        (fragment := dag.nodes.get(it.msg_id)) and fragment.metadata.get("at_all") for it in same_items
    ):
        node.metadata["at_all"] = True
    reply_meta = {
        k: node.metadata[k]
        for k in ("at_all", "reply_to_sender_id", "reply_to_sender_name", "reply_to_text", "reply_sender_id", "reply_sender_name", "reply_text", "reply_image_attachments")
        if node.metadata.get(k)
    }
    if node.reply_to_id:
        if not node.parent_ids:
            dag.connect_quote(node)
        reply_meta["reply_to_id"] = node.reply_to_id
        if (parent := dag.quoted(node)) and parent.is_bot and parent.msg_id in node.parent_ids:
            # The receipt may have arrived after ingestion. Preserve any platform preview and
            # use only the verified alias text, never the combined text of sibling bubbles.
            for name, value in (("sender_id", parent.user_id), ("sender_name", parent.sender_name),
                                ("text", parent.text[:400])):
                if value:
                    reply_meta.setdefault("reply_to_" + name, value)
                    reply_meta.setdefault("reply_" + name, value)
    if node.mentioned_users:
        reply_meta["mentioned_ids"] = list(node.mentioned_users)
    return node, target_uid, target_text, reply_meta
