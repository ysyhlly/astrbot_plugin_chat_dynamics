"""Room-level batch target planning, ambient cooldown/budget, and homeostatic pacing."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from ..models import DebounceItem, DebounceResult
from .graph_identity import ALL, match_bot_call, quote_author
from .recipient_candidates import Result, is_text, recent, speech_direction
from .room_budget import RoomBudgetTracker, ambient_block_reason

__all__ = [
    "BatchPlan",
    "RoomBudgetTracker",
    "SINGLE_POINT_BATCH_PROMPT_ZH",
    "ambient_block_reason",
    "plan_batch_turn",
    "plan_batch_turns",
]

SINGLE_POINT_BATCH_PROMPT_ZH = (
    "【群聊合批切入约束】同一时间窗内有多位群友发言，请只挑其中最有话聊的 1 个点自然接话，"
    "严禁逐条点名回复、严禁做会议纪要或把每个人的话都总结一遍；说完这一个点就自然收住。"
)

_TRIVIAL_ITEM_RE = re.compile(
    r"^(?:\[图片\]|嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$",
    re.IGNORECASE,
)


@dataclass(slots=True)
class BatchPlan:
    """Resolved target & background partition for a flushed room/user debounce batch."""

    primary_item: DebounceItem
    target_items: list[DebounceItem]
    background_items: list[DebounceItem]
    consolidated_text: str
    multi_speaker_ambient: bool
    has_direct_anchor: bool
    merged_msg_ids: set[str]
    image_attachments: list[dict[str, Any]]
    split_multi_direct: bool = False

    def routing_node(self, node):
        """A direct name belongs to the original fragment. Keep merged text on the actual DAG node."""
        if self.has_direct_anchor and not node.mentioned_users and not node.reply_to_id and len(self.target_items) > 1:
            return replace(node, text=self.primary_item.text)
        return node


def _matches_bot_name(text: str, name: str) -> bool:
    return bool(match_bot_call(text, (name,)))


def _is_trivial_item(item: DebounceItem) -> bool:
    clean = (item.text or "").strip()
    return not clean or bool(_TRIVIAL_ITEM_RE.match(clean))


def _reply_sender_from_dag(item: DebounceItem, dag: Any) -> tuple[Any | None, str]:
    nodes = getattr(dag, "nodes", None) if dag is not None else None
    if not isinstance(nodes, dict):
        return None, ""
    quoted = nodes.get(item.reply_to_id) if item.reply_to_id else None
    reply_sender = ""
    if item.msg_id and (node := nodes.get(item.msg_id)) is not None:
        meta = getattr(node, "metadata", None)
        if isinstance(meta, dict):
            reply_sender = quote_author(meta)
        if item.reply_to_id and getattr(node, "reply_to_id", "") == item.reply_to_id and callable(getattr(dag,"quoted",None)):
            quoted = dag.quoted(node)
    return quoted, reply_sender


def _is_explicit_bot_item(item: DebounceItem, *, bot_id: str, dag: Any) -> bool:
    if item.mentioned_users:
        return bool(bot_id and bot_id in item.mentioned_users)
    if _is_broadcast(item, dag):
        return False
    quoted, reply_sender = _reply_sender_from_dag(item, dag)
    if quoted is not None and (getattr(quoted, "is_bot", False) or (bot_id and getattr(quoted, "user_id", "") == bot_id)):
        return True
    return bool(reply_sender and bot_id and reply_sender == bot_id)


def _is_broadcast(item: DebounceItem, dag: Any) -> bool:
    node = (getattr(dag, "nodes", None) or {}).get(item.msg_id)
    return bool((getattr(node, "metadata", None) or {}).get("at_all"))


def spoken_direction(dag, node, bot_id: str, bot_names: tuple[str, ...]) -> Result | None:
    """Read only the sender's own words, including a caption on an ordinary image."""
    if not node or node.is_bot or node.user_id in ("", bot_id) or not callable(getattr(dag, "get_recent_nodes", None)):
        return None
    if node.metadata.get("image_attachments") or "[图片]" in node.text:
        node = replace(
            node, text=node.text.replace("[图片]", " ").strip(), metadata={**node.metadata, "image_attachments": []},
        )
    if not is_text(node):
        return None
    return speech_direction(node, recent(dag, node, set()), bot_id, bot_names)


def calls_peer(dag, node, bot_id: str, bot_names: tuple[str, ...]) -> bool:
    """Share the recipient router's unique, recent display name check before a claim."""
    direction = spoken_direction(dag, node, bot_id, bot_names)
    return bool(direction and direction.source == "peer_call")


def _peer_fragments(
    items: list[DebounceItem], anchors: list[DebounceItem], *, bot_id: str, bot_names: tuple[str, ...], dag: Any,
) -> tuple[list[DebounceItem], set[int]]:
    """Track an exchange only inside this window. An explicit new audience ends a speaker's tail."""
    anchor_ids = {id(it) for it in anchors}
    participants = set()
    directed, background = [], set()
    for item in items:
        uid = item.user_id
        targets = {u for u in item.mentioned_users if u and u not in (uid, bot_id) and u.casefold() not in ALL}
        if id(item) in anchor_ids or (not targets and (_is_broadcast(item, dag) or item.mentioned_users)):
            participants.discard(uid)
            continue
        if not targets:
            quoted, sender = _reply_sender_from_dag(item, dag)
            author = sender or getattr(quoted, "user_id", "")
            if author and author not in (uid, bot_id):
                targets.add(author)
            elif not item.reply_to_id and not author:
                node = getattr(dag, "nodes", {}).get(item.msg_id)
                direction = spoken_direction(dag, node, bot_id, bot_names)
                if direction and direction.kind == "room":
                    participants.discard(uid)
                elif direction and direction.source == "peer_call":
                    targets.update(direction.targets)
        if targets:
            directed.append(item)
            participants.update(targets)
            if uid:
                participants.add(uid)
        if targets or uid in participants:
            background.add(id(item))
    return directed, background


def _is_vocative_item(item: DebounceItem, *, bot_names: tuple[str, ...]) -> bool:
    return bool(bot_names and item.text and any(_matches_bot_name(item.text, n) for n in bot_names if n))


def _format_target_text(items: list[DebounceItem]) -> str:
    speakers = list(dict.fromkeys(it.user_id.strip() for it in items if (it.user_id or "").strip()))
    if len(speakers) > 1:
        return "\n".join(
            f"[{it.sender_name or it.user_id}]: {it.text.strip()}" for it in items if it.text and it.text.strip()
        )
    return "\n".join(it.text.strip() for it in items if it.text and it.text.strip())


def _pick_primary_item(candidates: list[DebounceItem], *, fallback: list[DebounceItem]) -> DebounceItem:
    for it in reversed(candidates):
        if not _is_trivial_item(it):
            return it
    return candidates[-1] if candidates else fallback[-1]


def _partition_anchored(
    items: list[DebounceItem], anchors: list[DebounceItem], *, dag: Any, peer_ids: set[int]
) -> tuple[list[DebounceItem], list[DebounceItem], DebounceItem]:
    anchor_ids = {id(it) for it in anchors}
    anchor_speakers = {it.user_id for it in anchors if it.user_id}
    if anchor_speakers:
        own_ids = {it.msg_id for it in items if it.msg_id and it.user_id in anchor_speakers}
        target_items = []
        for it in items:
            if id(it) in anchor_ids:
                target_items.append(it)
            elif it.user_id in anchor_speakers and id(it) not in peer_ids and not _is_broadcast(it, dag):
                quoted, sender = _reply_sender_from_dag(it, dag)
                author = sender or getattr(quoted, "user_id", "")
                if not it.mentioned_users and (not author or (author == it.user_id and it.reply_to_id in own_ids)):
                    target_items.append(it)
    else:
        target_items = list(items)
    target_id_set = {id(it) for it in target_items}
    background_items = [it for it in items if id(it) not in target_id_set]
    return target_items, background_items, _pick_primary_item(anchors, fallback=target_items)


def _build_batch_plan(
    *,
    primary_item: DebounceItem,
    target_items: list[DebounceItem],
    background_items: list[DebounceItem],
    fallback_text: str,
    multi_speaker_ambient: bool,
    has_direct_anchor: bool,
    split_multi_direct: bool = False,
) -> BatchPlan:
    consolidated_text = _format_target_text(target_items) or (primary_item.text if background_items else fallback_text)
    image_attachments: list[dict[str, Any]] = []
    for it in target_items:
        if it.image_attachments:
            image_attachments.extend(it.image_attachments)
    merged_msg_ids = {
        it.msg_id
        for it in target_items
        if it.msg_id and it.msg_id != primary_item.msg_id and it.text.strip() != "[图片]"
    }
    return BatchPlan(
        primary_item=primary_item,
        target_items=target_items,
        background_items=background_items,
        consolidated_text=consolidated_text,
        multi_speaker_ambient=multi_speaker_ambient,
        has_direct_anchor=has_direct_anchor,
        merged_msg_ids=merged_msg_ids,
        image_attachments=image_attachments,
        split_multi_direct=split_multi_direct,
    )


_WEEKDAY = re.compile(r"(?:周|星期|礼拜)[一二三四五六日天]")
_REPLACE = re.compile(r"不是([^，,。！？\n]{1,24})[，, ]+(?:而|应该)?是([^，,。！？\n]{1,24})[。！! ]*$")
_WEEKDAY_FIX = re.compile(
    r"(?:错了?|更正(?:一下)?|口误|不对|改成|改为|改到)[，,：:。！!\s]*(?:应该)?(?:是)?"
    r"((?:周|星期|礼拜)[一二三四五六日天])(?:[，,。！？?!\s]*(?:不是(?:周|星期|礼拜)[一二三四五六日天])?[。！!\s]*)$"
)


def amend_plan(plan: BatchPlan, changes: list[DebounceItem]) -> BatchPlan:
    """Keep the original recipient, evidence and quote. Retain ambiguous changes verbatim."""
    amended = _build_batch_plan(
        primary_item=plan.primary_item, target_items=[*plan.target_items, *changes],
        background_items=plan.background_items, fallback_text=plan.consolidated_text,
        multi_speaker_ambient=False, has_direct_anchor=plan.has_direct_anchor, split_multi_direct=plan.split_multi_direct,
    )
    text = plan.consolidated_text
    for change in changes:
        replacement = _REPLACE.search(change.text)
        fix = _WEEKDAY_FIX.search(change.text)
        if replacement and text.count(replacement[1]) == 1:
            text = text.replace(replacement[1], replacement[2], 1)
        elif fix and len(_WEEKDAY.findall(text)) == 1:
            text = _WEEKDAY.sub(fix[1], text)
        else:
            text = f"{text}\n【更正，以此为准】{change.text}"
    amended.consolidated_text = text
    return amended


def plan_batch_turns(
    turn: DebounceResult,
    *,
    bot_id: str,
    bot_names: tuple[str, ...],
    dag: Any,
) -> list[BatchPlan]:
    """Partition a flushed batch into one or more plans, splitting multi-speaker direct @/reply batches per speaker."""
    items = list(turn.items)
    if not items:
        synth = DebounceItem(
            text=turn.consolidated_text, event=None, timestamp=turn.end_time, user_id=turn.user_id, sender_name=turn.user_id
        )
        return [BatchPlan(synth, [synth], [], turn.consolidated_text, False, False, set(), [])]

    explicit_ids = {id(it) for it in items if _is_explicit_bot_item(it, bot_id=bot_id, dag=dag)}
    anchors = [
        it
        for it in items
        if id(it) in explicit_ids
        or (not it.reply_to_id and not it.mentioned_users and not _is_broadcast(it, dag)
            and not _reply_sender_from_dag(it, dag)[1]
            and _is_vocative_item(it, bot_names=bot_names))
    ]

    directed, peer_ids = [], set()
    if len(items) > 1 and not getattr(turn.metadata.get("_session_stamp"), "is_private", False):
        directed, peer_ids = _peer_fragments(items, anchors, bot_id=bot_id, bot_names=bot_names, dag=dag)

    if anchors:
        ordered_speakers = list(dict.fromkeys(it.user_id for it in anchors if it.user_id))
        if len(ordered_speakers) > 1:
            plans: list[BatchPlan] = []
            for speaker in ordered_speakers:
                sp_anchors = [it for it in anchors if it.user_id == speaker]
                target_items, background_items, primary_item = _partition_anchored(
                    items, sp_anchors, dag=dag, peer_ids=peer_ids
                )
                plans.append(
                    _build_batch_plan(
                        primary_item=primary_item,
                        target_items=target_items,
                        background_items=background_items,
                        fallback_text=primary_item.text or turn.consolidated_text,
                        multi_speaker_ambient=False,
                        has_direct_anchor=True,
                        split_multi_direct=True,
                    )
                )
            return plans
        target_items, background_items, primary_item = _partition_anchored(
            items, anchors, dag=dag, peer_ids=peer_ids,
        )
        return [
            _build_batch_plan(
                primary_item=primary_item,
                target_items=target_items,
                background_items=background_items,
                fallback_text=turn.consolidated_text,
                multi_speaker_ambient=False,
                has_direct_anchor=True,
            )
        ]

    target_items = [it for it in items if id(it) not in peer_ids]
    if directed and not any(not _is_trivial_item(it) for it in target_items):
        # Preserve one original recipient for the decision, never a manufactured joint audience.
        target_items = [_pick_primary_item(directed, fallback=directed)]
    target_ids = {id(it) for it in target_items}
    background_items = [it for it in items if id(it) not in target_ids]
    unique_speakers = list(dict.fromkeys(it.user_id.strip() for it in target_items if (it.user_id or "").strip()))
    multi_speaker_ambient = len(unique_speakers) > 1
    primary_item = _pick_primary_item(target_items, fallback=target_items)
    return [
        _build_batch_plan(
            primary_item=primary_item,
            target_items=target_items,
            background_items=background_items,
            fallback_text=turn.consolidated_text,
            multi_speaker_ambient=multi_speaker_ambient,
            has_direct_anchor=False,
        )
    ]


def plan_batch_turn(
    turn: DebounceResult,
    *,
    bot_id: str,
    bot_names: tuple[str, ...],
    dag: Any,
) -> BatchPlan:
    """Partition a flushed batch into anchored target items vs background context."""
    return plan_batch_turns(turn, bot_id=bot_id, bot_names=bot_names, dag=dag)[0]
