"""Reply-only history selection. A hint cannot change who is addressed or authorize an action."""

from __future__ import annotations

from typing import Any

from .graph_identity import quote_author
from .recipient_candidates import directed, is_text
from .topic_state import ending, text_keys, usable


def history_row(node: Any) -> dict[str, Any]:
    return dict(
        id=node.msg_id,
        user_id=node.user_id,
        sender_name=node.sender_name or node.user_id,
        is_bot=node.is_bot,
        text=node.text[:300],
        mentions=list(node.mentioned_users),
        quote_id=node.reply_to_id,
        reply_to_id=node.reply_to_id,
        timestamp=node.timestamp,
        topic_id=node.topic_id,
        thread_id=node.thread_id,
    )


def select_history(history, dag, route, mid, uid, limit, excluded=()):
    """Keep the real quoted chain, pending anchors, the speaker and recent room context in a fixed budget."""
    cur = dag.nodes.get(mid)
    if not cur or limit < 3 or not usable(cur) or ending(cur.text) or cur.metadata.get("multi_speaker_ambient"):
        return history
    info = route.trace
    quote = dag.quoted(cur)
    direct = route.explicit_mention or route.vocative_mention or route.explicit_reply_to_bot or route.ongoing_bot_thread
    hard = bool(
        (quote and info.get("quote") != "outside_window")
        or (route.topic_id and route.topic_id != mid and route.topic_confidence >= 0.65)
    )
    soft = (
        not hard and bool(info.get("hint")) and not (route.addressee_confidence >= 0.85 and not route.bot_is_addressee)
    )
    if not hard and not soft:
        return history
    if info.get("quote") == "outside_window" or cur.reply_to_id and not quote:
        return history
    if quote and not quote.is_bot and not direct:
        return history
    if route.addressee_ids and not route.bot_is_addressee and (cur.mentioned_users or cur.reply_to_id):
        return history
    topic = route.topic_id if hard else str(info["hint"])
    cutoff = cur.timestamp - min(dag.ttl_seconds, dag.threads.lifetime)
    skip = {mid, *excluded}

    def eligible(n):
        return bool(
            n
            and n.msg_id not in skip
            and not (
                quote
                and n.msg_id == quote.msg_id
                and quote.msg_id != cur.reply_to_id
                and not (quote.text or cur.metadata.get("reply_text") or cur.metadata.get("reply_to_text"))
            )
            and cutoff <= n.timestamp <= cur.timestamp
            and usable(n)
            and not n.metadata.get("image_attachments")
            and not n.metadata.get("reply_image_attachments")
            and not n.metadata.get("multi_speaker_ambient")
            and "[图片]" not in n.text
        )

    old = {r.get("id"): r for r in history if r.get("id")}
    state = dag.threads.active(topic, cur.timestamp)
    if soft and (not state or state.closed):
        return history
    candidates = [n for n in dag.get_recent_nodes(0) if eligible(n)]
    byid = {n.msg_id: n for n in candidates}
    chosen = {}

    def pick(n):
        if n and n.msg_id in byid and len(chosen) < limit and n.msg_id not in chosen:
            chosen[n.msg_id] = n
            return True
        return False

    if quote:
        pick(quote)
        if quote.is_bot:
            qparent = dag.quoted(quote)
            if qparent and qparent.user_id == uid:
                pick(qparent)
    if hard and state and state.owner == uid and not state.closed:
        for key in (state.correction, state.question, state.awaiting, state.joke):
            if len(chosen) >= max(2, limit // 3):
                break
            pick(byid.get(key))
    if hard:
        prior = byid.get(str(cur.metadata.get("inferred_parent_id") or info.get("parent") or ""))
        if prior:
            pick(prior)
            before = dag.quoted(prior)
            if before and before.user_id == uid:
                pick(before)
    related = [n for n in reversed(candidates) if n.topic_id == topic]

    def take(nodes, count):
        added = 0
        for n in nodes:
            if added >= count or len(chosen) >= limit:
                break
            added += bool(pick(n))

    if soft:
        # A newcomer may need a displaced public line to understand a discussion.
        # Never pull another member's targeted exchange or bot response on weak evidence.
        if info.get("stage") == "threadlm_hint":
            # One verified text line only. Do not expand a provisional hint into the whole topic.
            ref = (info.get("threadlm") or {}).get("parent")
            anchor = byid.get(ref)
            if (
                anchor and anchor.topic_id == topic and not anchor.is_bot and is_text(anchor)
                and not (anchor.metadata.get("vision") or anchor.metadata.get("qq_sticker_indices"))
                and not ending(anchor.text)
                and (anchor.user_id == uid or route.addressee_ids == (anchor.user_id,))
                and directed(dag, anchor) in ((), (uid,))
            ):
                pick(anchor)
                old.pop(anchor.msg_id, None)  # Refresh from the validated visible DAG node.
        elif state.owner == uid:
            take(
                (
                    n
                    for n in related
                    if n.user_id == uid or (n.is_bot and (parent := dag.quoted(n)) and parent.user_id == uid)
                ),
                2,
            )
        elif info.get("stage") == "rerank_hint":
            keys = text_keys(cur.text)
            public = [
                n
                for n in related
                if not n.is_bot
                and not n.mentioned_users
                and not (n.reply_to_id or quote_author(n.metadata))
                and not ending(n.text)
                and keys.intersection(text_keys(n.text))
            ]
            take(sorted(public, key=lambda n: len(keys.intersection(text_keys(n.text))), reverse=True), 2)
    else:
        take(related, min(4, max(1, limit // 3)))
        take(
            (n for n in reversed(candidates) if n.user_id == uid and n.topic_id in ("", topic)),
            min(3, max(1, limit // 4)),
        )
        take((n for n in related if n.is_bot), 2)
    if not chosen:
        if quote and quote.msg_id != cur.reply_to_id and not quote.text:
            return [row for row in history if row.get("id") != quote.msg_id]
        return history
    original = [byid[r["id"]] for r in reversed(history) if r.get("id") in byid]
    if hard:
        take(original, 1)
        take(related, limit)
    take(original, limit)
    ordered = sorted(chosen.values(), key=lambda n: n.timestamp)
    result = [dict(old.get(n.msg_id) or history_row(n)) for n in ordered]
    if quote:
        for row in result:
            if row["id"] == quote.msg_id and quote.msg_id != cur.reply_to_id:
                # Prefer the actual segment, never synthesize an exact quote from other bubbles.
                row["text"] = (cur.metadata.get("reply_text") or cur.metadata.get("reply_to_text") or quote.text or "")[
                    :300
                ]
    return [row for row in result if row.get("text")]
