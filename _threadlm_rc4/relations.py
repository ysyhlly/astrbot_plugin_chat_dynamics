"""Bounded evidence of explicit conversation links, local to one stream.

Only validated quote targets and unambiguous @ recipients add observations.
No inferred pointer is fed back into the graph. Counts never expose a message,
change the candidate window or turn a member into a new candidate.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from dataclasses import dataclass
from typing import NamedTuple

from .encoding import ALL, address, encode, name_index
from .focus import FOCUS

RULES = FOCUS["relations"]
DURATIONS = {"hour": 3600, "day": 86400}
MODES = ("off", "window", *DURATIONS)


class Edge(NamedTuple):
    timestamp: float | None
    source: str
    target: str
    weight: float


@dataclass(slots=True)
class _Declared:
    """The parts of a turn needed to validate a platform observation."""

    msg: object
    to: tuple[str, ...]
    parent: str
    confirmed_target: str
    explicit: bool = True


def confirmed_target(msg, source, ids, quoted_user):
    """Keep the resolved author's identity separate from a name in the new text."""
    if msg.quote:
        return quoted_user
    return ids[0] if source == "mention" and len(ids) == 1 else ""


def explicit_edge(turn):
    msg = turn.msg
    if msg.hidden or not turn.explicit or len(turn.to) != 1:
        return None
    user = turn.to[0]
    if not user or user != turn.confirmed_target or user == msg.uid or user in ALL or len(msg.mentions) > 1:
        return None
    if msg.quote:
        # A quote can address somebody else. A matching platform @ and a
        # confirmed quote author describe one observation, not two.
        if (
            turn.parent != msg.quote
            or (msg.author and msg.author != user)
            or ((msg.mentions or "@" in msg.text or "＠" in msg.text) and msg.author != user)
        ):
            return None
        weight = RULES["quote"]
    else:
        weight = RULES["mentions"]
    return Edge(msg.stamp, msg.uid, user, weight)


class InteractionHistory:
    """A ring of prior observations for an explicitly enabled extended mode."""

    __slots__ = ("horizon", "events")

    def __init__(self, mode):
        self.horizon = DURATIONS[mode]
        self.events = deque(maxlen=RULES["limit"])

    def clear(self):
        self.events.clear()

    def add(self, turn):
        now = turn.msg.stamp
        if now is None:
            return
        while self.events and now - self.events[0].timestamp > self.horizon:
            self.events.popleft()
        observation = explicit_edge(turn)
        if observation is not None:
            self.events.append(observation)

    def active(self, now):
        # No pruning during preview. Inputs with no clock cannot use an hour/day horizon.
        return (edge for edge in self.events if now is not None and 0 <= now - edge.timestamp <= self.horizon)

    def mention_support(self, msg):
        """Bounded strength of previous unambiguous calls between this speaker and a peer."""
        if msg.stamp is None or RULES["mentions"] == RULES["quote"]:
            return {}
        counts = Counter()
        for edge in self.active(msg.stamp):
            if edge.weight != RULES["mentions"]:
                continue
            if edge.source == msg.uid:
                counts[edge.target] += 1
            elif edge.target == msg.uid:
                counts[edge.source] += 0.65
        return {peer: min(2.0, math.log1p(n)) for peer, n in counts.items()}

    def prime(self, earlier, current, model, aliases):
        """Single-shot path: reconstruct only edges, not past text features or topics."""
        if current.stamp is None:
            return
        ring = deque(maxlen=model.quote_window)
        seen = set()
        previous = None
        for msg in earlier:
            if msg.scope != current.scope or msg.channel != current.channel or msg.hidden:
                continue
            if msg.stamp is None or not 0 <= current.stamp - msg.stamp <= self.horizon + model.ttl:
                continue
            if previous is not None and msg.stamp < previous:
                raise ValueError("扩展互动记录需要按时间顺序输入")
            if msg.mid in seen:
                raise ValueError("同一会话的消息编号重复")
            seen.add(msg.mid)
            previous = msg.stamp
            while ring and msg.stamp - ring[0].stamp > model.ttl:
                ring.popleft()
            if current.stamp - msg.stamp <= self.horizon and (
                msg.quote or msg.mentions or "@" in msg.text or "＠" in msg.text
            ):
                names = name_index(list(ring)[-model.window :] + [msg], aliases or {})
                ids, source, clean = address(msg, names)
                parent = next((p for p in ring if p.mid == msg.quote), None)
                if parent is not None and msg.author and msg.author != parent.uid:
                    parent = None
                if parent is not None and not source and "room" not in encode(clean).flags:
                    ids = (parent.uid,)
                target = confirmed_target(msg, source, ids, parent.uid if parent else "")
                self.add(_Declared(msg, ids, parent.mid if parent else "", target))
            ring.append(msg)


def affinities(m, visible, mode, history=None):
    """Estimate reciprocal interaction above room activity, with sparse evidence shrunk to zero."""
    if mode == "off":
        return {}
    if mode in DURATIONS:
        if history is None or m.stamp is None:
            return {}
        edges = history.active(m.stamp)
    else:
        edges = (edge for p in visible if (edge := explicit_edge(p)) is not None)
    uid = m.uid
    sent = Counter()
    received = Counter()
    to = Counter()
    back = Counter()
    count = Counter()
    total = 0.0
    for _, u, v, w in edges:
        sent[u] += w
        received[v] += w
        total += w
        if u == uid:
            to[v] += w
            count[v] += 1
        if v == uid:
            back[u] += w
            count[u] += 1
    if not to or not back:
        return {}
    prior = RULES["prior"]
    denom = total + RULES["smoothing"]
    scores = {}
    for u, a in to.items():
        b = back[u]
        if not b or count[u] < RULES["min_events"]:
            continue
        expected_a = sent[uid] * (received[u] + prior) / denom
        expected_b = sent[u] * (received[uid] + prior) / denom
        value = (
            RULES["sent"] * math.log((a + prior) / (expected_a + prior))
            + RULES["received"] * math.log((b + prior) / (expected_b + prior))
            + RULES["out_share"] * a / (sent[uid] + 0.5)
            + RULES["in_share"] * b / (sent[u] + 0.5)
            + RULES["mutual"]
        )
        if value > 0:
            scores[u] = min(RULES["cap"], value)
    return scores
