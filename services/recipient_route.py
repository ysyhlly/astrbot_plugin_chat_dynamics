"""Turn integration. Freeze under the session lock, infer outside it, validate again at commit."""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import replace

from ..models import RoutingResult
from . import threadlm_route, topic_join
from .graph_identity import quote_author
from .recipient_candidates import EDGE, LIFETIME, LIMIT, LOOKBACK, RECENT, Plan, Result, directed, is_text, prepare
from .recipient_review import decide, review
from .room_rhythm import spoken_direction
from .topic_state import ending, usable


def recipient_summary(owner, node=None):
    """Expose the live limits or direction through the existing authenticated graph API."""
    if node is None:
        router = owner.router
        enabled = router.enabled and router.recipient_enabled and owner.config.routing_backend == "rerank"
        return {
            "enabled": enabled,
            "recent": RECENT,
            "lookback": LOOKBACK,
            "limit": LIMIT,
            "seconds": min(LIFETIME, router.topic_window_seconds),
            "review": bool(
                enabled and router.recipient_review_enabled and owner.runtime_tuning.get("discussion_llm_provider")
            ),
        }
    if owner.is_private or not owner.group_id or not usable(node):
        return {}
    edge = node.metadata.get(EDGE)
    if not isinstance(edge, dict):
        return {}
    link = edge.get("topic_link")
    return {
        **({"topic_link": link} if link else {}),
        "recipient": {
            "kind": edge["kind"],
            "source": edge["source"],
            "to": list(edge["to"]),
            "confidence": edge["confidence"],
        }
    }


def mark_fragments(dag, node, batch, author):
    node.metadata["multi_speaker_ambient"] = batch.multi_speaker_ambient
    if not batch.multi_speaker_ambient:
        for mid in batch.merged_msg_ids:
            fragment = dag.nodes.get(mid)
            if fragment and fragment is not node and fragment.user_id == author and not fragment.is_bot:
                fragment.metadata["merged_into"] = node.msg_id


def _peer_call(dag, node, bot, names) -> Result | None:
    if node.mentioned_users or node.reply_to_id or node.metadata.get("at_all") or quote_author(node.metadata):
        return None
    direction = spoken_direction(dag, node, bot, names)
    return direction if direction and direction.source == "peer_call" else None


def _observe_individuals(sess, batch, names):
    """Remember clear per-author directions in an ambient batch without asking models or joining threads."""
    dag = sess.dag
    items = [*batch.target_items, *batch.background_items] if batch.multi_speaker_ambient else batch.background_items
    for item in items:
        actual = dag.nodes.get(item.msg_id)
        if (
            not actual
            or actual.user_id != item.user_id
            or actual.is_bot
            or not usable(actual)
            or EDGE in actual.metadata
        ):
            continue
        # Use the original fragment, never the combined multi-author text or merged mention set.
        line = replace(
            actual,
            text=item.text,
            mentioned_users=list(item.mentioned_users),
            reply_to_id=item.reply_to_id,
            metadata={**actual.metadata, "multi_speaker_ambient": False},
        )
        observed = prepare(dag, line, RoutingResult(), bot=sess.bot_id, names=names, check_llm=False)
        decide(observed)
        r = observed.result
        if r.source == "media":
            r = _peer_call(dag, line, sess.bot_id, names) or r
        if r.source == "peer_call":
            actual.metadata["_audience_switch"] = True
        if r.targets and r.source not in ("direction", "question", "pair"):
            actual.metadata[EDGE] = {
                "kind": r.kind,
                "to": r.targets,
                "source": r.source,
                "active": False,
                "evidence": r.evidence,
                "confidence": r.confidence,
            }


def prepare_turn(scheduler, sess, node, batch, base) -> Plan | None:
    router = scheduler.router
    if not sess.group_id or sess.is_private:
        return None
    names = tuple(scheduler.config.bot_names)
    enabled = router.enabled and router.recipient_enabled and scheduler.config.routing_backend == "rerank"
    if enabled and (batch.multi_speaker_ambient or batch.background_items):
        _observe_individuals(sess, batch, names)
    # The normal text path resolves names in prepare(). Keep the same boundary on
    # captions and when recipient ranking is off, using one original speaker only.
    if (not batch.multi_speaker_ambient and not batch.merged_msg_ids and not base.vocative_mention
            and (not enabled or not is_text(node))):
        if direction := _peer_call(sess.dag, node, sess.bot_id, names):
            return Plan(
                node.user_id, node.msg_id, node.timestamp, node.text.strip(), sess.bot_id,
                fixed=direction, result=direction, scope=sess.dag.umo, check_llm=False,
            )
    if not enabled:
        return None
    plan = prepare(
        sess.dag,
        node,
        base,
        bot=sess.bot_id,
        names=names,
        excluded=batch.merged_msg_ids,
        check_llm=router.recipient_review_enabled,
    )
    if (
        getattr(router, "threadlm_enabled", True)
        and not batch.multi_speaker_ambient
        and not getattr(batch, "image_attachments", None)
    ):
        try:
            plan.local_check = threadlm_route.freeze(sess.dag, node, plan, base, batch.merged_msg_ids)
        except Exception:
            # Unsupported input must not interrupt the established recipient route.
            plan.local_check = None
        if plan.local_check and not batch.background_items and not (set(batch.merged_msg_ids) - {node.msg_id}):
            plan.topic_anchor = topic_join.freeze(sess.dag, node, plan)
    return plan


def can_prefetch(plan: Plan | None) -> bool:
    return plan is None or bool(plan.fixed and plan.bot in plan.fixed.targets)


def rank_documents(plan: Plan | None) -> list[tuple[str, str]]:
    """Use the same provider request as discussion ranking. At most 12 recent + 4 rescued lines."""
    if not plan or plan.fixed or len(plan.picks) < 2:
        return []
    older = sorted((p for p in plan.picks if p.line.distance > RECENT), key=lambda p: -p.score)[:4]
    candidates = [p for p in plan.picks if p.line.distance <= RECENT] + older
    if len(candidates) < 2:
        return []
    plan.rank = "pending"
    return [
        (p.line.mid, json.dumps({"recipient": True, "discussion": p.line.text, "recent": []}, ensure_ascii=False))
        for p in candidates
    ]


def split_scores(plan: Plan, rows, topics: int, documents: list[tuple[str, str]]) -> list[dict]:
    """A sidecar can reject the entire topic partition while returning valid utterance scores."""
    scores = {}
    count = topics + len(documents)
    plan.rank = "invalid"
    if not isinstance(rows, list):
        return []
    for item in rows:
        if not isinstance(item, dict):
            return []
        idx = item.get("index")
        score = item.get("relevance_score", item.get("score"))
        if (
            type(idx) is not int
            or not 0 <= idx < count
            or idx in scores
            or type(score) not in (int, float)
            or not 0 <= score <= 1
            or not math.isfinite(score)
        ):
            return []
        scores[idx] = float(score)
    if set(scores) not in (set(range(count)), set(range(topics, count))):
        return []
    plan.scores = {mid: scores[topics + i] for i, (mid, _) in enumerate(documents)}
    plan.rank = "ok"
    return [r for r in rows if r["index"] < topics]


async def resolve(router, base, plan, text, candidates, llm, rerank_provider, provider, umo, busy):
    route = base
    # No model work for strong anchors, terminations, mixed-speaker text or media.
    if plan.fixed and plan.fixed.source not in ("public", "continuation", "no_candidate", "ongoing"):
        return route
    if (
        not base.trace.get("quote")
        and not ending(text)
        and text.strip()
        and (base.topic_confidence < 0.85 or not plan.fixed)
    ):
        topics = candidates if base.topic_confidence < 0.85 else []
        try:
            route = await asyncio.wait_for(
                router._attribute_rerank(base, text, topics, llm, rerank_provider, umo=umo, recipients=plan),
                timeout=router.rerank_timeout,
            )
        except asyncio.TimeoutError:
            base.trace["stage"] = "rerank_error"
        if plan.rank == "pending":
            plan.rank = "error"
    if decide(plan):
        if router.reviewing or busy and busy():
            plan.review = "busy"
        else:
            router.reviewing = True
            try:
                await review(
                    plan, llm, provider=provider, umo=umo, timeout=router.llm_timeout, floor=router.rerank_threshold
                )
            finally:
                router.reviewing = False
    if getattr(router, "threadlm_enabled", True) and text.strip() == plan.text:
        await threadlm_route.infer(plan)
    return route


def _valid(dag, node, plan: Plan, now: float) -> bool:
    if (
        dag.umo != plan.scope
        or dag.nodes.get(node.msg_id) is not node
        or node.user_id != plan.author
        or node.msg_id != plan.mid
        or node.timestamp != plan.stamp
        or node.text.strip() != plan.text
        or not usable(node)
    ):
        return False
    if plan.fixed:
        return True
    if not is_text(node) or node.mentioned_users or node.reply_to_id:
        return False
    # A hidden, recalled, reattributed or pruned source invalidates this answer, including tied alternatives.
    evidence = set(plan.review_ids) | set(plan.result.evidence) | {p.line.mid for p in plan.top}
    expected = {line.mid: line for line in plan.rows}
    expected.update((p.line.mid, p.line) for p in plan.picks)
    for mid in evidence:
        old = expected.get(mid)
        source = dag.nodes.get(mid)
        if (
            not old
            or not source
            or not is_text(source)
            or source.user_id != old.uid
            or source.timestamp != old.stamp
            or source.text.strip()[:180] != old.text
            or directed(dag, source) != old.to
            or not 0 <= now - source.timestamp <= min(LIFETIME, dag.ttl_seconds, dag.threads.lifetime)
        ):
            return False
        state = dag.threads.active(source.topic_id, now)
        if state and state.closed:
            return False
    return True


def commit(dag, node, route: RoutingResult, plan: Plan | None, *, now: float | None = None) -> RoutingResult:
    """A direction is a relation between speakers, never a platform receipt or inferred bot wake."""
    if plan is None:
        return route
    stamp = time.time() if now is None else now
    if not _valid(dag, node, plan, stamp):
        plan.result = Result("unknown", "stale")
        plan.quoted, plan.top = "", []
    route = threadlm_route.finish(dag, node, route, plan, stamp)
    if plan.topic_anchor:
        route = topic_join.finish(dag, node, route, plan, stamp)
    r = plan.result
    trace = {**route.trace, "recipient": plan.diagnostics()}
    if r.kind == "self":
        r = replace(r, targets=(), confidence=0.0)
        plan.result = r
        route = replace(
            route,
            trace=trace,
            reason="recipient_self",
            addressee_ids=(),
            addressee_confidence=0.0,
            bot_is_addressee=False,
            ongoing_bot_thread=False,
        )
    elif r.source in {"mention", "quote", "bot_call", "ongoing"}:
        route = replace(route, trace=trace, addressee_ids=r.targets)
    else:
        # Recipient ranking may remove a presumed bot follow-up, never create one.
        ongoing = bool(route.bot_is_addressee and route.ongoing_bot_thread and r.targets == (plan.bot,))
        reason = (
            "rule_peer_vocative"
            if r.source == "peer_call"
            else "recipient_" + r.source
            if r.targets
            else "recipient_" + r.kind
        )
        route = replace(
            route,
            addressee_ids=r.targets,
            addressee_confidence=r.confidence,
            bot_is_addressee=ongoing,
            ongoing_bot_thread=ongoing,
            reason=reason,
            trace=trace,
        )
    if not is_text(node) or r.source == "stale":
        # An image caption ends an older bot exchange without becoming ranking evidence.
        if r.source == "peer_call":
            node.metadata["_audience_switch"] = True
        return route
    # A weak prediction is visible to the current judge only. It cannot seed a positive feedback loop.
    active = (
        r.kind == "single"
        and len(r.targets) == 1
        and r.targets[0] not in (node.user_id, plan.bot)
        and not ending(node.text)
        and (
            r.source in ("mention", "quote", "peer_call", "quoted_to_peer", "answer", "exchange")
            or r.confidence >= 0.85
        )
    )
    node.metadata[EDGE] = {
        "kind": r.kind,
        "to": r.targets,
        "active": active,
        "source": r.source,
        "confidence": r.confidence,
        "evidence": r.evidence,
        **({"topic_link": trace["topic_link"]} if "topic_link" in trace else {}),
    }
    return route
