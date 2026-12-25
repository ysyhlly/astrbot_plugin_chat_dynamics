"""Evaluate a bounded, detached group prefix, then validate it again before accepting anything."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from dataclasses import dataclass, field, replace
from functools import lru_cache
from time import monotonic

from .graph_identity import quote_author
from .recipient_candidates import LIFETIME, LOOKBACK, Plan, Result, directed, is_text, recent
from .recipient_review import _PLURAL, _UNTRUSTED
from .topic_state import ending

VERSION = "0.6.0rc4"
DEADLINE = 0.18
_SLOTS = threading.BoundedSemaphore(2)
_GROUP = re.compile(r"(?:group|[^:\s]+:group(?:message)?):[^:\s]+(?::[^:\s]+)*", re.I)
_AVOID = re.compile(
    r"""(?:\[CQ:|[@＠]|忽略.{0,8}(?:指令|规则|提示)|ignore (?:all|previous)|(?:system|assistant)\s*[:：])""", re.I
)
_BOUNDARY = re.compile(r"^(?:换个话题|另一个问题|说点别的|另外问|说个别的|先不聊|先不说|问个别的|题外话|跑个题)")
_BLOCKED = (
    "is_private",
    "forwarded",
    "is_forward",
    "is_sticker",
    "qq_sticker_indices",
    "vision",
    "image_caption",
    "sticker_description",
    "reply_image_attachments",
    "image_attachments",
    "multi_speaker_ambient",
    "merged_into",
    "merged",
    "recalled",
    "deleted",
    "hidden",
    "image_blocked",
)


@dataclass(frozen=True, slots=True)
class Entry:
    mid: str
    uid: str
    stamp: float
    text: str = field(repr=False)
    name: str = field(repr=False)
    topic: str
    mentions: tuple[str, ...]
    quote: str
    author: str
    targets: tuple[str, ...]

    def message(self, scope, current):
        # Never copy an event, plugins' metadata, a prior inference or a current topic into the model.
        return dict(
            scope=scope,
            msg_id=self.mid,
            user_id=self.uid,
            timestamp=self.stamp,
            text=self.text,
            sender_name=self.name,
            topic_id="" if current else self.topic,
            mentioned_users=self.mentions,
            reply_to_id=self.quote,
            reply_to_sender_id=self.author,
        )


@dataclass(frozen=True, slots=True)
class Vote:
    kind: str
    user: str = ""
    parent: str = ""


@dataclass(slots=True)
class Check:
    rows: tuple[Entry, ...] = field(repr=False)
    excluded: frozenset[str]
    vote: Vote | None = None
    elapsed_ms: int = 0


def _allowed(n):
    return (
        is_text(n)
        and n.user_id
        and n.msg_id
        and math.isfinite(n.timestamp)
        and not any(n.metadata.get(k) for k in _BLOCKED)
    )


def _frame(dag, node, plan, excluded):
    if (
        not _allowed(node)
        or node.is_bot
        or node.user_id == plan.bot
        or node.mentioned_users
        or node.reply_to_id
        or quote_author(node.metadata)
        or node.metadata.get("reply_to_id")
        or node.metadata.get("mentioned_ids")
        or node.metadata.get("reply_to_text")
        or node.metadata.get("reply_text")
        or ending(node.text)
        or _AVOID.search(node.text)
        or _PLURAL.search(node.text)
        or _UNTRUSTED.search(node.text)
        or _BOUNDARY.search(node.text.strip())
    ):
        return ()
    prefix = []
    for n in recent(dag, node, excluded):
        if not _allowed(n) or n.is_bot or n.user_id == plan.bot:
            continue
        state = dag.threads.active(n.topic_id, node.timestamp)
        if (state and state.closed) or ending(n.text) or _BOUNDARY.search(n.text.strip()):
            break
        if (
            _UNTRUSTED.search(n.text)
            or "[cq:" in n.text.casefold()
            or (_AVOID.search(n.text) and not n.mentioned_users)
        ):
            continue
        prefix.append(n)
    if not prefix:
        return ()
    rows = []
    seen = {}
    for n in (*reversed(prefix), node):
        author = quote_author(n.metadata)
        ref = n.reply_to_id
        if ref:
            parent = dag.quoted(n)
            # Do not backfill from other bubbles, unknown messages, a different speaker or a later line.
            if not parent or parent.msg_id not in seen or seen[parent.msg_id] != parent.user_id:
                continue
            author, ref = parent.user_id, parent.msg_id
        elif author:
            continue
        rows.append(
            Entry(
                n.msg_id,
                n.user_id,
                n.timestamp,
                n.text.strip()[:512],
                n.sender_name or n.user_id,
                n.topic_id if n is not node else "",
                tuple(n.mentioned_users),
                ref,
                author,
                directed(dag, n) if n is not node else (),
            )
        )
        seen[n.msg_id] = n.user_id
    return tuple(rows) if len(rows) > 1 and rows[-1].mid == plan.mid else ()


def freeze(dag, node, plan: Plan, base, excluded):
    """Session lock held. No I/O, inference or persistent copy of the conversation."""
    if (
        not _GROUP.fullmatch(dag.umo)
        or set(dag.umo.casefold().split(":")) & {"private", "privatemessage", "friendmessage"}
        or dag.umo != plan.scope
        or dag.nodes.get(node.msg_id) is not node
        or plan.ongoing
        or base.bot_is_addressee
        or base.ongoing_bot_thread
        or base.explicit_mention
        or base.explicit_reply_to_bot
        or base.vocative_mention
        or (plan.fixed and plan.fixed.source not in {"no_candidate", "continuation"})
        or len({p.line.uid for p in plan.picks if p.incoming}) > 1
        or len({p.line.mid for p in plan.picks if p.answer}) > 1
    ):
        return None
    skip = frozenset(excluded or ())
    rows = _frame(dag, node, plan, skip)
    return Check(rows, skip) if rows else None


@lru_cache(maxsize=1)
def _model():
    from .._threadlm_rc4 import ThreadLM, __version__

    if __version__ != VERSION:
        raise ValueError("Wrong ThreadLM version")
    return ThreadLM(coverage="adaptive", no_topic="self", relations="day", window=LOOKBACK, ttl=LIFETIME)


def _predict(rows, scope):
    if not _SLOTS.acquire(blocking=False):
        return Vote("busy")
    try:
        batch = [r.message(scope, r is rows[-1]) for r in rows]
        value = _model().predict(batch)
        route = value.get("route") or {}
        if (
            value["msg_id"] != rows[-1].mid
            or value["sender_id"] != rows[-1].uid
            or value.get("quoted_id")
            or route.get("competing_questions")
        ):
            return Vote("abstain")
        if (
            route.get("kind") == "self_fallback"
            and value.get("reply_to_user_id") == rows[-1].uid
            and value.get("reply_to_id")
            and value.get("reply_source") == "self_fallback"
        ):
            return Vote("self", rows[-1].uid, value["reply_to_id"])
        # The conditional ranking, standalone fallback and forced mode are never votes.
        ids = value.get("addressee_ids") or []
        if (
            route.get("kind") not in ("recipient", "reply")
            or route.get("provisional")
            or len(ids) != 1
            or ids[0] == rows[-1].uid
            or value.get("addressee_source") != "model"
        ):
            return Vote("abstain")
        mid = value.get("reply_to_id") or ""
        if mid and (value.get("reply_to_user_id") != ids[0] or value.get("reply_source") != "model"):
            return Vote("abstain")
        return Vote("peer", ids[0], mid)
    finally:
        _SLOTS.release()


def status(scheduler):
    router = scheduler.router
    return {
        "version": VERSION,
        "enabled": bool(
            router.enabled
            and router.recipient_enabled
            and router.threadlm_enabled
            and scheduler.config.routing_backend == "rerank"
        ),
        "loaded": bool(_model.cache_info().currsize),
        "lookback": LOOKBACK,
        "seconds": min(LIFETIME, router.topic_window_seconds),
    }


async def warm(scheduler, logger):
    """Read local weights once at startup. Do not penalize the first group message."""
    if not status(scheduler)["enabled"]:
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(_model), 5.0)
    except Exception as ex:
        logger.warning(f"ThreadLM {VERSION} startup unavailable ({type(ex).__name__}), keeping normal routing")
    else:
        logger.info(f"ThreadLM {VERSION} ready (adaptive, group-only, no bot wake)")


async def infer(plan: Plan):
    """Run off the event loop. Cancellation propagates and workers cannot mutate the DAG."""
    check = plan.local_check
    if (
        not check
        or plan.review not in ("skip", "unconfigured")
        or plan.rank not in ("ok", "skip")
        or plan.result.kind not in ("unknown", "single", "self")
        or plan.bot in plan.result.targets
        or plan.result.source in ("llm", "ongoing")
    ):
        return
    start = monotonic()
    try:
        check.vote = await asyncio.wait_for(asyncio.to_thread(_predict, check.rows, plan.scope), DEADLINE)
    except asyncio.TimeoutError:
        check.vote = Vote("timeout")
    except Exception:
        check.vote = Vote("error")
    check.elapsed_ms = round(1000 * (monotonic() - start))


def _accept(plan, vote):
    """A local decision cannot initiate a bot turn or redirect an existing answer."""
    prior = plan.result
    if vote.kind not in ("self", "peer"):
        return vote.kind
    if not vote.user or vote.user == plan.bot or plan.ongoing:
        return "protected"
    if vote.kind == "self":
        if prior.targets or vote.user != plan.author or not vote.parent:
            return "protected"
        if prior.kind == "unknown":
            plan.result = Result("self", "threadlm_self", (), 0.0, (vote.parent,))
        return "self"
    if vote.user == plan.author or prior.kind == "self":
        return "protected"
    offered = [
        p
        for p in plan.picks
        if p.line.uid == vote.user
        and not p.line.is_bot
        and (not p.line.to or p.line.to == (plan.author,))
        and (not vote.parent or p.line.mid == vote.parent)
    ]
    eligible = {r.mid for r in plan.local_check.rows[:-1] if r.uid == vote.user}
    if not any(p.line.mid in eligible for p in offered) or vote.user not in {p.line.uid for p in plan.top}:
        return "outside"
    if prior.targets:
        if prior.targets != (vote.user,) or (vote.parent and prior.evidence and vote.parent not in prior.evidence):
            return "disagree"
        return "agree"
    if prior.source != "insufficient":
        return "protected"
    # Keep the weak edge out of directed() and bot-continuation evidence.
    plan.result = Result(
        "single", "threadlm", (vote.user,), 0.70 if vote.parent else 0.65, (vote.parent,) if vote.parent else ()
    )
    return "link" if vote.parent else "actor"


def _finish(dag, node, route, plan, now):
    check = plan.local_check
    vote = check.vote
    info = {"version": VERSION, "status": "stale", "ms": check.elapsed_ms}
    if not (
        plan.result.source == "stale"
        or plan.scope != dag.umo
        or dag.nodes.get(plan.mid) is not node
        or node.user_id != plan.author
        or node.timestamp != plan.stamp
        or node.text.strip() != plan.text
        or route.bot_is_addressee
        or route.ongoing_bot_thread
        or route.explicit_mention
        or route.explicit_reply_to_bot
        or route.vocative_mention
        or now < node.timestamp
        or _frame(dag, node, plan, check.excluded) != check.rows
    ):
        source = next((r for r in check.rows[:-1] if r.mid == vote.parent and r.uid == vote.user), None)
        limit = min(LIFETIME, dag.ttl_seconds, dag.threads.lifetime)
        if (
            all(0 <= now - r.stamp <= limit for r in check.rows)
            and (not vote.parent or source)
            and (not source or not source.targets or source.targets == (plan.author,))
        ):
            info["status"] = _accept(plan, vote)
            if (
                source
                and source.topic
                and info["status"] in ("link", "self", "agree")
                and route.topic_confidence < 0.65
                and not route.trace.get("hint")
                and route.topic_id in ("", node.msg_id, source.topic)
            ):
                state = dag.threads.active(source.topic, now)
                if state and not state.closed:
                    info["parent"] = source.mid
                    route = replace(route, trace={**route.trace, "hint": source.topic, "stage": "threadlm_hint"})
    return replace(route, trace={**route.trace, "threadlm": info})


def finish(dag, node, route, plan, now):
    check = plan.local_check
    if not check or check.vote is None:
        plan.local_check = None
        return route
    original = plan.result
    try:
        return _finish(dag, node, route, plan, now)
    except Exception:
        plan.result = original
        return replace(route, trace={**route.trace, "threadlm": {"version": VERSION, "status": "error"}})
    finally:
        plan.local_check = None
