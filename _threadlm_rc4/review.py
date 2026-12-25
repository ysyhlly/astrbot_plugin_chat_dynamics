"""Optional arbitration between the initial decision, the text ranker and turn-taking evidence.

Nothing here writes to the causal model state or the interaction history. The graph
uses the public attribution in the same way it uses other coverage decisions.
"""

from __future__ import annotations

import math
from collections import Counter

from . import recovery
from .acts import REPLY_SHAPE, TRANSITIONS
from .recovery import ANNOUNCEMENT, FRESH, STATE_REPORT, STOP, Attribution


def _overlap(q, k):
    return bool(q.bi & k.bi or q.ascii & k.ascii or len(q.uni & k.uni) >= 2 or q.answer & k.ask)


def _complements(state, prior):
    """A response can complete a speech act without sharing its keywords."""
    q, k = state.enc, prior.enc
    if "action" in k.flags and "feedback" in q.flags and "question" not in q.flags:
        return True
    if ("price" in q.ask and "purchase" in k.flags) or ("hour" in q.ask and "arrival" in k.flags):
        return True
    if "breakage" in k.flags and "advice" in q.flags:
        return True
    return bool(
        prior.act
        and any(
            weight >= 2 and event in prior.act.events
            for response in state.act.answers
            for event, weight in TRANSITIONS.get(response, {}).items()
        )
    )


def _review_existing(state, out, items, head, mass):
    """A new estimate cannot silently replace an already selected recipient."""
    user = out["addressee_ids"][0]
    mid = out["reply_to_id"]
    prior = (
        next((s for s in items if s.turn.msg.mid == mid), None)
        if mid
        else next((s for s in items if s.turn.msg.uid == user), None)
    )
    if not prior or out["reason"] not in ("model", "coverage_reply", "coverage_recipient"):
        return ""
    q = state.enc
    k = prior.turn.enc
    if _overlap(q, k) or _complements(state, prior.turn):
        return ""
    weak = not q.uni & k.uni
    if user != head.turn.msg.uid and not (prior.third or head.third) and (weak or mass >= 0.65):
        return "conflict"
    if not weak or q.ask or q.flags & {"second", "question"} or state.act.answers:
        return ""
    if FRESH.match(q.raw) or STATE_REPORT.match(q.raw) or ANNOUNCEMENT.search(q.raw):
        return "standalone"
    if (
        len(q.raw) >= 5
        and q.raw.endswith(("了", "呢", "呀", "啊", "吧", "啦"))
        and not (k.ask or "question" in k.flags or REPLY_SHAPE.match(q.raw))
        and not q.flags & recovery.DIRECT
    ):
        return "standalone"
    return ""


def _support(state, active, out, r, mass, pmass):
    """Score the actor and message independently. These are margins, not calibrated probabilities."""
    q, a = state.enc, state.act
    p = r.turn
    if (
        r.third
        or r.position > 18
        or r.age > 240
        or r.lag < 3.7
        or not p.enc.usable
        or p.act is None
        or p.act.stop
        or p.enc.flags & {"shift", "close", "report", "correction"}
        or p.reason == "unresolved_name"
        or "report_name" in p.enc.tags
        or out["reason"] in recovery.NO_REOPEN
        or out["reason"] in ("compatibility", "unresolved_name")
        or (out["topic_status"] == "continued" and out["topic_id"] != p.tid)
        or q.flags & recovery.BLOCKED
        or FRESH.match(q.raw)
        or STATE_REPORT.match(q.raw)
        or ANNOUNCEMENT.search(q.raw)
        or "newpossession" in q.tags
        or (a.fresh and not a.continuation)
        or (a.axes and p.act.axes and not a.axes & p.act.axes)
        or (q.answer and p.enc.ask and not q.answer & p.enc.ask)
        or any(p.enc.facets[key] and values.isdisjoint(p.enc.facets[key]) for key, values, _ in q.active_facets)
    ):
        return None
    if any(
        t.act is None
        or t.act.stop
        or STOP.search(t.enc.raw)
        or t.enc.flags & {"shift", "close"}
        or (t.msg.uid == state.msg.uid and t.msg.quote == p.msg.mid)
        for t in active[len(active) - r.position :]
    ):
        return None
    k = p.enc
    nearest = next((v for v in reversed(active) if v.msg.uid != state.msg.uid and v.enc.usable), None) is p
    local = r.position <= 4 and r.age <= 90
    recent_call = bool(r.incoming and r.after_self)
    shared = _overlap(q, k)
    question = bool(q.ask or "question" in q.flags)
    response = bool(q.flags & recovery.DIRECT or a.answers or REPLY_SHAPE.search(q.raw))
    short = len(q.raw) <= 3
    if not (
        response
        or shared
        or question
        or short
        or (recent_call and len(q.raw) <= 5 and not q.raw.endswith(("了", "呢", "啦", "呀", "啊")))
    ):
        return None
    if not (local or r.incoming or shared or r.question or r.relation >= 0.75):
        return None
    if not (response or question or shared or r.question or recent_call or (nearest and r.relation > 0.5)):
        return None
    x = recovery.inspect_turn(state.msg, q, a, active, out)
    aligned = bool(x and x.best.turn.msg.uid == p.msg.uid)
    same = bool(aligned and x.best.turn.msg.mid == p.msg.mid)
    if set(a.answers) & recovery.SOCIAL and not (r.incoming and r.after_self and r.question):
        return None
    if not x and not (recent_call or shared or nearest and r.after_self and r.question):
        return None
    support = x.person if aligned else (0.35 if x else 0.5)
    actor = (
        0.78 * mass
        + 0.22 * support
        + 0.055 * nearest
        + 0.04 * local
        + 0.04 * r.after_self
        + 0.04 * shared
        + 0.06 * question
        + 0.03 * bool(q.flags & {"vague", "echo", "noise"} or a.answers)
        - 0.05 * (r.position > 6)
        - 0.025 * (r.lag > 35 and not nearest)
    )
    pointer = (
        pmass
        + 0.075 * nearest
        + 0.055 * r.after_self
        + 0.035 * shared
        + 0.045 * bool(q.flags & {"vague", "echo", "noise"} or a.answers)
        + 0.04 * local
        + 0.05 * bool(same and x.link > 0.38)
        + 0.025 * question
        - 0.06 * (r.position > 4)
    )
    return actor, pointer, nearest, same, aligned, shared


def decide(state, active, out, kind, conflicting, ordered, users, continuation):
    """Return a public decision only on eligible unmarked text with a usable clock."""
    m, q, a = state.msg, state.enc, state.act
    if (
        not ordered
        or not users
        or not active
        or conflicting
        or kind not in ("new_topic", "topic", "recipient", "reply", "unresolved", "reaction")
        or m.hidden
        or m.quote
        or m.author
        or m.mentions
        or m.topic
        or m.label
        or m.media
        or any(m.visual)
        or m.stamp is None
        or any(p.msg.stamp is None for p in active)
        or not q.usable
        or len(q.raw) > 82
        or a is None
        or a.stop
        or a.mode != "text"
        or a.visual
        or STOP.search(q.raw)
        or "@" in m.text
        or "＠" in m.text
        or q.raw.startswith(recovery.QUOTE_START)
        or q.flags & {"shift", "room", "close", "report", "correction"}
        or "report_name" in q.tags
        or out["quoted_id"]
        or out["addressee_kind"] in ("multi", "self")
        or out["addressee_source"] not in ("insufficient", "opening", "model")
        or len(out["addressee_ids"]) > 1
    ):
        return None
    head = ordered[0]
    u = users[0]
    base = max(r.score for r in ordered)
    weights = Counter()
    for r in ordered:
        weights[r.turn.msg.uid] += math.exp(r.score - base)
    total = sum(weights.values())
    mass = weights[u] / total
    pmass = math.exp(head.score - base) / total
    known = bool(out["addressee_ids"])
    if known:
        reason = _review_existing(state, out, ordered, head, mass)
        if reason:
            return reason, head, mass, pmass
        if out["addressee_ids"] != [u]:
            return None
    if out["reply_to_id"] or q.raw.startswith(continuation) or head.score < base or mass < 0.55:
        return None
    # A single eligible author gets all the softmax mass even for an unrelated statement.
    # Require a direct call or specific current evidence in that situation.
    if not head.incoming and not _overlap(q, head.turn.enc) and not _complements(state, head.turn):
        if (
            head.score < 0
            or len(weights) < 2
            or not any(
                other.turn.msg.uid != u
                and not other.third
                and other.turn.enc.usable
                and other.lag >= 3.7
                and other.age <= 240
                for other in ordered
            )
        ):
            return None
    # If the author is still sending a burst, a newer peer could be an interruption.
    if not known and mass < 0.92 and head.after_self and head.age <= 25:
        own = next((p for p in reversed(active) if p.msg.uid == m.uid), None)
        if own and m.stamp - own.msg.stamp <= 60:
            return None
    support = _support(state, active, out, head, mass, pmass)
    if not support:
        return None
    actor, pointer, nearest, same, aligned, shared = support
    if not known and (actor < 0.875 or not (aligned or nearest or shared or head.incoming)):
        return None
    attach = (
        pointer >= (0.86 if known and nearest else 0.92)
        and pmass >= 0.68
        and (nearest or same and (head.incoming or shared))
        and (not known or nearest and aligned)
    )
    if known and not attach:
        return None
    return "link" if attach else "actor", head, mass, pmass


def apply(state, out, decision, trace, ranked):
    """Only the optional readout changes. Declines never become self-edges."""
    action, r, mass, pmass = decision
    old = out["reason"]
    review = {"action": action, "prior_reason": old}
    out["review"] = review
    trace_obj = out.setdefault("trace", {"candidates": [], "tokens": {}}) if trace or ranked else None
    tokens = trace_obj["tokens"] if trace_obj is not None else None
    if trace:
        trace_obj["review"] = {
            **review,
            "actor_mass": round(mass, 5),
            "message_mass": round(pmass, 5),
            "position": r.position,
            "incoming": r.incoming,
        }
    if action in ("conflict", "standalone"):
        reason = "review_" + action
        out.pop("coverage", None)
        out.update(
            addressee_ids=[],
            addressee_kind="unknown",
            addressee_source="insufficient",
            reply_to_id=None,
            reply_to_user_id=None,
            reply_text=None,
            reply_source="none",
            topic_id=None,
            topic_status="unknown",
            topic_label=None,
            reason=reason,
        )
        state.recovered = Attribution("", "", "", reason)
        if tokens is not None:
            trace_obj.pop("coverage", None)
            tokens.update(recipient=[], reply=[], topic=[])
        return "ambiguous" if action == "conflict" else "unresolved"
    p = r.turn
    user = p.msg.uid
    add = not out["addressee_ids"]
    link = action == "link"
    prior = out.get("coverage", {})
    out["coverage"] = {
        "mode": "adaptive",
        "added_recipient": add or bool(prior.get("added_recipient")),
        "added_reply": link,
    }
    reason = "review_reply" if link else "review_recipient"
    out.update(addressee_ids=[user], addressee_kind="single", addressee_source="model", reason=reason)
    if link:
        out.update(
            reply_to_id=p.msg.mid,
            reply_to_user_id=user,
            reply_source="model",
            reply_text=p.msg.text,
            topic_id=p.tid,
            topic_status="continued",
            topic_label=p.title or None,
        )
    state.recovered = Attribution(user, p.msg.mid if link else "", p.tid if link else "", reason)
    if tokens is not None:
        tokens["recipient"] = [dict(id=user, score=round(mass, 5))]
        tokens["reply"] = [dict(id=p.msg.mid, score=round(pmass, 5))] if link else []
        if link:
            tokens["topic"] = [dict(id=p.tid, label=p.title or None, score=round(pmass, 5))]
        if trace:
            trace_obj["coverage"] = dict(out["coverage"])
    return "reply" if link else "recipient"
