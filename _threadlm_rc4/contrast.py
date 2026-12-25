"""Corroborate the original decision with independent details and turn-taking.

The original support calculation is retained. This pass gets the same per-turn
scores and uses them to distinguish an interrupted reply from a new statement.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

from .focus import FOCUS

FUNCTION_WORDS = frozenset(
    "的我你他她它这是一那了们都在就好要啊不和呢嘛吗有也个咋为还去说着上下来没会能被把请问吧很到可哈？！!？。， ,…"
)


@dataclass(slots=True)
class Clue:
    weight: float
    index: int
    user: str
    distance: int
    lag: float
    lexical: bool
    distinctive: bool
    related: bool
    incoming: bool
    overlap: bool
    typed: bool
    previous: bool
    exclusive: bool
    early: bool


class Contrast:
    """Temporary single-turn scores. No references survive the inference call."""

    def __init__(self, m, q, visible, candidates, rows, incoming, outgoing, personal, standalone, timed, null, scales):
        self.q = q
        self.m = m
        self.timed = timed
        self.scales = scales
        self.personal = personal
        self.standalone = standalone
        self.brief = len(q.raw) <= 5 and not standalone
        self.users = Counter()
        self.total = null
        self.choices = []
        self.actor_cutoff = 0.0
        self.link_cutoff = 1.0
        self.by_id = {}
        self.frequencies = Counter()
        self.topic_hits = Counter()
        self.partners = set(incoming) | set(outgoing)
        self.me = next((p for p in visible if p.msg.uid == m.uid), None)
        self.incoming = incoming
        self.outgoing = outgoing
        self.recent = 0
        self.recent_actors = set()
        self.last_early = set()
        self.candidates = candidates
        self.rows = rows
        self.raw = set(q.raw) - FUNCTION_WORDS
        for p, v in zip(candidates, rows, strict=True):
            if v["uni"]:
                self.frequencies.update(p.enc.uni & q.uni)
            if v["uni"] or v["latin"]:
                self.topic_hits[p.tid] += 1
        self.last_cut = 4.5 + 0.40 * min(len(q.raw), 32)
        self.next_cut = 5 + 0.65 * min(len(q.raw), 32)

    def observe(self, i, p, v, d, inc, prev, shadow, back, duplicate, valid, z):
        u = p.msg.uid
        q = self.q
        coef = FOCUS["evidence"]
        elapsed = self.m.stamp - p.msg.stamp if self.timed else 6 * d
        ratio = elapsed / (1 + 0.053 * min(36, len(q.raw)))
        overlap = not self.raw.isdisjoint(p.enc.raw)
        lex = bool(v["uni"] or v["latin"] or v["sense"])
        phrase = bool(v["bi"] or v["latin"] or v["uni"] >= 2)
        unique = v["uni"] and any(self.frequencies[c] == 1 for c in p.enc.uni & q.uni)
        distinctive = bool(lex and (unique or v["latin"] or v["identical"]))
        matches = (
            coef["rare"] * bool(unique and not v["identical"])
            + coef["uncommon"] * bool(unique)
            + coef["echo"] * v["identical"]
            + coef["shared"] * bool(overlap and not lex)
            + coef["duplicate"] * bool(phrase and not unique and not v["identical"])
            + 0.35 * bool(inc and lex)
            + 0.36 * bool(inc and v["uni"] == 1)
            + 0.28 * bool(v["uni"] == 1 and not phrase)
            + coef["chapter"] * bool(not lex and self.topic_hits[p.tid] > 0)
        )
        time = 0.0
        if self.timed:
            time = (
                0.15 * (8 <= ratio <= 30)
                + coef["fast"] * (ratio < 4)
                - 0.12 * (ratio < 6)
                + coef["first"] * (self.recent == 0 and ratio >= 5)
                + coef["intervening"] * min(3, len(self.recent_actors))
            )
            if u in self.last_early and u not in self.recent_actors and ratio >= 5:
                time += 0.16
            self.last_early.add(u)
            if not v["third"]:
                self.recent += int(elapsed >= self.last_cut)
                if elapsed >= self.next_cut:
                    self.recent_actors.add(u)
        exclusive = bool(
            len(self.partners) == 1 and u in self.partners and self.incoming.get(u, 0) + self.outgoing.get(u, 0) >= 2
        )
        direct = bool(inc and self.me and self.me.msg.mid == p.msg.quote)
        relation = (
            coef["exchange"] * exclusive
            + 0.13 * shadow
            + coef["outstanding"] * bool(inc and not back)
            + 0.13 * bool(prev and self.outgoing.get(u, 0) >= 2)
            + 0.12 * direct
            + coef["superseded"] * duplicate
        )
        val = math.exp(
            z + matches * self.scales["words"] + time * self.scales["recent"] + relation * self.scales["contact"]
        )
        self.total += val
        if not valid:
            return
        typed = bool(v["qa"] or v["bridge"] or v["fix"] or v["answer"] > 3.5)
        x = Clue(
            val,
            i,
            u,
            d,
            ratio,
            lex,
            distinctive,
            bool(inc or shadow or prev),
            inc,
            overlap,
            typed,
            prev,
            exclusive,
            ratio < 5.9,
        )
        self.choices.append(x)
        self.by_id[p.msg.mid] = x
        self.users[u] += val

    def strongest(self):
        if not self.choices:
            return None, 0.0, 0.0
        uid = max(self.users, key=self.users.get)
        best = max((x for x in self.choices if x.user == uid), key=lambda x: x.weight)
        return best, self.users[uid] / self.total, best.weight / self.total

    def rescue(self, best, aw, pw, policy):
        q = self.q
        v = self.rows[best.index]
        if self.standalone and not (best.typed or v["bi"] or v["latin"]):
            return False, False
        if "new" in q.flags and not (best.typed or v["bi"] or (self.personal and best.incoming)):
            return False, False
        if "vague" in q.flags and not (best.incoming or best.previous or best.typed):
            return False, False
        if best.lag < 4 and not best.typed:
            return False, False
        if v.get("incidental_match") or v.get("topic_bonus", 0) < 0 or v["other_issue"] or v["time_disagrees"]:
            return False, False
        if not self.timed and not (best.distinctive and (best.related or v["bi"] or v["latin"])):
            return False, False
        at, pt = FOCUS["rescue"][policy]
        if not self.timed:
            at += 0.08
            pt += 0.08
        if best.distinctive or best.typed:
            if not (self.personal or self.brief or v["bi"] or v["latin"] or best.incoming or best.previous):
                return False, False
            at -= 0.06 + 0.08 * best.incoming
            pt -= 0.04 + 0.08 * best.incoming
            if best.previous and not best.incoming:
                pt += 0.05
        elif best.lexical or best.overlap and (best.related or self.personal):
            if not (self.personal or self.brief or best.incoming or v["bi"]):
                return False, False
            at += 0.035 - 0.06 * best.related
            pt += 0.04 - 0.06 * best.related
        elif self.personal and (best.related or v["question"] or best.user in self.partners):
            at += 0.12 - 0.04 * best.exclusive
            pt += 0.15 - 0.05 * best.incoming
        else:
            return False, False
        if best.distance > 4 and not (best.incoming or best.distinctive):
            pt += 0.13
        if best.lag < 6:
            at += 0.08
            pt += 0.12
        can_link = best.incoming or best.lexical or best.typed or (best.previous and v["question"])
        self.actor_cutoff = at
        self.link_cutoff = pt
        return aw > at, bool(can_link and pw > pt)

    def reconsider(self, person, parent, policy, relations, ambiguous):
        best, aw, pw = self.strongest()
        if not best or ambiguous:
            return None
        chosen = self.by_id.get(parent)
        if chosen and chosen.typed:
            return None
        if parent and not chosen:
            return None
        if chosen and best.index != chosen.index:
            # Contradictory evidence is a reason to abstain, not name somebody new.
            if chosen.early or chosen.distance > 4 or not chosen.distinctive:
                return (person if person == best.user else None, None, False)
            return None
        if person and person != best.user:
            return None
        if person and self.timed and not best.typed:
            weak_fast = best.early and not best.lexical or best.lag < 4.2 and best.distance > 1
            uncertain = aw < 0.75 and (not best.distinctive or best.distance > 4)
            invalid = (
                not self.personal
                and not best.overlap
                and not best.lexical
                and not self.rows[best.index]["question"]
                and len(self.q.raw) >= 4
                and best.lag <= 7
            )
            if invalid or weak_fast and aw < 0.92 or uncertain:
                if invalid or aw < 0.80 or best.lag < 4.9 and not best.lexical:
                    return None, None, False
                if parent and pw < 0.88:
                    return person, None, False
            if parent and pw < 0.70 and not best.incoming and not best.distinctive:
                return person, None, False
        if parent:
            return None
        promote, link = self.rescue(best, aw, pw, policy)
        if promote or person:
            who = person or best.user
            reply_id = self.candidates[best.index].msg.mid if link else None
            if (who, reply_id) != (person, parent):
                return who, reply_id, False
            return None
        if not relations or not self.timed or not self.scales["contact"] or self.standalone:
            return None
        if self.q.flags & {"vague", "new"} or not (self.personal or best.lexical):
            return None
        # The graph can only confirm an already leading speaker. It cannot
        # override a prior choice or manufacture a parent-message pointer.
        delta = relations.get(best.user, 0.0)
        if not delta or aw < 0.42 or best.lag < 4 or not (best.related or best.lexical or best.exclusive):
            return None
        if not (best.lexical or best.overlap and best.related or self.personal and best.exclusive):
            return None
        v = self.rows[best.index]
        if v.get("incidental_match") or v["other_issue"] or v["time_disagrees"]:
            return None
        boosted = {
            u: x * math.exp(relations.get(u, 0.0) * min(1, self.scales["contact"])) for u, x in self.users.items()
        }
        total = self.total - sum(self.users.values()) + sum(boosted.values())
        support = boosted[best.user] / total
        if support <= FOCUS["social_gate"][policy] or support <= aw + 0.035:
            return None
        self.users = boosted
        self.total = total
        return best.user, None, True
