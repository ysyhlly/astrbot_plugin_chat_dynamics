"""Bounded, per-DAG topic state. No database or model calls and no extra prompt text."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..models import ConversationNode, RoutingResult
from ..sdk.growth import group_scope
from .graph_identity import quote_author, switched

_END = re.compile(
    r"^(?:好[的啦]?|行|嗯嗯?|谢谢[你啦]?|多谢|收到|知道了|明白了|先这样|没事了|不用了|不用再提了|结束了|晚安|再见|解决了|搞定了|可以了|好了|好嘞|不聊了|拜拜)[呀啊哦啦哈~～。.！!，, ]*$"
)
_STOP = re.compile(
    r"(?:别再(?:发|说|提|问|回|聊)|别回了|别说了|停止回复|闭嘴|不用再提|不要再(?:提|聊|问|发|说)|不想聊|别打扰|到此为止|不用回复)"
)
_TRY = re.compile(
    r"^(?:好[的啊]?[,， ]*)?(?:那)?我(?:先|去|再|回头|现在|等会儿?)?(?:去)?试(?:一下|一试|试|试看)[哈呀啊啦~～。！!，, ]*$"
)
_SHIFT = re.compile(r"^(?:换个话题|另一个问题|说点别的|另外问|说个别的|先不聊|先不说|顺便问|问个别的)")
_CORRECT = re.compile(
    r"^(?:不对|说错了|我说错|纠正一下|更正|不是这个|不是那个|不是[，, ]|我的意思是|我指的是|你理解错|你记错)"
)
_FOLLOW = re.compile(
    r"^(?:那(?:个|边|样|种|之后|怎么办|然后|现在|要是|如果|这个|还有|是不是|[么呢])|然后呢|接下来|再后来|这(?:个|样|次)|还是(?:不行|没|不对|一样|有|报错|失败|不可以|打不开|不对劲)|仍然|依旧|刚才(?:说|那个|的)|刚刚那个|我试了|试过了|照做了|已经试|改完|换完|弄完|又报错|还有吗|你刚说|继续说|接着讲)"
)
_QUESTION = re.compile(
    r"[?？]|(?:吗|呢|怎么|为什么|多少|哪里|哪儿|几点|要不要|行不行|有没有|能不能|可不可以)[呀啊~～!！ ]*$"
)
_JOKE = re.compile(r"哈哈|笑死|绷不住|好好笑|接梗|玩梗|乐死|好梗|笑疯")
_RESULT = re.compile(
    r"试试|试一下|试一遍|试试看|再看看|试完|有结果|再告诉我|好了吗|行不行|成功了没|方便说|反馈|还会吗|发给我看|再给我看"
)
_NOISE = re.compile(r"^(?:[哈哈呵嗯哦啊唉笑]+|好[的啦]?|是|行|收到|[6+1]+|[?？!！。…~～]+)$")
_WORD = re.compile(r"[a-z0-9_]{3,}|[\u3400-\u9fff]+", re.I)
_PLACEHOLDER = re.compile(r"^(?:\[(?:图片|表情|动画表情|表情包|贴纸|语音|视频|文件|合并转发)\]\s*)+$")
_GENERIC = frozenset(
    "这个 那个 怎么 什么 那边 还有 现在 然后 一下 不行 还是 昨天 今天 明天 刚才 刚刚 知道 可以 不是 我们 你们 好像 上次 我说 是不 能不 有没有 这里 的话 今天 真的 不知 没有 你说 上面 好了 事情 这样 感觉 觉得 一个 也是 那就 试试 试了 问题 回复".split()
)


def _topic_text(text: str) -> bool:
    """A bare attachment marker carries no subject for text ranking. Keep any real caption."""
    text = text.strip()
    return bool(text and not _PLACEHOLDER.fullmatch(text))


def text_keys(text: str) -> set[str]:
    result = set()
    for m in _WORD.finditer(text[:384].casefold()):
        word = m.group()
        if word.isascii():
            result.add(word)
        else:
            result.update(word[i : i + 2] for i in range(len(word) - 1) if word[i : i + 2] not in _GENERIC)
    return result


_STOP_REPLY = re.compile(
    r"^(?:请|你|先)?(?:别(?:再)?回(?:复)?(?:我)?了|(?:不用|不必|不要)(?:再)?回(?:复)?(?:我)?了?|停止回复)[。!！~～. ]*$"
)


def stop_reply(text: str) -> bool:
    """Only a standalone imperative, never a quote or a statement about somebody else."""
    return bool(_STOP_REPLY.fullmatch(text.strip()))


def ending(text: str) -> bool:
    text = text.strip()
    return bool(_END.fullmatch(text) or _STOP.search(text) or stop_reply(text))


def usable(n: ConversationNode) -> bool:
    return not (
        n.metadata.get("image_blocked")
        or n.metadata.get("hidden")
        or n.metadata.get("recalled")
        or n.metadata.get("deleted")
        or n.metadata.get("merged_into")
    )


@dataclass(slots=True)
class ThreadState:
    owner: str
    updated: float
    latest: str
    question: str = ""
    awaiting: str = ""
    correction: str = ""
    joke: str = ""
    closed: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "speaker_focus": self.owner,
            "pending_question": self.question,
            "waiting_feedback": self.awaiting,
            "pending_correction": self.correction,
            "shared_joke": self.joke,
            "topic_closed": self.closed,
            "updated_at": self.updated,
        }

    def anchors(self) -> tuple[str, ...]:
        return tuple(x for x in (self.correction, self.awaiting, self.question, self.joke, self.latest) if x)


class ThreadBook:
    """Volatile reference IDs only. Session or persona changes discard the entire book."""

    def __init__(self, dag: Any) -> None:
        self.dag = dag
        self.entries: dict[str, ThreadState] = {}
        self.lifetime = 900.0

    def active(self, tid: str, ts: float) -> ThreadState | None:
        item = self.entries.get(tid)
        if not item or tid not in self.dag.topics or not 0 <= ts - item.updated <= self.lifetime:
            return None
        return item

    def prune(self, now: float) -> None:
        for tid, s in list(self.entries.items()):
            if tid not in self.dag.topics or now - s.updated > self.lifetime or s.latest not in self.dag.nodes:
                del self.entries[tid]
                continue
            for field in ("question", "awaiting", "correction", "joke"):
                n = self.dag.nodes.get(getattr(s, field))
                if not n or n.topic_id != tid or now - n.timestamp > self.lifetime or not usable(n):
                    setattr(s, field, "")

    def state_for(self, tid: str, now: float) -> dict[str, Any]:
        s = self.active(tid, now)
        return s.public() if s else {}

    def record(self, n: ConversationNode, *, answered: ConversationNode | None = None, closing: bool = False) -> None:
        if not usable(n) or not n.topic_id:
            return
        ts, tid = n.timestamp, n.topic_id
        s = self.entries.get(tid)
        if s and ts < s.updated:
            return
        if not s or ts - s.updated > self.lifetime:
            s = ThreadState(n.user_id, ts, n.msg_id)
            self.entries[tid] = s
        if answered is not None:
            if s.closed or not usable(answered):
                return
            s.owner = answered.user_id
            if s.question == answered.msg_id:
                s.question = ""
            if s.correction == answered.msg_id:
                s.correction = ""
            if _QUESTION.search(n.text) or _RESULT.search(n.text):
                s.awaiting = n.msg_id
            elif s.awaiting and not _TRY.fullmatch(answered.text.strip()):
                s.awaiting = ""
        else:
            if s.closed and not closing:
                s = ThreadState(n.user_id, ts, n.msg_id)
                self.entries[tid] = s
            if s.owner != n.user_id:
                s.question = s.correction = s.awaiting = s.joke = ""
            s.owner = n.user_id
            if _CORRECT.search(n.text.strip()):
                s.correction = n.msg_id
            if _QUESTION.search(n.text):
                s.question = n.msg_id
            if s.awaiting and not _NOISE.fullmatch(n.text.strip()) and not _TRY.fullmatch(n.text.strip()):
                s.awaiting = ""
        if _JOKE.search(n.text):
            s.joke = n.msg_id
        s.latest = n.msg_id
        s.updated = ts
        if closing:
            s.closed = True
            s.question = s.awaiting = s.correction = s.joke = ""
        if len(self.entries) > 96:
            self.entries.pop(min(self.entries, key=lambda k: self.entries[k].updated))

    def acknowledged_trial(self, node: ConversationNode, route: RoutingResult) -> bool:
        state = self.active(route.topic_id, node.timestamp)
        return bool(state and state.awaiting and state.owner == node.user_id and _TRY.fullmatch(node.text.strip()))

    def close(self, tid: str, ts: float) -> None:
        if s := self.active(tid, ts):
            s.closed = True
            s.question = s.awaiting = s.correction = s.joke = ""

    def previous(self, node: ConversationNode, bot_id: str) -> Iterable[tuple[str, ThreadState]]:
        """Only the questioner's own active threads. A switch to somebody else is a boundary."""
        cutoff = node.timestamp - self.lifetime
        for h in reversed(self.dag.get_recent_nodes(0)):
            if h.timestamp >= node.timestamp or h.is_bot or h.user_id != node.user_id:
                continue
            if h.timestamp < cutoff:
                break
            parent = self.dag.quoted(h) if h.reply_to_id else None
            quoted = quote_author(h.metadata) or (parent.user_id if parent else "")
            if (
                ending(h.text)
                or (h.reply_to_id and not quoted)
                or _SHIFT.search(h.text)
                or switched(h, node.user_id, bot_id)
                or (h.mentioned_users and bot_id not in h.mentioned_users)
                or (quoted and quoted not in (bot_id, node.user_id) and bot_id not in h.mentioned_users)
            ):
                cutoff = h.timestamp
                break
        for tid, s in self.entries.items():
            if (
                s.owner == node.user_id
                and not s.closed
                and cutoff < s.updated <= node.timestamp
                and self.active(tid, node.timestamp)
                and s.latest != node.msg_id
            ):
                yield tid, s

    def continuity(self, node: ConversationNode, bot_id: str) -> tuple[str, str, float]:
        """Evidence for restoring context, never permission to address a speaker."""
        text = node.text.strip()
        if (
            _SHIFT.search(text)
            or not usable(node)
            or node.reply_to_id
            or quote_author(node.metadata)
            or node.metadata.get("image_attachments")
            or node.metadata.get("reply_image_attachments")
            or "[图片]" in text
            or node.metadata.get("multi_speaker_ambient")
            or node.mentioned_users
            and bot_id not in node.mentioned_users
        ):
            return "", "", 0.0
        if not (
            ending(text)
            or _TRY.fullmatch(text)
            or _CORRECT.match(text)
            or (
                _FOLLOW.match(text)
                and len(text) <= 48
                and not re.match(
                    r"^(?:这个|那个|那边|那种|这样|这次)(?!呢|吗|怎么|如何|办|还|也|不行|没|一样|就|[？?，,。！!]|$)",
                    text,
                )
            )
        ):
            return "", "", 0.0
        matches = []
        for tid, s in self.previous(node, bot_id):
            latest = self.dag.nodes.get(s.latest)
            if not latest or not usable(latest):
                continue
            if re.match(r"^(?:那如果|那要是|那现在|这次|接下来|改完|换完|那个|这个).{5,}", text) and not (
                text_keys(latest.text).intersection(text_keys(text)) or re.search(r"还是不行|试过|还报错|再试", text)
            ):
                continue
            if s.awaiting and node.timestamp - s.updated <= min(600, self.lifetime):
                matches.append((tid, s.awaiting, 0.88))
            elif (
                latest.is_bot
                and node.timestamp - s.updated <= 120
                and (_CORRECT.match(text) or ending(text) or _FOLLOW.match(text))
            ):
                matches.append((tid, s.latest, 0.86))
            elif s.question and node.timestamp - s.updated <= 90 and _CORRECT.match(text):
                matches.append((tid, s.question, 0.86))
        if len(matches) != 1:
            return "", "", 0.0
        candidate = self.dag.nodes.get(matches[0][1])
        if (
            not candidate
            or not usable(candidate)
            or candidate.metadata.get("image_attachments")
            or candidate.topic_id != matches[0][0]
            or not 0 <= node.timestamp - candidate.timestamp <= min(600, self.lifetime)
        ):
            return "", "", 0.0
        return matches[0]

    def commit(self, node: ConversationNode, route: RoutingResult, *, bot_id: str, allow: bool) -> None:
        """Update only after validating the final route and the turn epoch."""
        if (
            not allow
            or not usable(node)
            or node.metadata.get("image_attachments")
            or node.metadata.get("reply_image_attachments")
        ):
            return
        state = self.active(route.topic_id, node.timestamp)
        if not node.reply_to_id and state and not state.closed and state.owner == node.user_id:
            parent = self.dag.nodes.get(state.latest)
            other = bool(node.mentioned_users and bot_id not in node.mentioned_users) or bool(
                quote_author(node.metadata)
            )
            if (
                parent
                and parent.is_bot
                and usable(parent)
                and not other
                and route.topic_confidence >= 0.8
                and route.bot_is_addressee
                and not ending(node.text)
                and not _SHIFT.search(node.text)
                and route.topic_id != node.msg_id
                and not node.metadata.get("image_attachments")
            ):
                self.dag.link_inferred_reply(node.msg_id, parent.msg_id, confidence=route.topic_confidence)
        if node.topic_id:
            self.record(node, closing=ending(node.text))

    def candidates(self, node: ConversationNode, window: float) -> list[dict[str, Any]]:
        """Bound ranking calls to eight documents. Reserve room for a displaced, grounded discussion."""
        self.lifetime = min(self.dag.ttl_seconds, window)
        keys = text_keys(node.text)
        items = []
        group = group_scope(self.dag.umo)
        for topic in self.dag.topics.values():
            if topic.created_at > node.timestamp or node.timestamp - topic.updated_at > window:
                continue
            state = self.active(topic.topic_id, node.timestamp)
            if state and state.closed and node.topic_id != topic.topic_id:
                continue
            rows = [
                self.dag.nodes[m]
                for m in topic.message_ids
                if m in self.dag.nodes
                and m != node.msg_id
                and 0 <= node.timestamp - self.dag.nodes[m].timestamp <= window
                and usable(self.dag.nodes[m])
                and not self.dag.nodes[m].metadata.get("multi_speaker_ambient")
                and (not group or _topic_text(self.dag.nodes[m].text))
            ]
            if not rows:
                continue
            rows.sort(key=lambda r: r.timestamp)
            recent = rows[-3:]
            if state and state.owner == node.user_id:
                anchors = set(state.anchors())
                extra = next(
                    (h for h in reversed(rows[:-3]) if h.msg_id in anchors and (h.is_bot or h.user_id == node.user_id)),
                    None,
                )
                if extra:
                    recent = [extra, *recent[-2:]]
            desc = {
                "id": topic.topic_id,
                "summary": rows[0].text.strip()[:48] or topic.topic_id,
                "recent_messages": [h.text[:200] for h in recent],
            }
            items.append((rows[-1].timestamp, desc, rows, state))
        items.sort(key=lambda e: e[0], reverse=True)
        pick = items[:8]
        if len(items) > 8 and keys:
            rescues = []
            for stamp, item, rows, _state in items[8:]:
                same = [x for x in rows if x.user_id == node.user_id]
                if not same:
                    continue
                shared = max(len(keys & text_keys(x.text)) for x in same[-4:])
                if shared >= 2:
                    rescues.append((shared, stamp, item))
            if rescues:
                winners = sorted(rescues, key=lambda v: (v[0], v[1]), reverse=True)[:2]
                return [v[1] for v in pick[: 8 - len(winners)]] + [e[2] for e in winners]
        return [e[1] for e in pick]
