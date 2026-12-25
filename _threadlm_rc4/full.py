from __future__ import annotations

import re

from . import review
from .ranking import _features as _features
from .ranking import _rank as _rank
from .recovery import ANNOUNCEMENT, FRESH, STATE_REPORT, STOP, _shape
from .relations import explicit_edge

COVERAGE_MODES = ("all", "forced", "adaptive")
NO_TOPIC_MODES = ("off", "root", "self", "previous")
HARD_SOURCE = frozenset(("mention", "vocative", "quote", "quote_author", "all", "unresolved_name", "correction"))
SELF_CONTINUE = (
    "而且",
    "以及",
    "还有一点",
    "还有就是",
    "另外还",
    "我再",
    "我接着",
    "我这边还",
    "还没修",
    "还没完",
    "顺便补",
    "也就是说",
    "结果发现",
    "准确点",
    "准确来说",
    "具体来说",
    "刚才说的",
    "接上",
    "继续说",
    "接着说",
    "漏掉",
    "对了还有",
    "再补",
    "还有一句",
    "还有一件",
)


def _root_id(m, active):
    out = "t:" + m.mid
    existing = {p.tid for p in active}
    existing.update(p.recovered.topic for p in active if p.recovered and p.recovered.topic)
    while out in existing:
        out = "t:" + out
    return out


_ADDITION = re.compile(
    r"^(?:又或者|所以我|并且|所以说|不对我|其实我|然后|就是说|之前说|还有|就是我|再加上|另一个|顺便说|我还"
    r"|(?:and|also|or|so|but|i mean|except|because|plus|that is|which|as well|btw)\b)"
)


def _fragment(state, active, own, distance, shared):
    """Look for a continuation within a short burst, even across unrelated interruptions."""
    q = state.enc
    uid = state.msg.uid
    now = state.msg.stamp
    if (
        distance > 5
        or now - own.msg.stamp > 60
        or q.flags & {"reply", "noise", "vague", "question", "echo", "binary"}
        or q.ask
        or state.act.answers
        or FRESH.match(q.raw)
        or STATE_REPORT.match(q.raw)
        or ANNOUNCEMENT.search(q.raw)
    ):
        return False
    # Arrival order, not timestamp inequality: multiple turns may share a clock tick.
    for p in reversed(active[len(active) - distance + 1 :]):
        if p.explicit and uid not in p.to:
            continue
        if p.enc.ask or "question" in p.enc.flags or q.bi & p.enc.bi or q.ascii & p.enc.ascii:
            return False
    if shared or q.raw.startswith(SELF_CONTINUE) or _ADDITION.match(q.raw):
        return True
    if distance == 1 and own.msg.text.rstrip().endswith(("，", ",", "：", ":", "、", "……", "...")):
        return True
    # A real self-quote may indicate a series of edits. Never count a previous fallback.
    for p in reversed(active):
        if p.msg.stamp is None or now - p.msg.stamp > 120 or p.enc.flags & {"shift", "close"}:
            break
        if STOP.search(p.enc.raw) or (p.act and p.act.stop):
            break
        if p.msg.uid == uid and p.msg.quote and p.parent == p.msg.quote and p.confirmed_target == uid:
            return True
    return False


def _competing_peer(state, active, own, prefer_previous, shared):
    """Keep a new root when another participant is still a plausible recipient."""
    cue = state.enc
    now = state.msg.stamp
    continuation = cue.raw.startswith(SELF_CONTINUE)
    reaction = bool(cue.flags & {"vague", "noise", "binary", "echo", "question"} or state.act.answers)
    after_own = True
    for p in reversed(active):
        if p is own:
            after_own = False
            continue
        t = p.msg
        if t.stamp is None or now - t.stamp > 120:
            break
        if t.uid == state.msg.uid or not p.enc.usable or t.media or any(t.visual):
            continue
        if p.explicit and state.msg.uid not in p.to:
            continue
        if p.enc.flags & {"shift", "close"} or STOP.search(p.enc.raw):
            break
        if after_own and (p.enc.ask or "question" in p.enc.flags or cue.bi & p.enc.bi or cue.ascii & p.enc.ascii):
            return True
        if prefer_previous:
            # An earlier call may already have been answered by the speaker's last turn.
            if cue.answer & p.enc.ask:
                return True
            continue
        age = now - t.stamp
        if p.explicit and state.msg.uid in p.to:
            return True
        if age < 3.7 * (1 + 0.066 * min(len(cue.raw), 38)):
            continue
        asked = bool(p.enc.ask or "question" in p.enc.flags)
        paired = bool(cue.answer & p.enc.ask)
        repeated = bool(cue.bi & p.enc.bi or cue.ascii & p.enc.ascii)
        if paired or (asked and reaction) or (repeated and not shared):
            return True
        if continuation or shared:
            continue
        return True
    return False


def _previous_self(state, active, *, prefer_previous=False, opening=False):
    """Connect a recent same-speaker continuation, including very short adjacent fragments."""
    q = state.enc
    m = state.msg
    if m.stamp is None:
        return None
    for d, p in enumerate(reversed(active), 1):
        if (
            d > (32 if prefer_previous else 12)
            or p.msg.stamp is None
            or not 0 <= m.stamp - p.msg.stamp <= (900 if prefer_previous else 120)
        ):
            return None
        if p.enc.flags & {"shift", "close"} or STOP.search(p.enc.raw) or (p.act and p.act.stop):
            return None
        if p.msg.uid != m.uid:
            if p.explicit and m.uid in p.to:
                return None
            continue
        if p.msg.hidden or p.msg.media or not p.enc.usable or any(p.msg.visual):
            return None
        if state.act and p.act and state.act.axes and p.act.axes and not state.act.axes & p.act.axes:
            return None
        if q.flags & {"new", "report", "shift", "room", "second"}:
            return None
        lexical = bool(q.bi & p.enc.bi or q.ascii & p.enc.ascii or len(q.uni & p.enc.uni) >= 2)
        fragment = _fragment(state, active, p, d, lexical)
        if p.explicit and p.to and p.to != (m.uid,):
            # Only the broader mode can group a second bubble after an addressed message.
            # It points to the same speaker and never recovers the previous addressee.
            if not (prefer_previous and fragment and explicit_edge(p)):
                return None
        if fragment:
            return p
        if opening or _competing_peer(state, active, p, prefer_previous, lexical):
            return None
        if prefer_previous:
            # This is a user-selected placement, never proof of a conversational link.
            return p
        continuation = bool(
            q.raw.startswith(SELF_CONTINUE)
            or (
                not q.flags & {"noise", "vague", "question", "echo", "binary"}
                and not state.act.answers
                and (q.flags & {"follow", "feedback"} or q.raw.startswith(("然后", "我还", "顺带")))
            )
        )
        if (
            lexical
            or continuation
            or (
                d == 1
                and m.stamp - p.msg.stamp <= 18
                and len(q.raw) <= 8
                and not q.flags & {"noise", "vague", "question", "echo", "binary"}
                and not state.act.answers
            )
        ):
            return p
        return None
    return None


def _to_self(state, active, out, mode, trace, ranked):
    from .recovery import Attribution

    m = state.msg
    f = state.enc.flags
    if (
        mode == "off"
        or out["addressee_ids"]
        or out["reply_to_id"]
        or out["quoted_id"]
        or out["topic_status"] in ("continued", "provided")
        or m.quote
        or m.mentions
        or m.author
        or m.topic
        or m.label
        or m.media
        or any(m.visual)
        or not state.enc.usable
        or state.act is None
        or state.act.stop
        or state.act.mode != "text"
        or f & {"shift", "room", "report", "close", "correction"}
        or STOP.search(state.enc.raw)
        or out["reason"] in ("competing", "unavailable_quote", "unresolved_name", "different_event")
        or out["addressee_source"] not in ("opening", "insufficient", "continuation")
        or out["addressee_kind"] in ("multi",)
        or "@" in m.text
        or "＠" in m.text
    ):
        return
    # A newly detected opening needs a connective or evidence of a continuing burst.
    continuation = out["topic_status"] == "unknown" or state.enc.raw.startswith(SELF_CONTINUE)
    if mode == "previous":
        p = _previous_self(state, active, prefer_previous=True)
    else:
        p = _previous_self(state, active, opening=not continuation) if mode == "self" else None
    topic = p.tid if p else out["topic_id"] or _root_id(m, active)
    if p and p.recovered and p.recovered.reason in ("self_fallback", "self_root"):
        topic = p.recovered.topic
    if p and p.recovered and not p.recovered.user:
        topic = "t:" + p.msg.mid
    reason = "self_fallback" if p else "self_root"
    out.update(
        addressee_ids=[m.uid],
        addressee_kind="self",
        addressee_source="fallback",
        topic_id=topic,
        topic_status="continued" if p else "new",
        topic_label=(p.title if p else state.title) or None,
        reply_to_id=p.msg.mid if p else None,
        reply_to_user_id=m.uid if p else None,
        reply_source="self_fallback" if p else "none",
        reply_text=p.msg.text if p and mode != "previous" else None,
        reason=reason,
    )
    state.recovered = Attribution(m.uid, p.msg.mid if p else "", topic, reason)
    if trace or ranked:
        audit = out.setdefault("trace", {"candidates": [], "tokens": {}})
        audit["tokens"] = {
            "recipient": [],
            "reply": [],
            "topic": [{"id": topic, "score": 1.0, "label": out["topic_label"]}],
        }
        if trace:
            audit["fallback"] = {"kind": reason, "base_reason": state.reason}


def _semantic_state(state, out):
    m = state.msg
    if m.quote:
        if not out["reply_to_id"]:
            return "unavailable_quote"
        if out["reply_to_user_id"] == m.uid:
            return "self_quote"
        return "quote"
    if m.topic or m.label:
        return "provided"
    if m.mentions or out["addressee_source"] in HARD_SOURCE:
        if out["reason"] == "unresolved_name":
            return "unresolved_name"
        if out["addressee_source"] == "correction":
            return "self_reply" if out["reply_to_id"] else "self"
        return "public" if out["addressee_kind"] == "room" else "addressed"
    if m.author:
        return "quote_author"
    if STOP.search(state.enc.raw) or (state.act and state.act.stop):
        return "stop"
    if "shift" in state.enc.flags:
        return "new_topic"
    if "room" in state.enc.flags or out["addressee_source"] in ("all", "public"):
        return "public"
    if out["reply_to_id"]:
        return "self_reply" if out["reply_to_user_id"] == m.uid else "reply"
    if out["addressee_ids"]:
        return "self" if out["addressee_kind"] == "self" else "recipient"
    if out["topic_status"] == "continued":
        return "topic"
    if m.media or any(m.visual):
        return "media"
    if not m.text.strip():
        return "no_content"
    if out["reason"] == "competing":
        return "ambiguous"
    if not state.enc.usable or state.enc.flags & {"vague", "noise", "echo"}:
        return "reaction"
    if "report" in state.enc.flags:
        return "reported_speech"
    if out["topic_status"] == "new":
        return "new_topic"
    if out["addressee_kind"] == "self":
        return "self"
    return "unresolved"


def _competing_questions(state, active):
    """A plausible answer to multiple open questions is not evidence of a new self-thread."""
    q = state.enc
    if not q.answer and not q.flags & {"binary", "vague", "echo"}:
        return False
    count = 0
    replied = set()
    for p in reversed(active):
        if (
            p.enc.flags & {"shift", "close"}
            or STOP.search(p.enc.raw)
            or (p.act and p.act.stop and "question" not in p.enc.flags)
        ):
            break
        if p.msg.uid == state.msg.uid:
            if p.msg.quote:
                replied.add(p.msg.quote)
            continue
        if p.msg.mid in replied or p.msg.media or (p.explicit and state.msg.uid not in p.to):
            continue
        matches_unit = bool(q.answer & p.enc.ask)
        matches_short = bool(
            q.flags & {"binary", "vague", "echo"} and p.enc.flags & {"question", "open"} and not q.answer
        )
        if matches_unit or matches_short:
            count += 1
            if count > 1:
                return True
    return False


def _estimate_allowed(state, active, item, out):
    """Even the offline projection needs evidence that this could be a reply."""
    q = state.enc
    p = item.turn
    if p.act is None or p.act.stop or p.enc.flags & {"report", "close", "shift"}:
        return False
    if any(
        r.act and r.act.stop or r.enc.flags & {"shift", "close"} or STOP.search(r.enc.raw)
        for r in active[len(active) - item.position + 1 :]
    ):
        return False
    if out["addressee_ids"]:
        return True
    if (
        not q.usable
        or q.flags & {"new", "report"}
        or FRESH.match(q.raw)
        or STATE_REPORT.match(q.raw)
        or ANNOUNCEMENT.search(q.raw)
    ):
        return False
    if item.age > 240 or item.lag < 3.7:
        return False
    return bool(
        _shape(q, state.act)
        or q.answer & p.enc.ask
        or q.bi & p.enc.bi
        or q.ascii & p.enc.ascii
        or len(q.uni & p.enc.uni) > 1
    )


def complete(state, active, out, coverage, no_topic, trace, ranked, *, graph=None):
    """Always label a visible turn. ID-only conditional guesses have no effect on history."""
    m = state.msg
    kind = _semantic_state(state, out)
    conflicting = not out["reply_to_id"] and _competing_questions(state, active)
    if (
        kind in ("new_topic", "unresolved", "reaction", "self")
        and not (
            out["reply_to_id"] or out["addressee_ids"] or state.enc.flags & {"shift", "room", "correction", "report"}
        )
        and conflicting
    ):
        kind = "ambiguous"
    fixed = kind in (
        "quote",
        "unavailable_quote",
        "self_quote",
        "unresolved_name",
        "addressed",
        "quote_author",
        "provided",
    )
    has_payload = bool(m.text.strip() and not m.media and not any(m.visual))
    can_rank = not (fixed or m.mentions or m.author or m.quote or m.topic or m.label or not has_payload)
    best = None
    if coverage in COVERAGE_MODES and can_rank:
        items = _features(state, active, graph)
        actor = out["addressee_ids"][0] if len(out["addressee_ids"]) == 1 else ""
        ptr = out["reply_to_id"]
        # Keep RC3's conditional order independent of whether this turn is accepted.
        ordered, users = _rank(items, actor, ptr)
        if coverage == "adaptive":
            raw, speakers = _rank(items) if actor or ptr else (ordered, users)
            decision = review.decide(state, active, out, kind, conflicting, raw, speakers, SELF_CONTINUE)
            if decision:
                kind = review.apply(state, out, decision, trace, ranked)
                actor = out["addressee_ids"][0] if len(out["addressee_ids"]) == 1 else ""
                ptr = out["reply_to_id"]
        if ordered:
            p = ordered[0].turn
            top = min(len(ordered), ranked or 3)
            basis = "linked" if ptr == p.msg.mid else "recipient_only" if actor == p.msg.uid else "ranking"
            best = dict(
                user_id=p.msg.uid,
                msg_id=p.msg.mid,
                basis=basis,
                conditional=True,
                actionable=False,
                third_party=ordered[0].third,
                user_ids=users[: ranked or 3],
                msg_ids=[s.turn.msg.mid for s in ordered[:top]],
            )
            if trace:
                audit = out.setdefault("trace", {"candidates": [], "tokens": {}})
                audit["hypothesis"] = [
                    dict(
                        msg_id=s.turn.msg.mid,
                        position=s.position,
                        score=round(s.score, 4),
                        words=round(s.semantics, 4),
                        interaction=round(s.relation, 4),
                        mention_support=round(s.mention_support, 4),
                        history_support=round(s.history_support, 4),
                        to_other=s.third,
                    )
                    for s in ordered[:top]
                ]
    out["reply_hypothesis"] = best
    if kind not in (
        "stop",
        "public",
        "provided",
        "unavailable_quote",
        "quote_author",
        "addressed",
        "self_reply",
        "media",
        "ambiguous",
        "no_content",
        "unresolved_name",
    ):
        fallback = "root" if no_topic != "off" and out["reason"] == "review_standalone" else no_topic
        _to_self(state, active, out, fallback, trace, ranked)
        if out["reason"] in ("self_root", "self_fallback"):
            kind = out["reason"]
    # Explicitly opted-in offline projection. Preserve marked addresses and all stop boundaries.
    if (
        coverage == "forced"
        and best
        and not conflicting
        and not best["third_party"]
        and not STOP.search(ordered[0].turn.enc.raw)
        and out["reason"] != "different_event"
        and not out["reply_to_id"]
        and kind in ("new_topic", "unresolved", "recipient", "topic")
        and not state.enc.flags & {"shift", "room", "close", "report", "correction"}
        and not ("@" in m.text or "＠" in m.text)
        and out["addressee_source"] in ("opening", "insufficient", "model", "continuation")
        and out["addressee_kind"] not in ("self", "multi")
        and (not out["addressee_ids"] or out["addressee_ids"] == [best["user_id"]])
        and _estimate_allowed(state, active, ordered[0], out)
    ):
        if not out["addressee_ids"]:
            out.update(addressee_ids=[best["user_id"]], addressee_kind="single", addressee_source="estimate")
        out.update(
            reply_to_id=best["msg_id"],
            reply_to_user_id=best["user_id"],
            reply_source="estimate",
            reply_text=None,
            reason="forced_estimate",
        )
        if trace or ranked:
            audit = out.setdefault("trace", {"candidates": [], "tokens": {}})["tokens"]
            audit["recipient"] = [dict(id=best["user_id"], score=round(ordered[0].score, 4))]
            audit["reply"] = [dict(id=best["msg_id"], score=round(ordered[0].score, 4))]
        kind = "estimate"
    # anchor_id is a routing marker. A root never becomes a self-loop in a DAG.
    if kind == "unresolved" and not active:
        kind = "no_history"
    anchor = out["reply_to_id"] or (m.mid if kind in ("new_topic", "self_root") else None)
    out["route"] = dict(
        kind=kind,
        anchor_id=anchor,
        # Unassigned, ambiguous and excluded content are never counted as a resolved link.
        has_prior_link=bool(out["reply_to_id"]),
        competing_questions=conflicting,
        actor_ids=list(out["addressee_ids"]),
        topic_id=out["topic_id"],
        provisional=kind in ("estimate", "self_root", "self_fallback"),
        no_topic=no_topic,
        peer_hypothesis_only=bool(best and out["reply_to_id"] != best["msg_id"]),
    )
