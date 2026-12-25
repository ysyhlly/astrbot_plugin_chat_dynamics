"""Short-lived per-graph evidence for overlapping public replies only."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from . import group_interaction as gi
from .graph_identity import match_bot_call
from .platform_send import extract_receipt_msg_ids

_WINDOW = 20.0
_NEW = re.compile(
    r"但|不过|反而|其实|后来|现在|刚刚|突然|居然|没想到|发现|变成|改成|换成|建议|试试|不如|要不|"
    r"简直|堪比|好像|仿佛|这叫|属于|笑|梗|[🤣😂]|[0-9]|为什么|咋|什么|多少|哪[里个]|求教|请问|吗|嘛(?!的[，, ])"
)
_EVALUATION = re.compile(r"最.{0,4}(?:难|烦|怕|痛苦|受不了)|真是.{0,3}(?:难|烦|痛苦)")
_FILLER = set("的了呢吗吧啊呀也都就还是真不我你他她它这一那有在个着得可以会好要觉得")


_CARE = re.compile(
    r"难过|伤心|好累|心疼|痛苦|心烦|失眠|不舒服|压力|崩溃|委屈|陪陪|安慰|难受|想哭|分手|害怕|求救|不开心|焦虑|撑不住|受不了|晕倒|昏倒|呼吸|住院|急救|身体|受伤|想死"
)


def _protected(text):
    return any(pattern.search(text) for pattern in (gi.ASK, gi.QUESTION, gi.SERIOUS, gi.VENT, gi.STOP, gi.SOFT_BOUNDARY, gi.PLAY, gi.UPDATE, _NEW, _CARE))


def _same_observation(first, second):
    """Prefer misses. A single shared phrase, even a long topic name, is insufficient."""
    a, b = (re.sub(r"[^\w]", "", s).casefold() for s in (first, second))
    if min(len(a), len(b)) < 7:
        return False
    if a == b:
        return True
    if _protected(first) or any(c in a + b for c in "不没别无"):
        return False
    if a.rstrip("呀啊呢啦哦嘛唉") == b.rstrip("呀啊呢啦哦嘛唉"):
        return True
    # A longer complaint can restate two separate details, then single out
    # the same object again outside the shared phrase.
    if not _EVALUATION.search(second) or not 12 <= len(a) <= 36 or len(b) > 52:
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    anchors = [a[i:i+n] for i, _, n in matcher.get_matching_blocks() if n >= 2]
    return (len(anchors) >= 2 and max(map(len, anchors)) >= 3
            and all(len(set(word) - _FILLER) >= 2 for word in anchors)
            and any(a.count(c) >= 2 and b.count(c) >= 2 for c in set("".join(anchors)) - _FILLER))


@dataclass
class _Room:
    pending: dict = field(default_factory=dict)
    last: tuple | None = None


class DeliveryOverlap:
    def __init__(self, dag, persona, bot, routing, turn, trigger, names, text, started, *, ambient):
        if not hasattr(dag, "_delivery_overlap"):
            dag._delivery_overlap = _Room()
        self.room = dag._delivery_overlap
        self.identity = (persona, bot)
        self.topic = routing.topic_id if routing.topic_confidence >= 0.8 else ""
        self.trigger_at = max((item.timestamp for item in turn.items), default=0)
        self.started = started
        self.confirmed = ""
        self.candidate = ""
        if (ambient and 7 <= len(text) <= 120 and not turn.first_reply_to_id
                and not any(item.mentioned_users or item.image_attachments for item in turn.items)
                and not (routing.bot_is_addressee or routing.explicit_mention or routing.vocative_mention
                         or routing.explicit_reply_to_bot or routing.ongoing_bot_thread)
                and not match_bot_call(trigger, names) and not _protected(trigger) and not _protected(text)):
            self.candidate = text

    def _matches(self, identity, topic, text):
        return (self.identity == identity and not (self.topic and topic and self.topic != topic)
                and _same_observation(text, self.candidate))

    def redundant(self):
        if not self.candidate or not self.room.last:
            return False
        mono, wall, identity, topic, text = self.room.last
        return (0 <= time.monotonic() - mono <= _WINDOW
                and (0 < self.started <= mono or 0 <= wall - self.trigger_at <= 90)
                and self._matches(identity, topic, text))

    async def wait_cancelled(self, cancel, await_cancellable):
        """Only a matching dispatch already on the wire can require a receipt wait."""
        deadline = time.monotonic() + 2.0
        while self.candidate and self.room.pending and not self.redundant():
            event = next((done for identity, topic, text, done in self.room.pending.values()
                          if self._matches(identity, topic, text)), None)
            if event is None:
                break
            # Do not let a stalled transport block another draft indefinitely.
            # A timeout here gives no proof of delivery, so leave the draft eligible.
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                cancelled, _ = await asyncio.wait_for(await_cancellable(event.wait(), cancel), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if cancelled:
                return True
        return False

    def begin(self, text):
        self.room.pending[self] = (self.identity, self.topic, (self.confirmed + text)[:121], asyncio.Event())

    def finish(self, result, ids):
        identity, topic, text, done = self.room.pending.pop(self)
        done.set()
        if result is False or len(text) > 120:
            return
        if isinstance(result, dict) and (result.get("error") or result.get("success") is False
                or result.get("retcode") not in (None, 0, "0")
                or str(result.get("status", "ok")).lower() not in ("ok", "success")):
            return
        if extract_receipt_msg_ids([ids, result]):
            self.confirmed = text
            self.room.last = (time.monotonic(), time.time(), identity, topic, text)


def record_overlap(scheduler, umo, msg_id, uid, decision, snapshot_id):
    reason = "ambient_delivery_overlap"
    scheduler.store.record_decision(
        track_activity=False, umo=umo, msg_id=msg_id, user_id=uid, should_reply=False,
        action="ignore", reason=reason, backend="reply_gate", confidence=1.0,
    )
    if snapshot_id > 0:
        scheduler.store.update_decision_snapshot_action(snapshot_id, action="ignore", decision_json={
            **decision.to_dict(), "should_reply": False, "action": "ignore", "reason": reason,
        })
