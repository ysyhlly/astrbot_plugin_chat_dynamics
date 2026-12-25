"""Bounded, causal second opinion for unresolved text turns. No training or persistence."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from .contrast import FUNCTION_WORDS
from .dialogue import ANNOUNCEMENT, ANSWER_CUE, _audit
from .relations import explicit_edge

# A cue in the current utterance matters, even if a single recent author dominates.
ADDRESS = re.compile(
    r"^(?:[那这该能还才挺也谁真不没是别就啥哎咋对难可有行要啊你他她它咱都给笑算哈嗯用换确敢看哦说找先再等但噢连]"
    r"|我[就也又不还都才真说是没要在会能想觉得有给来看]|直接|建议|感觉|原来|所以|可能|好像|如果|应该|能不能|下次"
    r"|哪个|毕竟|记得|好家伙|怪不得|相当于|因为|反而|到底|比如|合着|除非|反正|甚至|好吧|其实|为啥|等于|如何|难怪)"
    r"|[嘛呢罢捏诶哇呀呗吧啦咯吗啊嗷嘞哦噢哟哈~?？]$"
)
BLOCKED = frozenset(("room", "report", "shift", "correction", "close", "new"))
QUOTE_START = ("“", "「", "『", '"', "转发", "引用", "@", "＠")
FRESH = re.compile(
    r"^(?:各位|有人|请问|问个|求|想问|打算|忽然|换个话题|话说|说起来|突然|分享|通告|通知|公告|大伙|我家|本人|我们家|我又买|我的|刚才我|今天|明天|昨[天晚]|准备|我刚|大家|我朋友|这几天|最近|顺便|现在我|这边|我今天|我晚上|说个|发个)"
)
STOP = re.compile(
    r"(?:别再?(?:回|提|说|聊|问|发|打扰)|不想聊|不(?:用|要)再?(?:回复|回了|回我|聊了|说了)|打住|到此为止|停下|先不聊|换个话题|到这里吧|别理我|不必回复)"
)
STATE_REPORT = re.compile(
    r"^(?:我|这里|这边|外面|今天)?(?:有点|好|真|太|挺|非常|特别|超级|实在|现在|感觉|又|很)?"
    r"(?:冷|热|累|困|饿|渴|吵|闷|无聊|难受|头疼|发烧|好酸|下雨|下雪|刮风|好烦|疼|好晕|好痛)"
    r"(?:死了|坏了|得很|了|啊|呀|哦|啦|哇|呢|[!！。~～])*$"
)
EXCLUDE = (
    frozenset(
        "你我他她它的还不这那怎么啥先也都就真的没啊一个好和是在有会了可以要想来去让能很太把着得哇时看多少就是这个为什么又打说人对嗯呀呢嘛吧给什么如果才从只等谁事情东西好上下大家知道自己可能"
    )
    | FUNCTION_WORDS
)
DIRECT = frozenset(("second", "reply", "follow", "feedback", "binary", "vague", "noise", "echo", "repeat"))
NO_REOPEN = frozenset(
    (
        "relationship",
        "unresolved_name",
        "provided",
        "continuation",
        "different_event",
        "competing",
        "semantic",
        "topic_shift",
        "direct_response",
        "visual",
    )
)
SOCIAL = frozenset(
    (
        "congrats",
        "comfort",
        "birthday_wish",
        "tease",
        "cheer",
        "forgive",
        "praise",
        "laugh",
        "greet",
        "welcome",
        "thank",
    )
)
LIMITS = {
    "careful": (0.84, 0.79),
    "expanded": (0.735, 0.70),
    "wide": (0.55, 0.535),
}
MODES = ("off", *LIMITS)


@dataclass(frozen=True, slots=True)
class Attribution:
    user: str
    parent: str
    topic: str
    reason: str


@dataclass(slots=True)
class Evidence:
    turn: object
    age: float
    distance: int
    score: float
    incoming: bool
    unanswered: bool
    recent_pair: bool
    words: int
    question: bool
    quick: bool
    typed: bool
    valid: bool
    lexical_score: float


@dataclass(slots=True)
class Ranking:
    choices: list
    actor_scores: dict
    link_scores: dict
    best: Evidence
    person: float
    link: float
    signals: int
    known: bool
    actor_gap: float
    link_gap: float
    length: int
    later_by_same_author: bool


def _shape(q, act):
    if q.flags & DIRECT or act.answers:
        return 3
    if q.flags & {"question", "open"} or ANSWER_CUE.search(q.raw) or act.continuation:
        return 2
    return int(bool(ADDRESS.search(q.raw)))


def _window(m, history):
    recent = []
    for d, p in enumerate(reversed(history[-32:]), 1):
        if p.msg.stamp is None or p.msg.stamp > m.stamp:
            return []
        age = m.stamp - p.msg.stamp
        if age > 900 or p.act is None or p.act.stop or p.enc.flags & {"shift", "close"} or STOP.search(p.enc.raw):
            break
        recent.append((d, p, age, explicit_edge(p)))
    return recent


def _lag(seconds):
    # Downweight likely interruptions which arrived while the author was composing.
    if seconds < 3:
        return -5.5
    if seconds < 5.5:
        return seconds - 5.5
    if seconds <= 15:
        return 0.15
    return 0.15 - 1.18 * math.log(seconds / 15)


def _assess(m, q, act, recent, base):
    me = m.uid
    incoming = {}
    outgoing = {}
    own = None
    replied = set()
    direct = Counter()
    prior = Counter()
    questions = []
    clean = set(q.raw) - EXCLUDE
    collisions = Counter()
    for _, p, age, edge in recent:
        if p.msg.uid == me:
            if own is None:
                own = p
            if p.msg.quote:
                replied.add(p.msg.quote)
            if edge:
                outgoing.setdefault(edge.target, p)
                prior[edge.target] += 1
        else:
            collisions.update(clean.intersection(p.enc.raw))
            if edge and edge.target == me:
                incoming.setdefault(p.msg.uid, p)
                direct[p.msg.uid] += 1
                if age <= 120 and (p.enc.flags & {"question", "open"} or p.enc.ask):
                    questions.append(p)
    last = next(iter(outgoing), None)
    last_own = own.msg.stamp if own else -math.inf
    own_target = explicit_edge(own) if own else None
    contested = sum(p.msg.stamp > last_own for p in questions) > 1
    recent_actors = set()
    latest = set()
    scores = []
    size = min(len(q.raw), 36)
    for d, p, age, edge in recent:
        u = p.msg.uid
        if u == me or not p.msg.text or p.msg.media or any(p.msg.visual) or not p.enc.usable:
            continue
        k = p.enc
        inc = bool(edge and edge.target == me)
        # A third-party quote or an unresolved address never becomes a new candidate.
        if not inc and (p.explicit or p.msg.quote or p.msg.mentions or p.msg.author or p.reason == "unresolved_name"):
            continue
        if p.msg.mid in replied or k.flags & {"report", "correction", "shift"} or "report_name" in k.tags:
            continue
        if act.axes and p.act.axes and not act.axes & p.act.axes:
            continue
        if any(k.facets[key] and vals.isdisjoint(k.facets[key]) for key, vals, _ in q.active_facets):
            continue
        back = bool(last == u)
        reciprocal = bool(prior[u] and direct[u])
        new = last_own < p.msg.stamp
        unanswered = inc and new and incoming.get(u) is p
        mine = bool(own_target and own_target.target == u)
        question = bool("question" in k.flags or k.ask or p.act.events & {"request", "ask_binary", "reproach"})
        shadow = bool(
            not inc
            and new
            and u in incoming
            and 0 < p.msg.stamp - incoming[u].msg.stamp <= 22
            and last_own < incoming[u].msg.stamp
        )
        common = clean.intersection(k.raw)
        unique = any(collisions[c] == 1 for c in common)
        words = q.uni & k.uni
        phrase = bool(q.ascii & k.ascii or q.bi & k.bi)
        typed = bool(q.answer & k.ask)
        if q.answer and k.ask and not typed:
            continue
        concept = bool(q.concepts.keys() & k.concepts.keys() or act.axes & p.act.axes)
        strong = bool(phrase or len(words) >= 2 or typed or len(common) >= 3)
        match = 3 if strong else 2 if unique or words or concept else 1 if common else 0
        delta = age / (1 + 0.067 * size)
        z = _lag(delta) - 0.073 * (d - 1) - 0.10 * len(recent_actors)
        if delta >= 4:
            recent_actors.add(u)
        z += question * 0.4 + 0.18 * bool(k.flags & {"second", "open"}) + 0.16 * (len(k.raw) >= 5)
        z += 0.57 * bool(question and q.flags & {"reply", "binary", "feedback"})
        z += 1.7 * inc + 0.72 * unanswered + 0.54 * back + 0.45 * mine + 0.36 * reciprocal + 0.75 * shadow
        z += 0.18 * min(3, max(0, direct[u] + prior[u] - int(inc)))
        z += 0.54 * bool(inc and own and p.msg.quote == own.msg.mid)
        z -= 1.1 * bool(inc and not new) - 0.08 * new
        z -= 0.8 * bool(inc and incoming.get(u) is not p) + 0.28 * bool(not new)
        vocabulary = 0.52 * concept + 0.56 * min(2, len(words)) + 0.83 * phrase + 0.34 * unique + 0.20 * bool(common)
        if not typed and not phrase and len(words) < 2:
            vocabulary *= 0.76
        z += 1.46 * typed
        if q.raw == k.raw:
            z -= 0.53
        if u in latest and delta > 4.5:
            z -= 0.13
        if delta > 4.5:
            latest.add(u)
        if base["topic_status"] == "continued" and p.tid == base["topic_id"]:
            z += 0.30
        # Avoid counting an explicit connection twice. Current lexical evidence is independent.
        z = z * 0.78 - 0.64 * inc - 0.25 * unanswered - 0.10 * reciprocal
        z += vocabulary
        z += 0.33 * (unanswered and question) + 0.4 * (delta >= 6) - 0.64 * (delta < 4) - 0.18 * (delta >= 30)
        z -= 0.04 * d
        z += 0.17 * reciprocal
        scores.append(
            Evidence(
                p,
                age,
                d,
                z,
                inc,
                unanswered,
                back or shadow or reciprocal,
                match,
                question,
                delta < 4.4,
                typed,
                delta >= 2.75 and age >= 3.5,
                vocabulary,
            )
        )
    return scores, contested


def _rank(scores, known, signals, length):
    actors = Counter()
    links = {}
    total = math.exp(-1.35)
    for s in scores:
        if not s.valid:
            continue
        w = math.exp(s.score)
        total += w
        links[s.turn.msg.mid] = w
        actors[s.turn.msg.uid] += w
    if not actors:
        return None
    u = known or max(actors, key=actors.get)
    if u not in actors:
        return None
    ranked = sorted((s for s in scores if s.valid and s.turn.msg.uid == u), key=lambda s: -s.score)
    best = ranked[0]
    second = math.exp(ranked[1].score) / total if len(ranked) > 1 else 0
    value = actors[u] / total
    prob = math.exp(best.score) / total
    runner = max((v for k, v in actors.items() if k != u), default=0) / total
    return Ranking(
        scores,
        {k: v / total for k, v in actors.items()},
        {k: v / total for k, v in links.items()},
        best,
        value,
        prob,
        signals,
        bool(known),
        value - runner,
        prob - second,
        length,
        any(s.turn.msg.uid == u and s.distance < best.distance for s in scores),
    )


def inspect_turn(m, q, act, history, base):
    if (
        not history
        or m.hidden
        or m.stamp is None
        or not q.usable
        or act is None
        or act.stop
        or act.mode != "text"
        or m.media
        or any(m.visual)
        or m.quote
        or m.mentions
        or m.author
        or not q.raw
        or len(q.raw) > 82
        or q.raw.startswith(QUOTE_START)
        or q.flags & BLOCKED
        or "report_name" in q.tags
        or STOP.search(q.raw)
        or STATE_REPORT.match(q.raw)
        or base["reply_to_id"]
        or base["addressee_source"] not in ("insufficient", "opening", "model")
        or base["addressee_kind"] in ("self", "multi")
        or len(base["addressee_ids"]) > 1
        or base["reason"] in NO_REOPEN
        or ANNOUNCEMENT.search(q.raw)
        or FRESH.match(q.raw)
        or (act.fresh and not act.continuation)
        or "newpossession" in q.tags
        or (
            act.events & {"purchase", "share", "brag", "win", "birthday", "invite", "loss", "made"}
            and not act.continuation
        )
    ):
        return None
    recent = _window(m, history)
    if not recent:
        return None
    known = base["addressee_ids"][0] if base["addressee_ids"] else None
    scores, competing = _assess(m, q, act, recent, base)
    if not scores:
        return None
    # Avoid inferring that sympathy, praise or laughter targets an arbitrary nearby turn.
    if set(act.answers) & SOCIAL and not any(p.unanswered and p.question for p in scores):
        return None
    if q.flags & {"noise", "vague"} and sum(p.question and p.age < 100 for p in scores) > 1:
        competing = True
    if sum(p.typed for p in scores) > 1:
        competing = True
    if competing:
        return None
    return _rank(scores, known, _shape(q, act), len(q.raw))


def choose(x, base, mode, *, diagnostic=None):
    if not x:
        return None
    s = x.best
    if s.quick and not s.typed:
        return None
    if base["topic_status"] == "continued" and s.turn.tid != base["topic_id"]:
        return None
    if s.age > 180 and not (s.words >= 2 or s.unanswered):
        return None
    if not (x.signals or s.words >= 2 or x.length <= 2):
        return None
    if mode == "careful" and not (x.signals or s.words >= 2):
        return None
    if x.signals == 0 and s.words < 2 and not (s.incoming or s.question or s.recent_pair):
        return None
    # A short reaction can be implicit. Do not let the last unrelated line
    # become its parent merely because the other candidates were excluded.
    if not s.words and not (s.question or s.recent_pair or s.incoming):
        if x.signals < 2 and x.length > 5:
            return None
        if s.age > 60 or s.distance > 6:
            return None
    if s.age > 90 and not (s.typed or s.unanswered or s.words >= 2) and not x.known:
        return None
    person_cutoff, link_cutoff = LIMITS[mode]
    # Re-evaluate the leading author without shared words. A repeated phrase in
    # parallel discussions can otherwise dominate all the evidence of turn-taking.
    if s.words and not s.typed:
        support = Counter()
        for alt in x.choices:
            if alt.valid:
                support[alt.turn.msg.uid] += math.exp(alt.score - alt.lexical_score)
        structural = support[s.turn.msg.uid] / (sum(support.values()) + math.exp(-1.35))
        if structural < 0.4:
            person_cutoff += 0.16 if mode == "careful" else 0.055
            link_cutoff += 0.075
        elif structural < 0.64:
            person_cutoff += 0.09 if mode == "careful" else 0.025
            link_cutoff += 0.05
        if not x.signals and s.words < 3:
            person_cutoff += 0.06
            link_cutoff += 0.06
    if s.words == 0 and (s.recent_pair or s.question) and x.signals:
        person_cutoff -= 0.015
    if s.distance > 4 and not (s.unanswered or s.typed):
        person_cutoff += 0.065 if mode == "careful" else 0.035
        link_cutoff += 0.1
    if x.known and x.person >= 0.86 and s.words:
        link_cutoff -= 0.11
    if x.known and x.person < 0.76:
        link_cutoff += 0.09
    if s.unanswered and not (s.question or s.words or s.recent_pair):
        person_cutoff += 0.045
        link_cutoff += 0.05
    if s.distance > 6 and s.words < 2:
        link_cutoff += 0.065
    if x.later_by_same_author and not s.typed:
        # The actor may be unambiguous even when two of their turns are not.
        link_cutoff += 0.05 if s.words >= 3 or s.unanswered else 0.16
        if not x.known and not (s.incoming or s.words or s.question):
            link_cutoff = 1.0
    if diagnostic is not None:
        diagnostic.update(recipient_cutoff=person_cutoff, parent_cutoff=link_cutoff)
    if x.known:
        person = True
    else:
        person = x.person >= person_cutoff and x.actor_gap >= 0.23
    if not person:
        return None
    link = (
        x.link >= link_cutoff
        and x.link_gap > 0.27
        and (
            s.incoming
            or s.words
            or s.recent_pair
            or s.question
            or (s.distance <= 3 and s.age < 48 and x.signals >= 2 and x.person >= 0.81)
        )
    )
    if x.known and not link:
        return None
    return "link" if link else "actor"


def enrich(state, active, out, mode, trace=False, ranked=0):
    """Supplement missing slots, leaving the input history and confirmed interactions alone."""
    x = inspect_turn(state.msg, state.enc, state.act, active, out)
    limits = {} if trace or ranked else None
    choice = choose(x, out, mode, diagnostic=limits)
    if choice is None:
        return
    p = x.best.turn
    user = p.msg.uid
    attach = choice == "link"
    if out["addressee_ids"] and out["addressee_ids"] != [user]:
        return
    if not x.known:
        out.update(addressee_ids=[user], addressee_kind="single", addressee_source="model")
    if attach:
        out.update(
            reply_to_id=p.msg.mid,
            reply_to_user_id=user,
            reply_text=p.msg.text,
            reply_source="model",
            topic_id=p.tid,
            topic_label=p.title or None,
            topic_status="continued",
        )
    reason = "coverage_reply" if attach else "coverage_recipient"
    out["reason"] = reason
    out["coverage"] = {"mode": mode, "added_recipient": not x.known, "added_reply": attach}
    state.recovered = Attribution(user, p.msg.mid if attach else "", p.tid if attach else "", reason)
    if not (trace or ranked):
        return
    details = out.setdefault("trace", {"candidates": [], "tokens": {}})
    audit = details["tokens"]
    if not x.known:
        audit["recipient"] = _audit(x.actor_scores, limits["recipient_cutoff"], trace, ranked)
    if attach:
        # Keep shortlist pointers consistent with the selected person and topic.
        links = {
            s.turn.msg.mid: x.link_scores[s.turn.msg.mid]
            for s in x.choices
            if s.valid and s.turn.msg.uid == user and s.turn.tid == p.tid
        }
        audit["reply"] = _audit(links, limits["parent_cutoff"], trace, ranked)
        audit["topic"] = _audit({p.tid: sum(links.values())}, limits["parent_cutoff"], trace, ranked)
        for entry in audit["topic"]:
            if entry["id"] == p.tid:
                entry["label"] = p.title or None
    elif not x.known:
        audit["reply"] = []
    if trace:
        details["coverage"] = {
            **out["coverage"],
            **{k: round(v, 5) for k, v in limits.items()},
            "later_by_same_author": x.later_by_same_author,
            "recipient_support": round(x.person, 5),
            "parent_support": round(x.link, 5),
            "recipient_margin": round(x.actor_gap, 5),
            "parent_margin": round(x.link_gap, 5),
            "distance": x.best.distance,
            "unanswered_call": x.best.unanswered,
            "pair": x.best.recent_pair,
            "text_evidence": x.best.words,
            "question": x.best.question,
            "base_reason": state.reason,
        }
