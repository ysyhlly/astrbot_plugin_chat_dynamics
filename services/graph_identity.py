"""Per-session message identity. A transport receipt is not a second graph node."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from ..models import ConversationNode, RoutingResult
from ..sdk.project_progress import progress_question

ALL = frozenset({"all", "@all", "全体成员", "所有人"})
_PREFIX = re.compile(
    r"^(?:会(?:不会)?(?:玩|用|写|做|看|画|唱|读)[^，。！？“”「」\n]{0,30}(?:吗|嘛|么|[?？])[啊呀~～?？。！!]*$|你|您|帮(?:我|忙)|给我|麻烦|请|能否|能不能|可不可以|来一下|快来|快看|在干|吃饭了|吃了吗|听我|看(?:一下|看)|在不在|在吗|在不|怎么样|怎么看|觉得|说说|讲讲|早安|晚安|你好|早[呀啊]?|晚上好|怎么了|干嘛|干什么|还在|醒了|睡了吗|忙吗|今天想|有空|要不要|出来|救命|救我)"
)
_SUFFIX = re.compile(r"^[呀啊呢嘛～~!！?？。…]*$")
_REPORT = re.compile(
    r"^(?:的|说过|说了|说得|说的|刚才说|之前说|也说|跟|和|还是个|这个名字|这个人|今天没来|是我|是个|是谁|叫做)"
)
_TAIL_CUE = re.compile(
    r"(?:[吗呢呀啦吧呗诶啊哟]|怎么|哪里|多少|什么|咋办|怎么样|怎么看|你好|早上好|晚上好|午安|早安|晚安|早|嗨|谢谢|辛苦了|再见|在不在|帮我看看|[?!？！])$"
)
_SEP = " ，,：:、\t\n。！？?!~～…"
_GREETING = re.compile(
    r"^(?:喂|嗨|嘿|哈喽|请问|麻烦|你好|早呀|早上好|晚上好|晚安|早安|谢谢|多谢|在吗|在不在|辛苦了|hi|hello)[，, \t]*$",
    re.I,
)


def match_bot_call(text: str, bot_names: Iterable[str]) -> str:
    """Only unquoted vocatives. Do not turn a mere name occurrence into a direct address."""
    raw = (text or "").strip()
    if not raw or raw.startswith(("「", "『", "“", "‘", '"', "《", "[引用")):
        return ""
    for name in sorted({n.strip() for n in bot_names if isinstance(n, str) and n.strip()}, key=len, reverse=True):
        start = raw.casefold().find(name.casefold())
        if start < 0:
            continue
        lead, rest = raw[:start], raw[start + len(name) :]
        if lead:
            if any(c in lead for c in '「『“‘"‘『《（([【\n'):
                continue
            addr = lead.rstrip(_SEP)
            if not (
                _GREETING.fullmatch(lead) or (lead[-1] in _SEP and _TAIL_CUE.search(addr) and _SUFFIX.fullmatch(rest))
            ):
                continue
        if not rest or rest[0] in _SEP or _SUFFIX.fullmatch(rest):
            return name
        if name.isascii() and rest[0].isascii() and (rest[0].isalnum() or rest[0] == "_"):
            continue
        if _REPORT.match(rest) or (
            len(name) >= 2 and name[0] == name[1] and re.match(r"^(?:静静|心心|稳稳|分分|乐乐|全全)", rest)
        ):
            continue
        if _PREFIX.match(rest) or progress_question(rest, after_name=True):
            return name
    return ""


def explicit_direction(
    *, mentions: Iterable[str], at_all: bool, author: str, has_ref: bool, bot: str, text: str, names: Iterable[str],
    quoted_bot: bool = False,
) -> RoutingResult | None:
    """Use the same platform priority for live routing and reconstructed replay inputs."""
    mentions = tuple(dict.fromkeys(uid for uid in mentions if uid))
    people = tuple(uid for uid in mentions if uid.casefold() not in ALL)
    reply_bot = quoted_bot or bool(bot and author == bot)
    if people:
        called = bool(bot and bot in people)
        return RoutingResult(
            addressee_ids=people, addressee_confidence=1.0, reason="rule_explicit_mention",
            explicit_mention=called, bot_is_addressee=called, explicit_reply_to_bot=called and reply_bot,
        )
    if at_all or mentions:
        return RoutingResult(reason="recipient_room", trace={"at_all": True})
    if author:
        return RoutingResult(
            addressee_ids=(author,), addressee_confidence=0.95, reason="rule_explicit_quote",
            bot_is_addressee=reply_bot, explicit_reply_to_bot=reply_bot,
        )
    if not has_ref and bot and match_bot_call(text, names):
        return RoutingResult(
            addressee_ids=(bot,), addressee_confidence=0.72, reason="rule_bot_vocative",
            bot_is_addressee=True, vocative_mention=True,
        )
    return None


class ReceiptIndex:
    """Local-only aliases, bounded by graph lifetime. Reject conflicting or ambiguous receipts."""

    def __init__(self) -> None:
        self.aliases: dict[str, dict[str, str]] = {}

    def resolve(self, dag: Any, raw: str, now: float, sender: str = "") -> ConversationNode | None:
        if not raw:
            return None
        known = dag.nodes.get(raw)
        refs = self.aliases.get(raw)
        if refs and (len(refs) != 1 or (known and raw not in refs)):
            return None
        if refs:
            mid, text = next(iter(refs.items()))
            node = dag.nodes.get(mid)
            if (
                not node
                or not node.is_bot
                or now < node.timestamp
                or any(node.metadata.get(k) for k in ("hidden", "deleted", "recalled", "merged_into", "image_blocked"))
            ):
                return None
            if sender and node.user_id != sender:
                return None
            if now - node.timestamp > min(dag.threads.lifetime, dag.ttl_seconds):
                return replace(node, text="", metadata={}, topic_id="", thread_id="", reply_to_id="")
            # No positional guess if a platform returned uneven or repeated segment receipts.
            return replace(node, text=text)
        if known and now >= known.timestamp and (not sender or sender == known.user_id):
            if any(known.metadata.get(k) for k in ("hidden", "deleted", "recalled")):
                return None
            if now - known.timestamp > min(dag.threads.lifetime, dag.ttl_seconds):
                # Retain only the sender of an explicit platform quote, never restore expired text.
                return (
                    replace(known, text="", metadata={}, topic_id="", thread_id="", reply_to_id="")
                    if known.is_bot and not (known.metadata.get("image_blocked") or known.metadata.get("merged_into"))
                    else None
                )
            return known
        return None

    def bind(
        self, dag: Any, node: ConversationNode, ids: list[str], segments: list[str], with_attachments: bool
    ) -> None:
        if not node.is_bot or dag.nodes.get(node.msg_id) is not node:
            return
        unambiguous = len(ids) == len(segments) == len(set(ids)) and not with_attachments
        for idx, raw in enumerate(ids[:64]):
            if not raw or raw == node.msg_id or len(raw) > 200:
                continue
            self.aliases.setdefault(raw, {})[node.msg_id] = segments[idx][:400] if unambiguous else ""
            if len(self.aliases[raw]) != 1 or raw in dag.nodes:
                continue
            for cid in list(dag._waiting_children.get(raw, ())):
                child = dag.nodes.get(cid)
                if child and dag.connect_quote(child):
                    dag._waiting_children[raw].discard(cid)
            if not dag._waiting_children.get(raw):
                dag._waiting_children.pop(raw, None)

    def discard(self, dropped: ConversationNode) -> None:
        for key in dropped.metadata.get("_receipt_keys", ()):
            vals = self.aliases.get(key)
            if vals:
                vals.pop(dropped.msg_id, None)
                if not vals:
                    del self.aliases[key]


def bind_delivery(dag: Any, node: ConversationNode, ids: list[str], segments: list[str], attachments: list) -> None:
    node.metadata["_receipt_keys"] = tuple(dict.fromkeys((*node.metadata.get("_receipt_keys", ()), *ids[:64])))
    dag.receipts.bind(dag, node, ids, segments, bool(attachments))
    target = dag.nodes.get(node.reply_to_id)
    if (
        target
        and node.topic_id
        and target.topic_id == node.topic_id
        and not target.metadata.get("multi_speaker_ambient")
        and not target.metadata.get("image_blocked")
        and not target.metadata.get("image_attachments")
        and not target.metadata.get("reply_image_attachments")
    ):
        dag.threads.record(node, answered=target)


def switched(node: ConversationNode, author: str, bot: str) -> bool:
    """An explicit change of audience ends an older one-to-one exchange."""
    if node.user_id != author:
        return False
    if node.metadata.get("_audience_switch") or (node.metadata.get("at_all") and bot not in node.mentioned_users):
        return True
    edge = node.metadata.get("recipient_edge")
    return bool(isinstance(edge, dict) and (
        edge.get("source") in ("public", "at_all")
        or (edge.get("active") and any(uid not in (author, bot) for uid in edge.get("to", ())))
    ))


def quote_author(meta: dict[str, Any]) -> str:
    return str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "").strip()
