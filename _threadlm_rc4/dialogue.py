"""A causal, hand-weighted second pass over explicit links and relative reply times.

The first decoder supplies semantic evidence. The second pass groups softmax
weights by speaker *before* deciding whether one exact turn is distinguishable.
No participant, room-specific parameters, language model call or learned state.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from .contrast import Contrast
from .focus import FOCUS
from .relations import affinities

PARAMS = json.loads(Path(__file__).with_name("dialogue.json").read_text("utf8"))
POLICIES = (*PARAMS["thresholds"], "v03", "legacy")
CONTINUATION = re.compile(PARAMS["continuation"])
FRESH = re.compile(PARAMS["fresh"])
ANSWER_CUE = re.compile(PARAMS["response"])
ANNOUNCEMENT = re.compile(PARAMS["announcement"])
FOLLOW = frozenset(("second", "reply", "follow", "feedback", "echo", "repeat"))
OPEN = frozenset(("question", "open", "invite", "action", "second"))
RESPONSE = frozenset(("reply", "feedback", "binary", "second"))
BLOCKED = frozenset(("room", "report", "shift", "correction", "close", "noise"))
UNCERTAIN = frozenset(("vague", "echo"))


def topic_evidence(q, candidates, rows, scales):
    """Distinguish anaphora and complementary words from a topic's incidental noun."""
    if q.flags & (BLOCKED | UNCERTAIN) or len(q.raw) < 4 or not scales["words"]:
        return
    # In a choice ("A 还是 B"), 还是 is not evidence of a continuing fault.
    reuse = bool(CONTINUATION.search(q.raw)) and not ("还是" in q.raw and ("选" in q.raw or "choice" in q.ask))
    fresh = bool(FRESH.search(q.raw))
    coeff = PARAMS["topic"]
    supporters = {}
    for p, v in zip(candidates, rows, strict=True):
        if v["uni"] or v["latin"] or v["sense"]:
            supporters[p.tid] = supporters.get(p.tid, 0) + 1
    for p, v in zip(candidates, rows, strict=True):
        if v["third"] or v["direct"] or v["incoming"] or v["qa"] or v["fix"] or v["bridge"]:
            continue
        if v["conflicts"] or v["incompatible"] or v["other_issue"] or v["shift_act"]:
            continue
        common = v["uni"] + v["latin"]
        noun = v["bi"] or v["latin"] or v["alias"]
        multiple = supporters.get(p.tid, 0) >= 2 and v["pooled"] > 0.12
        score = 0.0
        if reuse and (noun or common >= 2 or (common and multiple)):
            score += coeff["referential"]
        if multiple and (common >= 2 or noun):
            score += coeff["multiple"]
        if v["alias"] >= 0.8 and (common or reuse) and not fresh:
            score += coeff["synonym"]
        if not reuse and not multiple and v["bi"] <= 1 and not v["latin"] and common <= 2:
            if fresh and common:
                score += coeff["new_subject"]
            elif v["bi"] and len(q.raw) >= 7 and not v["alias"] and v["cover"] < 0.48:
                score += coeff["generic"]
        if score:
            v["topic_bonus"] = score * scales["words"]


def lag(age, length):
    """Smooth preference for plausible composing time. Not a hard age filter."""
    t = PARAMS["timing"]
    a = age / (1.0 + t["per_char"] * min(length, t["cap"]))
    if a < 1:
        score = t["early"]
    elif a < 4:
        score = t["early"] + 1.48 * (a - 1)
    elif a < 8:
        score = -0.56 + 0.19 * (a - 4)
    elif a < 14:
        score = t["peak"]
    else:
        score = t["peak"] - t["decay"] * math.log(a / 14)
    return score * t["scale"]


def _audit(values, cutoff, trace, ranked):
    """Show support and the null cutoff separately. Mass includes the null token."""
    order = sorted(values.items(), key=lambda item: -item[1])
    if not trace:
        return [{"id": key, "score": round(value, 4)} for key, value in order[:ranked]]
    items = [(None, cutoff), *order]
    items.sort(key=lambda item: -item[1])
    total = sum(value for _, value in items)
    return [{"id": key, "score": round(value, 4), "mass": round(value / total, 5)} for key, value in items]


def rerank(
    m,
    q,
    visible,
    candidates,
    rows,
    decoded,
    policy,
    scales,
    trace,
    ranked,
    relation_mode="window",
    history=None,
):
    enhanced = policy != "v03"
    if not enhanced:
        policy = "balanced"
    tid, mid, peer, (ti, ri, _), audit = decoded
    if len(candidates) < 2 or q.flags & BLOCKED or "report_name" in q.tags:
        return decoded
    if ti >= 0 and candidates[ti].msg.uid == m.uid and not peer:
        return decoded
    if ri >= 0:
        v = rows[ri]
        # Direct typed answers and precise, text-supported references outrank timing.
        if not v["third"] and (
            v["qa"]
            or v["bridge"]
            or v["fix"]
            or v["answer"] > 3.5
            or v["latin"]
            or v["bi"]
            or v["uni"] >= 2
            or v["named_entity"]
        ):
            return decoded
    if any(v["continuing"] for v in rows):
        return decoded
    if sum(1 for v in rows if v["qa"] and not v["third"] and not v["self"] and not v["conflicts"]) > 1:
        return decoded
    if (
        "vague" in q.flags
        and sum(1 for v in rows if v["question"] and not v["self"] and not v["third"] and not v["old"]) > 1
        and not peer
        and not mid
    ):
        return decoded
    now = m.stamp
    timed = now is not None and all(p.msg.stamp is not None for p in visible)
    if timed and now - visible[-1].msg.stamp < 4:
        timed = False
    uid = m.uid
    latest = None
    outgoing = {}
    incoming = {}
    participants = set()
    for p in visible:
        u = p.msg.uid
        if u == uid and latest is None:
            latest = p
        if timed and now - p.msg.stamp > 240:
            continue
        if not p.explicit or not p.to:
            continue
        if u == uid:
            for target in p.to:
                outgoing[target] = outgoing.get(target, 0) + 1
        elif uid in p.to:
            incoming[u] = incoming.get(u, 0) + 1
    for p in candidates:
        if p.msg.uid != uid:
            participants.add(p.msg.uid)
    if len(participants) < 2 and not incoming and not outgoing:
        return decoded
    if not timed and not incoming and not outgoing:
        return decoded
    last_to = next(
        (p.to for p in visible if p.msg.uid == uid and p.explicit and p.to and (not timed or now - p.msg.stamp <= 240)),
        (),
    )
    follow = bool(q.flags & FOLLOW)
    personal = bool(
        ANSWER_CUE.search(q.raw) or q.flags & {"question", "binary", "feedback", "second", "repeat", "echo"}
    )
    standalone = bool(ANNOUNCEMENT.search(q.raw))
    short = len(q.raw) <= 5 and not standalone
    actor_before = 0
    replied = set()
    addressed = set()
    reversed_calls = set()
    sent = {}
    seen_positions = {p.msg.mid: i for i, p in enumerate(candidates)}
    pairs = PARAMS["pair"]
    text = PARAMS["words"]
    speech = PARAMS["speech"]
    base = PARAMS["base"]
    person_mass = {}
    weights = []
    eligible = set()
    open_questions = {}
    null = math.exp(PARAMS["null"])
    total = null
    extra = (
        Contrast(m, q, visible, candidates, rows, incoming, outgoing, personal, standalone, timed, null, scales)
        if enhanced
        else None
    )
    for d, p in enumerate(visible, 1):
        u = p.msg.uid
        if u == uid:
            actor_before += 1
            if p.explicit:
                replied.update(p.to)
            if p.msg.quote:
                addressed.add(p.msg.quote)
            continue
        i = seen_positions.get(p.msg.mid)
        if i is None:
            continue
        v = rows[i]
        inc = bool(p.explicit and uid in p.to and u not in p.to)
        prev = u in last_to
        back = u in replied
        third = bool(v["third"])
        again = bool(latest and latest.explicit and u in latest.to and (not timed or now - latest.msg.stamp <= 240))
        shadow = (
            not inc
            and not third
            and any(
                h.msg.uid == u and h.explicit and uid in h.to and (not timed or p.msg.stamp - h.msg.stamp <= 23)
                for h in visible[d : d + 3]
            )
        )
        direct_count = incoming.get(u, 0)
        sent_count = outgoing.get(u, 0)
        relation = (
            pairs["incoming"] * inc
            + pairs["previous"] * prev
            + pairs["same_speaker_followup"] * shadow
            + pairs["return"] * again
            + pairs["exchange"] * min(2, max(0, direct_count + sent_count - int(inc)))
            + pairs["reciprocal"] * bool(direct_count and sent_count)
            + pairs["third"] * third
            + pairs["already_responded"] * (back and inc)
            + pairs["already_quoted"] * (p.msg.mid in addressed)
            + pairs["duplicate_call"] * (u in reversed_calls)
            + pairs["superseded"] * bool(actor_before and u in sent)
            + pairs["earlier"] * bool(actor_before)
        )
        words = (
            text["bigram"] * min(1, v["bi"])
            + text["char"] * min(2, v["uni"])
            + text["latin"] * min(v["latin"], 1)
            + text["alias"] * min(v["sense"], 1)
        )
        if p.enc.raw == q.raw:
            words *= text["exact_repeat_scale"]
        typed = bool(v["qa"] or v["bridge"] or v["fix"] or v["answer"] > 3.5)
        invitation = bool(p.enc.flags & OPEN and q.flags & RESPONSE)
        act = (
            speech["question"] * v["question"]
            + speech["answer"] * typed
            + speech["substantive"] * (len(p.enc.raw) >= 6)
            + speech["second_person"] * ("second" in q.flags and (inc or prev))
            + speech["conflict"] * v["incompatible"]
            + speech["invitation"] * invitation
        )
        time_score = lag(now - p.msg.stamp, len(q.raw)) if timed else -PARAMS["timing"]["unknown_step"] * (d - 1)
        followed = u in sent and (not timed or sent[u] - p.msg.stamp <= 18)
        time_score += (
            base["distance"] * (d - 1) + base["speaker_break"] * min(actor_before, 4) + base["followed"] * followed
        )
        z = (
            relation * scales["contact"]
            + time_score * scales["recent"]
            + words * scales["words"]
            + act * scales["answer"]
            + base["recipient"] * (peer == u)
            + base["reply"] * (mid == p.msg.mid)
        )
        w = math.exp(z)
        total += w
        valid = not (third or v["incompatible"] or v["conflicts"] or p.msg.mid in addressed)
        if extra is not None:
            extra.observe(i, p, v, d, inc, prev, shadow, back, u in reversed_calls, valid, z)
        sent[u] = p.msg.stamp
        if inc:
            reversed_calls.add(u)
        # Invalid turns still compete against the null. Never redirect a third-party call.
        if not valid:
            continue
        if inc and v["question"] and d <= 8 and (not timed or 3 <= now - p.msg.stamp <= 90):
            open_questions.setdefault(u, set()).add(p.tid)
        rich = bool(v["bi"] or v["latin"] or v["uni"] >= 2 or (v["uni"] and len(q.raw) <= 6))
        lexical = bool(rich or v["uni"] or v["sense"])
        strong = bool(inc or (prev and (direct_count or again)) or rich or typed or invitation)
        likely = bool(strong or shadow or prev or (follow and "vague" not in q.flags) or lexical or peer == u)
        if policy == "precision":
            allowed = strong
        elif policy == "balanced":
            allowed = likely
        else:
            allowed = (
                likely or (v["question"] and len(q.raw) > 3) or ("new" not in q.flags and (direct_count or sent_count))
            )
        if not timed:
            allowed = strong and (inc or typed or rich or (prev and follow))
        if "new" in q.flags and not (typed or rich or (follow and inc)):
            allowed = False
        if not (inc or prev or typed or tid) and (v["other_issue"] or v.get("topic_bonus", 0) < 0):
            # Timing cannot revive a generic noun rejected as a different subject.
            allowed = False
        # Recency and an old conversation are not sufficient evidence that the
        # current message is even a reply. Long independent statements stay open.
        if not (lexical or typed or personal or short or (follow and not standalone and len(q.raw) <= 7)):
            allowed = False
        if standalone and not (
            typed
            or v["bi"]
            or v["latin"]
            or v["alias"]
            or (personal and ("second" in q.flags or "question" in q.flags))
        ):
            allowed = False
        if policy == "precision" and not (personal or typed or lexical or (short and inc and v["question"])):
            allowed = False
        if "vague" in q.flags and not (inc or typed or invitation or (prev and again)):
            allowed = False
        weights.append((i, w))
        person_mass[u] = person_mass.get(u, 0.0) + w
        if allowed:
            eligible.add(i)
    if not weights:
        if not peer and not mid:
            return decoded
        winner = None
        best = -1
        confidence = link_conf = 0.0
    else:
        winner = max(person_mass, key=person_mass.get)
        best, peak = max((pair for pair in weights if candidates[pair[0]].msg.uid == winner), key=lambda pair: pair[1])
        confidence = person_mass[winner] / total
        link_conf = peak / total
    thresholds = PARAMS["thresholds"][policy]
    penalty = 0 if timed else 0.06
    person_cutoff = thresholds["recipient"] + penalty if best in eligible else 1.0
    accepted = bool(winner and confidence > person_cutoff)
    person = winner if accepted else None
    ambiguous = bool(
        person
        and len(open_questions.get(person, ())) > 1
        and not any(
            v["qa"] or v["fix"] or v["bridge"] or v["bi"] or v["latin"] or v["schedule"] or v["agrees"]
            for p, v in zip(candidates, rows, strict=True)
            if p.msg.uid == person
        )
    )
    parent_cutoff = 1.0 if ambiguous else thresholds["reply"] + penalty
    topic_cutoff = 1.0 if ambiguous else thresholds["topic"] + penalty
    new_parent = candidates[best].msg.mid if accepted and link_conf > parent_cutoff else None
    if not timed and not person and peer and (ri < 0 or not rows[ri]["third"]):
        # With no reliable clock, keep a prior guess only when there is current
        # language evidence, an exchange, or a short turn from the latest peer.
        recent_ids = {p.msg.mid for p in visible[:12]}
        overlapping = any(
            p.msg.uid == peer and (rows[i]["uni"] or rows[i]["latin"] or rows[i]["qa"])
            for i, p in enumerate(candidates)
            if p.msg.mid in recent_ids
        )
        next_peer = next(
            (p.msg.uid for p in visible if p.msg.uid != uid and p.enc.usable and (not p.explicit or uid in p.to)),
            None,
        )
        if not standalone and (personal or overlapping or peer in last_to or (short and next_peer == peer)):
            return decoded
    changed = social = False
    if extra is not None and extra.choices:
        strongest, actor_score, _ = extra.strongest()
        unresolved = not person and not peer and not mid and not any(v["continuing"] for v in rows)
        ties = (
            affinities(m, visible, relation_mode, history)
            if (unresolved and timed and 0.42 <= actor_score < 1 and relation_mode != "off")
            else {}
        )
        competing = len(open_questions.get(strongest.user, ())) > 1 and not (strongest.typed or strongest.distinctive)
        revised = extra.reconsider(person, new_parent, policy, ties, ambiguous or competing)
        if revised is not None:
            person, new_parent, social = revised
            changed = True
            best = strongest.index
            total = extra.total
            person_mass = extra.users
            weights = [(v.index, v.weight) for v in extra.choices]
            person_cutoff = FOCUS["social_gate"][policy] if social else extra.actor_cutoff if person else 1.0
            parent_cutoff = extra.link_cutoff if new_parent else 1.0
            topic_cutoff = parent_cutoff
    if not person and not mid and not peer:
        return decoded
    if person == peer and new_parent == mid and not ambiguous and not social:
        return decoded
    next_index = -1
    original_topic = False
    if new_parent:
        next_index = best
    elif social:
        # Relationship evidence may resolve a person, never a topic or parent.
        next_index = ti
        original_topic = True
    elif person:
        by_topic = {}
        for i, w in weights:
            p = candidates[i]
            if p.msg.uid == person:
                by_topic[p.tid] = by_topic.get(p.tid, 0) + w
        topic = max(by_topic, key=by_topic.get)
        if by_topic[topic] / total > topic_cutoff:
            next_index = max(
                ((i, val) for i, val in weights if candidates[i].msg.uid == person and candidates[i].tid == topic),
                key=lambda pair: pair[1],
            )[0]
        elif not ambiguous and tid and tid in by_topic and ti >= 0 and rows[ti]["words"] >= 2.2:
            next_index = ti
            original_topic = True
    elif tid and ti >= 0 and (rows[ti]["words"] >= 2.2 or rows[ti]["answer"] >= 2.5) and not rows[ti]["third"]:
        next_index = ti
        original_topic = True
    topic = candidates[next_index].tid if next_index >= 0 else None
    if trace or ranked:
        authors = {u: value / total for u, value in person_mass.items()}
        topics = {}
        messages = {}
        for i, w in weights:
            p = candidates[i]
            if person and p.msg.uid != person:
                continue
            topics[p.tid] = topics.get(p.tid, 0.0) + w / total
            if topic == p.tid and person == p.msg.uid:
                messages[p.msg.mid] = w / total
        audit = {
            "topic": audit["topic"]
            if original_topic
            else _audit(topics, topic_cutoff if person else 1.0, trace, ranked),
            "reply": _audit(messages, parent_cutoff, trace, ranked),
            "recipient": _audit(authors, person_cutoff, trace, ranked),
        }
        if trace:
            for v, p in zip(rows, candidates, strict=True):
                v["same_parent"] = int(p.msg.mid == new_parent)
                v["same_topic"] = int(p.tid == topic)
                v["dialogue"] = True
                v["observed_time"] = timed
                v["contrast"] = changed
                v["relationship"] = social and p.msg.uid == person
    if social:
        rows[best]["relationship"] = True
    return topic, new_parent, person, (next_index, best if new_parent else -1, best if person else -1), audit
