"""Read-only ranking of the conditional question 'if this is a reply, which prior turn?'."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

from .acts import TRANSITIONS
from .recovery import EXCLUDE
from .relations import explicit_edge


@dataclass(slots=True)
class Item:
    turn: object
    position: int
    age: float
    lag: float
    score: float
    semantics: float
    relation: float
    time: float
    recency: float
    incoming: bool
    question: bool
    third: bool
    interrupted: bool
    after_self: bool
    mention_support: float = 0.0
    history_support: float = 0.0


def _features(state, active, graph=None):
    m = state.msg
    q = state.enc
    uid = m.uid
    # Optional hour/day history has no text and can never introduce a candidate.
    history_calls = graph.mention_support(m) if graph is not None else {}
    history = list(reversed(active))
    previous = next((p for p in history if p.msg.uid == uid), None)
    latest_own = previous.msg.mid if previous else ""
    pairs = Counter()
    answers = set()
    contacts = {}
    requests = {}
    # Only real, verified citations by distinct speakers count. A model pointer
    # (including an earlier guess from this ranker) never creates a citation.
    quoted_by = {}
    lookup = {p.msg.mid: p for p in history}
    sent_mentions = set()
    received_mentions = set()
    called = Counter()
    latest_pair = ""
    positions = {}
    last_out = ""
    outgoing = {}
    timed = m.stamp is not None and all(p.msg.stamp is not None for p in history)
    for d, p in enumerate(history, 1):
        positions[p.msg.mid] = d
        edge = explicit_edge(p)
        if not edge:
            continue
        pairs[edge.source, edge.target] += 1
        if not latest_pair and uid in (edge.source, edge.target):
            latest_pair = edge.target if edge.source == uid else edge.source
        if p.msg.mentions and not p.msg.quote:
            called[edge.target] += 1
            if edge.source == uid:
                sent_mentions.add(edge.target)
            if edge.target == uid:
                received_mentions.add(edge.source)
        if edge.source == uid:
            if p.msg.quote:
                answers.add(p.msg.quote)
            if not last_out:
                last_out = edge.target
            outgoing.setdefault(edge.target, d)
        elif edge.target == uid:
            contacts.setdefault(edge.source, d)
        if edge.source != uid and p.msg.quote in lookup:
            target = lookup[p.msg.quote]
            if target.msg.uid == edge.target and target.msg.mid != p.msg.mid:
                quoted_by.setdefault(p.msg.quote, set()).add(edge.source)
        requests[p.msg.mid] = edge.target
    since_self = positions.get(latest_own, 999)
    # When several explicit calls were observed, weigh participants separately
    # from the citation pattern. Current mention metadata never reaches this path.
    use_calls = bool(sent_mentions) or sum(called.values()) >= 2
    peers = []
    common = set(q.raw) - EXCLUDE
    freq = Counter()
    for d, p in enumerate(history, 1):
        if p.msg.uid == uid or p.msg.hidden:
            continue
        if not p.msg.text or p.msg.media or any(p.msg.visual):
            continue
        if (p.msg.scope, p.msg.channel) != (m.scope, m.channel):
            continue
        age = m.stamp - p.msg.stamp if timed else 6 * d
        if age < 0:
            continue
        peers.append((d, p, age))
        freq.update(common.intersection(p.enc.raw))
    length = min(38, len(q.raw))
    delay = 1 + length * 0.066
    rows = []
    last_speakers = {p.msg.uid for p in active[-4:]}
    intervening = set()
    recent_by_user = Counter()
    own_prefix = [0]
    for p in history:
        own_prefix.append(own_prefix[-1] + int(p.msg.uid == uid))
    for d, p, age in peers:
        u = p.msg.uid
        k = p.enc
        inc = requests.get(p.msg.mid) == uid
        quote_me = bool(inc and p.msg.quote)
        latest_back = bool(quote_me and latest_own and p.msg.quote == latest_own)
        third = bool(not inc and (p.explicit or p.msg.quote or p.msg.mentions or p.msg.author))
        last = last_out == u
        reciprocal = bool((uid, u) in pairs and (u, uid) in pairs)
        pair_count = pairs[uid, u] + pairs[u, uid]
        new = d < since_self
        open_call = bool(new and inc and d == contacts.get(u))
        shadow = bool(not third and not inc and u in contacts and d < contacts[u] <= min(since_self, d + 4))
        answered = outgoing.get(u, 999) < d
        question = bool(
            "question" in k.flags or k.ask or (p.act and p.act.events & {"request", "ask_binary", "reproach"})
        )
        lexical = common.intersection(k.raw)
        unique = any(freq[c] == 1 for c in lexical)
        uni = len(q.uni & k.uni)
        bi = len(q.bi & k.bi)
        latin = len(q.ascii & k.ascii)
        typed = bool(q.answer & k.ask)
        concept = bool(q.concepts.keys() & k.concepts.keys())
        if state.act and p.act:
            concept |= bool(state.act.axes & p.act.axes)
            compatibility = max(
                (val for a in state.act.answers for ev, val in TRANSITIONS.get(a, {}).items() if ev in p.act.events),
                default=0,
            )
            mismatch = bool(state.act.axes and p.act.axes and not state.act.axes & p.act.axes)
        else:
            compatibility = 0
            mismatch = False
        clash = any(k.facets[key] and vals.isdisjoint(k.facets[key]) for key, vals, _ in q.active_facets)
        semantic = (
            0.85 * min(uni, 2)
            + 1.36 * bool(bi)
            + 1.45 * bool(latin)
            + 0.32 * bool(lexical)
            + 0.53 * unique
            + 0.72 * concept
            + 1.45 * typed
            + 0.51 * min(compatibility, 3.5)
            + 0.50 * question
            + 0.19 * ("second" in k.flags)
            + 0.4 * bool(question and q.flags & {"reply", "binary", "feedback"})
            - 0.65 * bool(k.ask and q.answer and not typed)
            - 1.6 * clash
            - 0.92 * mismatch
        )
        if q.raw == k.raw:
            semantic -= 0.65
        rel = (
            1.04 * inc
            + 0.80 * open_call
            + 0.39 * quote_me
            + 0.43 * latest_back
            + 0.74 * last
            + 0.5 * reciprocal
            + 0.24 * min(3, max(0, pair_count - int(inc)))
            + 0.84 * shadow
            - 0.99 * third
            - 0.55 * (answered and inc)
            - 0.68 * (inc and contacts.get(u) != d)
            - 1.43 * (p.msg.mid in answers)
            + 0.48 * bool(previous and last and outgoing.get(u) == since_self)
        )
        ratio = age / delay
        if ratio < 2.7:
            time = -4.9
        elif ratio < 5.5:
            time = -2.8 + (ratio - 2.7)
        elif ratio <= 16:
            time = 0.15
        else:
            time = 0.15 - 1.14 * math.log(ratio / 16)
        if not timed:
            time = 0
        recency = (
            -0.11 * (d - 1)
            - 0.17 * len(intervening)
            - 0.18 * min(recent_by_user[u], 3)
            - 0.27 * bool(not new)
            + 0.13 * bool(len(k.raw) >= 6)
        )
        if ratio >= 4 or not timed:
            intervening.add(u)
            recent_by_user[u] += 1
        # These coefficients were selected using development aggregates, never a target ID.
        score = 1.30 * semantic + rel + 0.85 * time + 0.85 * recency
        if timed:
            score -= 1.2 * (age < 5) + 0.28 * (ratio < 5)
        score += 0.47 * bool(not new and u in last_speakers)
        score += 0.31 * question + 0.15 * inc - 0.46 * (len(k.raw) < 3)
        # Short acknowledgements can sit between a detailed question and its
        # response. Use the question's supporting evidence before recency.
        mention_support = 0.0
        if use_calls:
            mention_support = 1.15 * (u in sent_mentions) + 0.65 * (u in received_mentions) + 0.24 * min(3, called[u])
            score += mention_support
        else:
            explicit_other = bool(p.msg.quote in lookup and requests.get(p.msg.mid) not in (None, uid))
            if len(k.raw) <= 3 and not typed:
                score -= 1.10 if k.flags & {"noise", "vague", "echo", "close"} else 0.40
            score -= 1.05 * explicit_other
            score += 0.65 * min(2.0, math.log1p(len(quoted_by.get(p.msg.mid, ()))))
            score -= 0.30 * min(3, own_prefix[d - 1])
            if timed:
                score += 0.28 * min(2.6, math.log1p(age / (10 + len(q.raw))))
        score += 0.10 * (u == latest_pair)
        history_support = history_calls.get(u, 0.0)
        score += history_support
        rows.append(
            Item(
                p,
                d,
                age,
                ratio,
                score,
                semantic,
                rel,
                time,
                recency,
                inc,
                question,
                third,
                ratio < 4,
                new,
                mention_support,
                history_support,
            )
        )
    return rows


def _rank(items, preferred_user="", preferred_mid="", alpha=1.0):
    """Return a consistent author-first pair, and ranked backups without duplicate IDs."""
    if not items:
        return [], []
    order = sorted(items, key=lambda x: -x.score)
    maximum = order[0].score
    weights = Counter()
    for s in order:
        weights[s.turn.msg.uid] += math.exp((s.score - maximum) * alpha)
    by_mid = {p.turn.msg.mid: p for p in order}
    if preferred_mid in by_mid:
        head = by_mid[preferred_mid]
        preferred_user = head.turn.msg.uid
    elif preferred_user in weights:
        head = next(i for i in order if i.turn.msg.uid == preferred_user)
    else:
        preferred_user = max(weights, key=weights.get)
        head = next(i for i in order if i.turn.msg.uid == preferred_user)
    authors = [preferred_user] + [u for u in sorted(weights, key=weights.get, reverse=True) if u != preferred_user]
    return [head] + [s for s in order if s is not head], authors
