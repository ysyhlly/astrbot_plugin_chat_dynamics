"""Group-only topic continuity for related fragments and uniquely answerable questions.

This layer has no right to create a platform reply, revive a bot thread or choose
a peer. Its evidence is re-read under the turn lock after any async ranking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from .graph_identity import quote_author
from .recipient_candidates import CLOCK_HM, EDGE, Plan, Result, answer_shape, directed, is_text
from .recipient_review import _PLURAL, _UNTRUSTED
from .topic_state import ending, usable

# Only dependent clauses, not every short sentence sent by the same speaker.
_DEGREE = re.compile(
    r"^(?:这(?:样|个)?|那(?:样|个)?)?(?:是不是|会不会|会否|难道不|感觉|好像|未免|也|有点|有些|有点儿|太|这么|那么)"
    r"(?:也|还|稍微|有点儿?|有些|有那么点|不|太|过于|挺|真|这么|那么|很|蛮){0,4}"
    r"(?:早|迟|晚|快|慢|久|近|远|长|短|贵|便宜|高|低|多|少|大|小|急|难|简单|麻烦|离谱|夸张|抽象|奇怪|可惜|危险|浪费|重|轻|好看|难看|合适|合理|不对劲|尴尬)"
    r"(?:了|点|一点|些|吧|啊|呀|嘛|呢|吗|啦|诶|哇|哦|[。！？!?,，~～ ])*$"
)
_SUPPLEMENT = re.compile(
    r"^(?:我(?:刚才|刚刚)?(?:说错|打错|写错|漏说|发错)了?|更正一下|补充一下|再补充一句|接上条|"
    r"接着我刚才|我的意思是|我指的是|准确来说|准确地说|也就是说|换句话说|说白了|之所以|"
    r"结果却|结果还是|然而却|但是还是|可是还是|主要是因为|因为刚才|所以才|所以说|不然的话)"
)
_EXAMPLE = re.compile(r"(?:如下|包括|分别是|准备买|要买|需要|比如|举个例子|具体是|原因是|我想说)[：:]$")
_BOUNDARY = re.compile(
    r"^(?:换个话题|换个问题|题外话|岔开|问个别的|顺便问|另外|另一个|说点别的|先不聊|先不说|"
    r"话说|大家|各位|你们|有没有人|谁知道|兄弟们|大伙|请问|有人|你[们好]|[/!！])"
)
_BAD = re.compile(
    r"@|＠|\[CQ:|https?://|file:|base64:|(?:系统|管理员)提示[：:]|(?:换个话题|另一个问题|顺便问|题外话)", re.I
)
_MEDIA = re.compile(r"^(?:\[(?:图片|表情|动画表情|表情包|贴纸)\]\s*)+$")
_AMOUNT = re.compile(
    r"^(?:(?:我)?(?:买成|买的|花了|花|大概|差不多|好像|才|就|要|得|卖|只要|不到|总共|一共|约|是|原价|到手价?)[，, ]*){0,3}"
    r"(?:\d{1,6}(?:\.\d+)?|[零〇一二三四五六七八九十百千万两]+)(?:[kKwW万千百]|元|块钱?|刀|米)?"
    r"(?:左右|上下|多|人民币|吧|啊|呀|呢|哦|包邮|含邮|到手|买的|入的|二手的?|全新|[，,。！!~～ ])*$"
)
_TIME = re.compile(
    r"^(?:(?:今天|明天|后天|明早|今晚|晚上|下午|中午|上午|早上|早晨|凌晨|大约|大概|差不多|约|就|得|是|要|定在)[，, ]*){0,3}"
    r"(?:[0-9一二两三四五六七八九十]{1,3}点(?:半|一刻|三刻|[0-9一二三四五六七八九十]{1,3}分?)?|"
    rf"{CLOCK_HM})"
    r"(?:左右|以后|之后|前后|之前|开始|上号|有空|可以|到|出发|集合|就行|都行|可以的|吧|啊|呀|呢|哦|了|[，,。！!~～ ])*$"
)
_PRICE_Q = re.compile(r"多少钱|多少[元块]|多贵|价[钱格位]|花了多少|买了多少|多少买|几块|多少米|什么价|预算多少")
_CLOCK_Q = re.compile(r"几点|何时|什么时候|啥时候|晚上.*(?:来|上|约|开|玩|打).*吗")
_EXCLUDE = (
    "at_all",
    "is_private",
    "multi_speaker_ambient",
    "merged",
    "merged_into",
    "forwarded",
    "is_forward",
    "vision",
    "image_caption",
    "sticker_description",
    "reply_image_attachments",
    "reply_to_id",
    "mentioned_ids",
    "reply_to_text",
    "reply_text",
)


@dataclass(frozen=True, slots=True)
class Anchor:
    kind: str
    mid: str
    uid: str
    topic: str
    stamp: float
    text: str = field(repr=False)
    via: tuple[tuple[str, float], ...] = ()
    tentative_recipient: str = ""


def _safe(n, bot):
    return (
        n.user_id
        and n.user_id != bot
        and not n.is_bot
        and usable(n)
        and not n.reply_to_id
        and not quote_author(n.metadata)
        and not n.mentioned_users
        and not any(n.metadata.get(k) for k in _EXCLUDE)
        and not ending(n.text)
        and not _BAD.search(n.text)
        and not _UNTRUSTED.search(n.text)
        and not _BOUNDARY.search(n.text.strip())
    )


def _prior(dag, node):
    items = dag.get_recent_nodes(0)
    for i in range(len(items) - 1, -1, -1):
        if items[i] is node:
            return items[max(0, i - 12) : i][::-1]
    return []


def _available(dag, n, node, bot, *, tentative_recipient=""):
    if not _safe(n, bot) or not n.topic_id or not is_text(n) or directed(dag, n):
        return False
    edge = n.metadata.get(EDGE) or {}
    if n.metadata.get("qq_sticker_indices") or (edge.get("to") and not tentative_recipient):
        return False
    state = dag.threads.active(n.topic_id, node.timestamp)
    return bool(state and not state.closed and state.latest == n.msg_id and state.owner == n.user_id)


def _fragment(dag, node, plan, rows):
    via = []
    for n in rows:
        if n.user_id != node.user_id or not 0 <= node.timestamp - n.timestamp <= 30 or not _safe(n, plan.bot):
            return None
        if _MEDIA.fullmatch(n.text.strip()) and (n.metadata.get("is_sticker") or n.metadata.get("qq_sticker_indices")):
            if (
                len(via) >= 2
                or n.topic_id not in ("", n.msg_id)
                or n.parent_ids
                or n.child_ids
                or (n.metadata.get(EDGE) or {}).get("to")
            ):
                return None
            via.append((n.msg_id, n.timestamp))
            continue
        if not _available(dag, n, node, plan.bot):
            return None
        prev, text = n.text.strip(), plan.text
        if len(prev) < 3 or not re.search(r"[a-z0-9\u3400-\u9fff]{2}", prev, re.I):
            return None
        if len(text) > 64 or _PLURAL.search(text) or re.search(r"你|您|谁|各位", text):
            return None
        if not (
            _DEGREE.fullmatch(text)
            or _SUPPLEMENT.match(text)
            or (_EXAMPLE.search(prev) and not re.search(r"[?？]|吗$|呢$|怎么|是不是|几点|多少", text))
        ):
            return None
        return Anchor("fragment", n.msg_id, n.user_id, n.topic_id, n.timestamp, n.text, tuple(reversed(via)))
    return None


def _answer(dag, node, plan, rows):
    text = plan.text
    clock, cost = _TIME.fullmatch(text), _AMOUNT.fullmatch(text)
    if not (clock or cost):
        return None
    matches = []
    for n in rows:
        if not 0 <= node.timestamp - n.timestamp <= 90:
            break
        if n.user_id == node.user_id and (
            n.mentioned_users or n.reply_to_id or ending(n.text) or _BOUNDARY.search(n.text)
        ):
            return None
        if not is_text(n) or not answer_shape(n.text, text):
            continue
        if (cost and _PRICE_Q.search(n.text)) or (clock and _CLOCK_Q.search(n.text)):
            matches.append(n)
    if len(matches) != 1:
        return None
    n = matches[0]
    # A new question following a different question may have been weakly attributed
    # to the only previous speaker. This is not an explicit audience. Require two
    # independent exact matches before using such a question, and preserve its direction.
    edge = n.metadata.get(EDGE) or {}
    tentative = ""
    if (
        edge.get("source") == "question"
        and edge.get("active") is False
        and edge.get("kind") == "single"
        and len(edge.get("to") or ()) == 1
        and edge["to"][0] not in (plan.bot, n.user_id)
        and n.topic_id == n.msg_id
    ):
        tentative = edge["to"][0]
    if n.user_id == node.user_id or not _available(dag, n, node, plan.bot, tentative_recipient=tentative):
        return None
    if [p.line.mid for p in plan.picks if p.answer] != [n.msg_id]:
        return None
    return Anchor("answer", n.msg_id, n.user_id, n.topic_id, n.timestamp, n.text, tentative_recipient=tentative)


def freeze(dag, node, plan: Plan) -> Anchor | None:
    """A frozen, bounded anchor. Never infer from proximity or from a media placeholder by itself."""
    if not _safe(node, plan.bot) or not is_text(node) or plan.ongoing or not plan.text or len(plan.text) > 64:
        return None
    if plan.fixed and plan.fixed.source not in ("no_candidate", "continuation"):
        return None
    rows = _prior(dag, node)
    return _fragment(dag, node, plan, rows) or _answer(dag, node, plan, rows)


def finish(dag, node, route, plan: Plan, now):
    """Only supplement an unresolved discussion. An independent speech cue is mandatory."""
    anchor = plan.topic_anchor
    plan.topic_anchor = None
    model = route.trace.get("threadlm") or {}
    if (
        not anchor
        or plan.result.source == "stale"
        or plan.ongoing
        or plan.scope != dag.umo
        or plan.rank not in ("skip", "ok")
        or route.trace.get("stage") in ("ambiguous", "rerank_error")
        or model.get("status") not in ("abstain", "agree", "self")
        or model.get("parent") not in (None, "", anchor.mid)
        or (anchor.tentative_recipient and (model.get("status") != "agree" or model.get("parent") != anchor.mid))
        or route.topic_id not in ("", node.msg_id, anchor.topic)
        or route.topic_confidence >= 0.65
        or route.explicit_mention
        or route.explicit_reply_to_bot
        or route.vocative_mention
        or route.ongoing_bot_thread
        or route.bot_is_addressee
        or route.trace.get("quote")
        or route.trace.get("hint") not in (None, "", anchor.topic)
        or plan.review not in ("skip", "unconfigured")
        or not anchor.stamp <= node.timestamp <= now <= anchor.stamp + min(dag.threads.lifetime, dag.ttl_seconds)
        or now - node.timestamp > 30
        or freeze(dag, node, plan) != anchor
    ):
        return route
    state = dag.threads.active(anchor.topic, now)
    if not state or state.closed:
        return route
    r = plan.result
    if anchor.kind == "fragment":
        if r.targets or r.source not in ("threadlm_self", "continuation", "no_candidate", "insufficient"):
            return route
        if r.evidence and r.evidence != (anchor.mid,):
            return route
        if r.kind != "self":
            plan.result = Result("self", "fragment", (), 0.0, (anchor.mid,))
    elif r.source != "answer" or r.targets != (anchor.uid,) or r.evidence != (anchor.mid,):
        return route
    link = {"kind": anchor.kind, "parent": anchor.mid, "via": [mid for mid, _ in anchor.via]}
    trace = dict(
        route.trace,
        source="continuation" if anchor.kind == "fragment" else "answer",
        stage="topic_join",
        parent=anchor.mid,
        topic_link=link,
        hint="",
    )
    trace.pop("hint_score", None)
    return replace(route, topic_id=anchor.topic, topic_confidence=0.78, trace=trace)
