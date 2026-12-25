"""Causal, in-memory conversation attribution. No persistence, API calls or bot actions."""

from __future__ import annotations

from dataclasses import dataclass, replace

from . import acts, recovery
from .encoding import Encoding, Message, address
from .relations import confirmed_target


@dataclass(slots=True)
class Turn:
    msg: Message
    enc: Encoding
    tid: str
    title: str
    to: tuple[str, ...]
    explicit: bool
    parent: str
    clean: str
    confirmed_target: str
    act: acts.Act | None
    known_topic: bool
    reason: str
    # Keep optional readout separate, so no guessed link can change later evidence.
    recovered: recovery.Attribution | None = None


@dataclass(frozen=True, slots=True)
class QuoteAnchor:
    """Beyond the scoring window, retain only the message and its topic."""

    msg: Message
    tid: str
    title: str

    @classmethod
    def compact(cls, turn):
        return cls(turn.msg, turn.tid, turn.title or _title(turn.enc.raw))


def _older_quote(m, archive, ttl, window):
    if not m.quote or not archive:
        return None
    for d, p in enumerate(reversed(archive), window + 1):
        if p.msg.mid == m.quote and p.msg.scope == m.scope and p.msg.channel == m.channel:
            if 0 <= _age(m.stamp, p.msg.stamp, d) <= ttl and not p.msg.hidden:
                return p
    return None


def _kind(ids, uid):
    if len(ids) > 1:
        return "multi"
    return "self" if ids == (uid,) else "single" if ids else "unknown"


def _title(s):
    s = s.strip(" \n，。：！？!?,.:~～")
    return s[:27] + "…" if len(s) > 28 else s


def _age(now, prev, distance):
    return now - prev if now is not None and prev is not None else distance * 6


def _recent(m, history, limit, ttl):
    # With no clock, each visible prior turn costs six seconds of the TTL.
    # Histories here are already partitioned by room and bounded by the window.
    size = len(history)
    return [
        p
        for i, p in enumerate(history)
        if p.msg.scope == m.scope and p.msg.channel == m.channel and 0 <= _age(m.stamp, p.msg.stamp, size - i) <= ttl
    ][-limit:]


def _prediction_prefix(parsed, window, quote_window, ttl):
    """Bound single-shot reconstruction. Only an actual cross-window quote needs extra history."""
    last = parsed[-1]
    if last.hidden:
        return [last]
    earlier = []
    for i in range(len(parsed) - 2, -1, -1):
        p = parsed[i]
        if p.hidden or p.scope != last.scope or p.channel != last.channel:
            continue
        if 0 <= _age(last.stamp, p.stamp, len(earlier) + 1) <= ttl:
            earlier.append(p)
            if len(earlier) == quote_window:
                break
    earlier.reverse()
    if len(earlier) > window:
        # Without a link to an older ID, the shorter call must give exactly
        # the same result even when the caller enables extended lookup.
        cut = len(earlier) - window
        refs = {p.quote for p in earlier[cut:] if p.quote}
        if last.quote:
            refs.add(last.quote)
        if not refs or not any(p.mid in refs for p in earlier[:cut]):
            earlier = earlier[cut:]
    earlier.append(last)
    return earlier


def _resolve_calls(history, names, current):
    """A first-time speaker's name can clarify an earlier call in this prefix.

    Do not rewrite cached turns. Explicit platform IDs always take precedence.
    """
    seen = []
    for p in history:
        if p.msg.mentions or p.msg.quote:
            seen.append(p)
            continue
        text = p.msg.text
        if "@" in text or "＠" in text or p.explicit or current.name in text or current.uid in text:
            ids, via, _ = address(p.msg, names)
            if via in ("mention", "vocative", "unresolved_name"):
                target = confirmed_target(p.msg, via, ids, "")
                p = replace(p, to=ids, explicit=bool(ids), confirmed_target=target)
        seen.append(p)
    return seen


def _detailed(vectors, history, q, audit):
    rows = []
    for p, v in zip(history, vectors, strict=True):
        rows.append(
            {
                "msg_id": p.msg.mid,
                "topic_id": p.tid,
                "user_id": p.msg.uid,
                "shared": sorted(q.bi & p.enc.bi) + sorted(q.ascii & p.enc.ascii),
                "qa": sorted(q.answer & p.enc.ask),
                "attention": {k[2:]: round(v[k], 5) for k in v if k.startswith("h_")},
                "signals": {k: round(v[k], 4) for k in ("words", "answer", "contact", "recent", "pooled")},
                "cues": [
                    k
                    for k in (
                        "incoming",
                        "third",
                        "returns",
                        "fix",
                        "incompatible",
                        "direct",
                        "bridge",
                        "continuing",
                        "answered",
                        "same_topic",
                        "same_parent",
                        "dialogue",
                        "observed_time",
                        "contrast",
                        "relationship",
                        "separate_details",
                        "incidental_match",
                    )
                    if v.get(k)
                ],
            }
        )
    labels = {p.tid: p.title or None for p in history}
    for t in audit.get("topic", []):
        if t["id"] is not None:
            t["label"] = labels[t["id"]]
    return {"candidates": rows, "tokens": audit}


def _with_shortlist(out, top_k, trace):
    """Optional, read-only ranking. A rejected pointer never becomes a confirmed link."""
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 0 <= top_k <= 10:
        raise ValueError("top_k 应在 0 到 10 之间")
    if top_k:
        ranks = out.get("trace", {}).get("tokens", {})
        options = {}
        for slot in ("topic", "recipient", "reply"):
            if slot == "recipient" and (
                out["addressee_kind"] in {"room", "multi", "self"}
                or out["addressee_source"] not in {"model", "insufficient"}
            ):
                continue
            if slot == "reply" and out["addressee_kind"] in {"room", "multi", "self"}:
                continue
            eligible = [x for x in ranks.get(slot, []) if x["id"] is not None]
            if eligible:
                options[slot] = [{k: v for k, v in x.items() if k != "mass"} for x in eligible[:top_k]]
        out["candidates"] = options
        if not trace:
            out.pop("trace", None)
    return out
