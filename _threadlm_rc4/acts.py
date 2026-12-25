from __future__ import annotations

import re

from .dialogue import _audit
from .speech import (
    ASK_PRICE,
    BIRTH,
    CLASSIFIERS,
    FIRST,
    JOIN,
    OBJECT_EVENTS,
    PRICE,
    SOCIAL,
    SPEC,
    SPECIFIC_TEA,
    VISUAL_REQUEST,
    WEAK,
    Decision,
    Match,
    _review,
    semantic_similarity,
)
from .speech import MODES as MODES
from .speech import PUBLIC as PUBLIC
from .speech import REPLY_SHAPE as REPLY_SHAPE
from .speech import TRANSITIONS as TRANSITIONS
from .speech import Act as Act
from .speech import classify as classify


def directed_response(m, q, act, history, policy, scales):
    """Only an unanswered, observed call can make an otherwise opaque reaction directional."""
    if not history or m.stamp is None or act.visual or not q.raw or not scales["contact"] or not scales["recent"]:
        return None
    icon = act.mode == "emoji"
    short = len(q.raw) <= 7
    reaction = icon or bool(
        q.flags & {"noise", "echo", "vague"} or set(act.answers) & {"laugh", "sad", "praise", "ack", "weak"}
    )
    if not (reaction or REPLY_SHAPE.search(q.raw) or q.flags & {"second", "feedback", "follow"}):
        return None
    if not q.usable and not icon:
        return None
    if act.axes and not reaction and not act.continuation:
        return None
    if (
        act.fresh
        and not reaction
        and not re.match("^(我也|我没|我不|我有|我在|我还|我会|我想|我哪|我知道|我怎么)", q.raw)
    ):
        return None
    if not icon and (FIRST.search(q.raw) or q.flags & {"new", "shift", "report", "correction", "room"}):
        return None
    if act.events & {"purchase", "loss", "birthday", "win", "invite", "brag", "share", "made", "reproach"}:
        return None
    if len(q.raw) > 23 or ("question" in q.flags and not act.continuation and not reaction):
        return None
    calls = []
    own = None
    for i, p in enumerate(reversed(history[-14:]), 1):
        if p.msg.stamp is None:
            return None
        lag = m.stamp - p.msg.stamp
        if lag > 120:
            break
        if p.act.stop:
            break
        if p.msg.uid == m.uid:
            if own is None:
                own = p
        elif p.explicit and p.to == (m.uid,):
            calls.append((i, p, lag))
    if not calls or len({p.msg.uid for _, p, _ in calls}) != 1:
        return None
    d, p, lag = calls[0]
    if own and own.msg.stamp >= p.msg.stamp:
        return None
    if not p.enc.usable or p.enc.flags & {"report", "close", "noise", "shift"} or p.act.events & {"loss"}:
        return None
    floor = 3 if icon else 4 + min(35, len(q.raw)) * 0.35
    if lag < floor or lag > (46 if icon else 60) or d > (4 if icon else 5):
        return None
    reciprocal = bool(own and p.msg.quote == own.msg.mid and p.msg.stamp - own.msg.stamp >= 3)
    asked = bool(p.enc.flags & {"question", "second", "invite", "open", "request"})
    after = history[len(history) - d + 1 :]
    safe = all(m.stamp - r.msg.stamp < floor or (r.explicit and r.to and m.uid not in r.to) for r in after)
    if any(r.explicit and m.uid in r.to for r in after):
        return None
    if not (asked or reciprocal or (icon and safe)):
        return None
    if policy == "precision" and not (reciprocal and asked and safe):
        return None
    if not safe and not (asked and (short or reaction or reciprocal)) and policy != "recall":
        return None
    if not asked and not icon and not (safe and reaction and reciprocal):
        return None
    if len(calls) > 1 and (not reaction or len({t.tid for _, t, _ in calls}) > 1):
        return None
    if act.answers and set(act.answers) - {
        "weak",
        "ack",
        "laugh",
        "sad",
        "praise",
        "greet",
        "accept",
        "decline",
        "defense",
        "comfort",
    }:
        return None
    if p.act.events & {"setback", "apology"} and "laugh" in act.answers:
        return None
    if "greet" in act.answers and "greeter" not in p.act.events:
        return None
    if "weak" in act.answers and len(calls) > 1:
        return None
    if act.axes and p.act.axes and not act.axes & p.act.axes:
        return None
    if any(t.act.events & {"loss", "setback", "win", "brag", "invite", "comic"} for t in after) and reaction:
        return None
    link = bool(len(calls) == 1 and safe and (asked or reciprocal) and (reaction or short or reciprocal))
    if not link and not (asked or icon):
        return None
    weight = 3.0 + 0.3 * asked + 0.15 * safe + 0.1 * reciprocal
    item = Match(p, weight, "direct_call", "emoji" if icon else "short_reply", True, weight, 0.0, lag, d)
    return Decision("link" if link else "actor", p, [item], SPEC["limits"][policy][0], "direct_response")


def choose(m, q, act, history, policy, mode, scales, base_person, base_parent, base_topic, reviewer=None):
    """Rank antecedents with asymmetric event/response evidence. Abstain on competing turns."""
    if (
        not history
        or act.stop
        or q.flags & PUBLIC
        or not scales["words"]
        or not scales["answer"]
        or q.raw.startswith(("“", "「", "『", '"', "转发", "引用"))
    ):
        return None
    semantic = mode == "full"
    answers = set(act.answers)
    raw = q.raw
    has_visual = act.visual and act.mode == "visual"
    visual_qa = bool(semantic and q.answer and any(p.act.visual_ask & q.answer for p in history))
    if not answers and not (semantic and (act.axes or m.embedding or visual_qa)):
        return None
    if not semantic and has_visual:
        return None
    if answers and "question" in q.flags and not answers & {"defense", "tease", "decline", "welcome", "forgive"}:
        return None
    if (
        not answers
        and not act.visual
        and not act.events & OBJECT_EVENTS
        and not m.embedding
        and not visual_qa
        and not any(p.act.visual for p in history)
    ):
        return None
    if "greet" in answers and not any(p.explicit and m.uid in p.to for p in history[-4:]):
        return None
    if "weak" in answers and ("binary" not in q.flags and not has_visual):
        return None
    if (
        answers & WEAK
        and sum(
            1
            for p in history[-10:]
            if p.explicit
            and m.uid in p.to
            and ("question" in p.enc.flags or p.act.events & {"request", "invite", "offer", "ask_binary"})
        )
        > 1
    ):
        return None
    threshold, margin = SPEC["limits"][policy]
    query_actions = act.events & OBJECT_EVENTS
    matches = []
    conflict = None
    ended = set()
    stopped = False
    shared_markers = bool(answers & SOCIAL)
    closed_actors = set()
    for d, p in enumerate(reversed(history), 1):
        if p.act.stop:
            ended.add(p.tid)
            closed_actors.add(p.msg.uid)
            if CLASSIFIERS["stop_invite"].search(p.enc.raw):
                stopped = True
            continue
        if p.msg.uid == m.uid or p.tid in ended or p.msg.uid in closed_actors:
            continue
        if p.explicit and p.to and m.uid not in p.to and p.msg.uid not in p.to:
            continue
        if p.msg.hidden or "report" in p.enc.flags:
            continue
        direct = bool(p.explicit and m.uid in p.to and len(p.to) == 1)
        gap = (m.stamp - p.msg.stamp) if m.stamp is not None and p.msg.stamp is not None else None
        if gap is not None and gap < 0:
            continue
        if not p.enc.usable and not p.act.visual:
            continue
        common = act.axes & p.act.axes
        cosine, dense = semantic_similarity(m, act, p) if semantic else (0.0, 0.0)
        event, answer, weight = "", "", 0.0
        previous = p.act.events
        if visual_qa and p.act.visual_ask & q.answer and len(raw) <= 16 and not act.fresh:
            event, answer, weight = "image_question", "typed_answer", 3.18
        if visual_qa and p.enc.ask & q.answer:
            event, answer, weight = "text_question", "typed_answer", 3.18
        # Only a new first-person subject plus a distinct action can reject an
        # incidental object overlap. A price answer or follow-up remains eligible.
        if semantic and common and query_actions and previous & OBJECT_EVENTS and not answers:
            disjoint = not query_actions & previous
            if act.fresh and disjoint and not act.continuation and not direct and not p.enc.ask and not q.ask:
                if (base_parent and p.msg.mid == base_parent) or (not base_parent and base_topic == p.tid):
                    conflict = p
                continue
            if query_actions & previous & PRICE and not act.fresh and not ASK_PRICE.search(raw):
                event, answer, weight = "same_object", "price", 2.63
        if semantic and common and (p.act.visual or act.visual) and not answers and not weight:
            requested = "query_image" in previous or bool(VISUAL_REQUEST.search(p.enc.raw))
            if requested and act.visual and not FIRST.search(raw):
                event, answer, weight = "image_request", "depiction", 3.25
            elif p.act.visual and (act.continuation or q.ask or "question" in q.flags) and not act.fresh:
                event, answer, weight = "depiction", "image_followup", 2.90
            elif p.act.visual and act.visual and not query_actions:
                event, answer, weight = "depiction", "shared_object", 1.30
        if semantic and dense >= 0.78 and not answers and not act.fresh and not ("new" in q.flags or FIRST.search(raw)):
            if (direct or act.continuation or common) and (
                not query_actions or not previous & OBJECT_EVENTS or query_actions & previous
            ):
                value = 1.38 + dense
                if value > weight:
                    event, answer, weight = "embedding", "followup", value
        for kind in act.answers:
            for source, w in TRANSITIONS[kind].items():
                if source not in previous or w <= weight:
                    continue
                if source == "invite" and stopped:
                    continue
                if (
                    source == "offer"
                    and kind == "decline"
                    and re.search("不去|不来|不玩|不打|不参加|去不了|来不了", raw)
                ):
                    continue
                if source == "invite" and SPECIFIC_TEA.search(raw):
                    continue
                if source == "offer" and JOIN.search(raw):
                    continue
                if kind == "weak" and not direct:
                    continue
                if kind == "greet" and not direct:
                    continue
                if (
                    kind == "fixed"
                    and not direct
                    and not ("feedback" in q.flags or re.search("还|有用|能用|试过|解决|恢复|不行|好了|正常|搞定", raw))
                ):
                    continue
                if kind == "congrats" and source == "brag" and not direct:
                    continue
                if kind == "tease" and source == "win" and not direct:
                    continue
                if kind == "laugh" and source != "comic":
                    continue
                if kind == "sad" and source == "comic" and not direct:
                    continue
                if kind in {"praise", "laugh", "tease", "congrats"} and previous & {"loss", "setback"}:
                    continue
                if kind in {"praise", "comfort"} and source == "share" and not common and not direct and d > 3:
                    continue
                if kind == "cheer" and source == "setback" and not direct:
                    continue
                if source == "offer" and kind == "accept" and not (SPECIFIC_TEA.search(raw) or direct):
                    continue
                if kind == "accept" and source == "invite" and "?" in raw:
                    continue
                if kind == "thank" and source != "helper" and not direct:
                    continue
                if p.act.answers and source not in {"thanks", "apology", "greeter", "helper"} and not direct:
                    continue
                event, answer, weight = source, kind, w
        if not weight:
            continue
        max_d = 10 if shared_markers else 12
        ttl = 100 if shared_markers else 150
        if answer in WEAK:
            max_d, ttl = 5, 55
        if answer in {"laugh", "sad"}:
            max_d, ttl = 5, 40
        if gap is None:
            max_d = min(max_d, 5)
        if event == "embedding" or answer in {"image_followup", "price"}:
            max_d, ttl = 32, 480
        if direct:
            max_d, ttl = max(max_d, 12), max(ttl, 180)
        if d > max_d or (gap is not None and gap > ttl):
            continue
        if gap is not None and gap < 1 and not direct and d > 1:
            continue
        score = weight + min(1.0, scales["contact"]) * 1.36 * direct
        score += min(1.0, scales["recent"]) * (0.18 * (d == 1) - 0.075 * (d - 1) - 0.007 * max(0.0, (gap or 0) - 16))
        if common:
            score += min(0.5, 0.35 * cosine)
        if event == "offer" and answer == "accept" and re.search("杯|喝", raw):
            score += 1.25 if p.act.axes & {"tea", "coffee"} or re.search("喝|饮料|果汁|牛奶|一杯", p.enc.raw) else -0.85
        if dense >= 0.78:
            score += 0.35 * (dense - 0.78) / 0.22
        if base_person == p.msg.uid:
            score += 0.12
        if base_parent == p.msg.mid:
            score += 0.08
        if p.act.axes and act.axes and not common and not direct and not shared_markers:
            score -= 0.8
        if gap is not None and gap < 2.5 and len(raw) > 4 and not direct:
            score -= 0.5
        if p.act.visual and p.act.mode == "visual" and not common and not direct and not p.act.visual_ask:
            score -= 0.35
        if BIRTH.search(raw) and event == "birthday":
            score += 0.4
        if d > 1 and answer in {"weak", "ack"} and not direct:
            score -= 0.35
        if answer == "weak" and not direct:
            continue
        matches.append(Match(p, weight, event, answer, direct, score, max(cosine, dense), gap, d))
    if not matches:
        if conflict is not None:
            return Decision("new", None, [], threshold, "different_event")
        return None
    matches.sort(key=lambda x: -x.score)
    if (
        semantic
        and reviewer is not None
        and not act.visual
        and len(matches) > 1
        and matches[0].score - matches[1].score < margin + 0.3
    ):
        _review(matches, reviewer, raw)
    winner = matches[0]
    p = winner.turn
    if winner.score < threshold:
        return None
    if len(matches) > 1 and winner.score - matches[1].score < margin:
        near = [x for x in matches if winner.score - x.score < margin]
        same_person = all(x.turn.msg.uid == p.msg.uid for x in near)
        same_topic = all(x.turn.tid == p.tid for x in near)
        if same_person or same_topic:
            kind = "both" if same_person and same_topic else "actor" if same_person else "topic"
            return Decision(kind, p, matches, threshold, "competing")
        if (answers or visual_qa) and (not base_parent or any(x.turn.msg.mid == base_parent for x in near)):
            return Decision("unknown", None, matches, threshold, "competing")
        return None
    if base_parent and base_parent != p.msg.mid:
        base = next((t for t in history if t.msg.mid == base_parent), None)
        typed = (base.enc.ask & q.answer) if base else set()
        if winner.origin == "invite" and winner.reply == "accept" and JOIN.search(raw):
            typed = typed - {"count", "person"}
        if base is None or typed or (base.explicit and m.uid in base.to):
            return None
        if not answers or winner.score < 2.75 or winner.reply in WEAK:
            return None
    if base_person and base_person != p.msg.uid and (winner.score < 2.8 or not answers):
        return None
    if base_parent == p.msg.mid and base_person == p.msg.uid:
        return None
    if winner.origin == "embedding" and not winner.direct:
        if base_person and base_person != p.msg.uid:
            return None
        return Decision("topic", p, matches, threshold, "semantic")
    if winner.reply == "price" and winner.distance > 5 and not winner.direct:
        return Decision("topic", p, matches, threshold, "semantic")
    if (
        winner.reply in {"sad", "praise", "laugh", "ack"}
        and not winner.direct
        and winner.distance > 3
        and winner.score < 2.6
    ):
        return None
    return Decision("link", p, matches, threshold, "visual" if p.act.visual or has_visual else "compatibility")


def diagnostics(out, decision, act, trace, ranked):
    """Expose only the feature names and local IDs, never an image path, OCR, or embedding."""
    details = out or {"candidates": []}
    anchor = decision.anchor
    topic = decision.kind in {"link", "both", "topic"}
    actors = decision.kind in {"link", "both", "actor"}
    values = {"topic": {}, "reply": {}, "recipient": {}}
    labels = {}
    for match in decision.options:
        p = match.turn
        labels[p.tid] = p.title or None
        values["topic"].setdefault(p.tid, match.score)
        values["recipient"].setdefault(p.msg.uid, match.score)
        if topic and p.tid == anchor.tid and (not actors or p.msg.uid == anchor.msg.uid):
            values["reply"][p.msg.mid] = match.score
    audit = {}
    for k, v in values.items():
        accepted = {"topic": topic, "reply": decision.kind == "link", "recipient": actors}[k]
        bound = decision.cutoff if accepted else max([decision.cutoff, *v.values()]) + 0.01
        audit[k] = _audit({u: max(0.0, w) for u, w in v.items()}, bound, trace, ranked)
    for line in audit["topic"]:
        if line["id"] is not None:
            line["label"] = labels[line["id"]]
    details["tokens"] = audit
    if trace:
        details["compatibility"] = {
            "decision": decision.kind,
            "input": act.mode,
            "responses": list(act.answers),
            "options": [
                {
                    "msg_id": x.turn.msg.mid,
                    "event": x.origin,
                    "response": x.reply,
                    "score": round(x.score, 4),
                    "similarity": round(x.similarity, 4),
                    "review": x.review,
                }
                for x in decision.options[:10]
            ],
        }
    return details
