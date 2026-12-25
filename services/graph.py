"""Deterministic ConversationDAG and switchable Rerank/LLM multi-speaker attribution."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from ..defaults import (
    DEFAULT_RECIPIENT_GAP_SECONDS,
    DEFAULT_RECIPIENT_LIFETIME_SECONDS,
    DEFAULT_REPLY_HISTORY_MESSAGES,
    DEFAULT_TOPIC_WINDOW_SECONDS,
    DISCUSSION_LLM_SYSTEM_PROMPT,
    RERANK_HIGH_RULE_CONFIDENCE,
    RERANK_MARGIN,
    RERANK_THRESHOLD,
    RERANK_TIMEOUT_SECONDS,
    ROUTING_LLM_TIMEOUT_SECONDS,
)
from ..models import ConversationNode, RoutingResult
from ..sdk import LLMGateway
from . import recipient_route
from .conversation_dag import ConversationDAG as ConversationDAG
from .graph_identity import explicit_direction, match_bot_call, quote_author, switched
from .graph_support import unwrap_fenced_json
from .recipient_candidates import is_text, recent, speech_direction
from .topic_history import history_row
from .topic_state import ending, text_keys, usable

logger = logging.getLogger("chat_dynamics.graph")

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{1,2}", re.IGNORECASE)
_PARTICLES = frozenset("了呢吗啊的吧呀嘛哦啦呗哈哇嗯")
_FILLER_RE = re.compile(r"^(?:嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$", re.I)


def _lexical_tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall((text or "").lower()))


def _matches_bot_name(text: str, name: str) -> bool:
    return bool(match_bot_call(text, (name,)))


class ConversationRouter:
    """Deterministic conversation routing + out-of-lock switchable Rerank/LLM attribution."""

    def __init__(
        self,
        *,
        topic_window_seconds: float = DEFAULT_TOPIC_WINDOW_SECONDS,
        recipient_gap: float = DEFAULT_RECIPIENT_GAP_SECONDS,
        recipient_lifetime: float = DEFAULT_RECIPIENT_LIFETIME_SECONDS,
        ongoing_thread_window: float = 120.0,
        rerank_threshold: float = RERANK_THRESHOLD,
        rerank_margin: float = RERANK_MARGIN,
        rerank_timeout: float = RERANK_TIMEOUT_SECONDS,
        llm_timeout: float = ROUTING_LLM_TIMEOUT_SECONDS,
        enabled: bool = True,
        history_messages: int = DEFAULT_REPLY_HISTORY_MESSAGES,
    ) -> None:
        self.topic_window_seconds = topic_window_seconds
        self.recipient_gap = recipient_gap
        self.recipient_lifetime = recipient_lifetime
        self.ongoing_thread_window = max(1.0, float(ongoing_thread_window))
        self.rerank_threshold = rerank_threshold
        self.rerank_margin = rerank_margin
        self.rerank_timeout = rerank_timeout
        self.llm_timeout = llm_timeout
        self.enabled = enabled
        self.recipient_enabled = self.recipient_review_enabled = True
        self.threadlm_enabled = True
        self.reviewing = False
        self.history_messages = max(16, int(history_messages))

    def configure(
        self,
        *,
        topic_window_seconds: float | None = None,
        ongoing_thread_window: float | None = None,
        rerank_threshold: float | None = None,
        rerank_margin: float | None = None,
        rerank_timeout: float | None = None,
        llm_timeout: float | None = None,
        enabled: bool | None = None,
        history_messages: int | None = None,
    ) -> None:
        if topic_window_seconds is not None:
            self.topic_window_seconds = max(30.0, float(topic_window_seconds))
        if ongoing_thread_window is not None:
            self.ongoing_thread_window = max(5.0, min(600.0, float(ongoing_thread_window)))
        if rerank_threshold is not None:
            self.rerank_threshold = max(0.0, min(1.0, float(rerank_threshold)))
        if rerank_margin is not None:
            self.rerank_margin = max(0.0, min(1.0, float(rerank_margin)))
        if rerank_timeout is not None:
            self.rerank_timeout = max(1.0, min(30.0, float(rerank_timeout)))
        if llm_timeout is not None:
            self.llm_timeout = max(1.0, min(30.0, float(llm_timeout)))
        if enabled is not None:
            self.enabled = bool(enabled)
        if history_messages is not None:
            self.history_messages = max(16, int(history_messages))

    def feedback_target(
        self, dag: ConversationDAG, node: ConversationNode, *, bot_id: str, direct: bool, bot_names: tuple[str, ...] = (),
    ) -> dict[str, str]:
        """One feedback anchor per message, before batching. Do not infer a receipt from proximity."""
        other = {"kind": "other"}
        background = {"kind": "background"}
        author = quote_author(node.metadata)
        if (not bot_id or node.user_id == bot_id or not usable(node) or (author and author != bot_id)
                or any(uid != bot_id for uid in node.mentioned_users) or node.metadata.get("at_all")):
            return other
        if ref := node.reply_to_id:
            parent = dag.quoted(node)
            if parent is None:
                # After restart only an explicitly identified bot quote can use a persisted receipt.
                if ref in dag.nodes or ref in dag.receipts.aliases or author != bot_id:
                    return other
            # ReceiptIndex rejects hidden/ambiguous aliases and strips expired text.
            # A verified platform reference survives the thread without reconnecting it.
            elif not parent.is_bot or parent.user_id != bot_id or not usable(parent):
                return other
            return {"kind": "exact", "message_id": ref}
        past = [p for p in dag.get_recent_nodes(21) if p.msg_id != node.msg_id and p.timestamp <= node.timestamp][-20:]
        last = next((p for p in reversed(past) if p.is_bot), None)
        if not last or last.user_id != bot_id or not usable(last) or node.timestamp - last.timestamp > self.ongoing_thread_window:
            return background
        if direct:
            return {"kind": "direct", "message_id": last.msg_id}
        if (not author and not node.mentioned_users and is_text(node)
                and speech_direction(node, recent(dag, node, set()), bot_id, bot_names)):
            # A second fragment may arrive before the first one has a committed recipient edge.
            # Retain the boundary only, never a guessed user ID or a delivery receipt.
            node.metadata["_audience_switch"] = True
            return other
        # The original speaker must still be in the exchange. Never infer feedback from adjacency.
        source = dag.quoted(last)
        if (source and usable(source) and source.user_id == node.user_id and not source.metadata.get("multi_speaker_ambient")
                and self._find_ongoing_bot_thread(dag, node, past, bot_id) is last):
            return {"kind": "target", "message_id": last.msg_id}
        return background

    def route_deterministic(
        self,
        dag: ConversationDAG,
        node: ConversationNode,
        *,
        bot_id: str,
        bot_names: tuple[str, ...] = (),
        exclude_msg_ids: set[str] | None = None,
    ) -> tuple[RoutingResult, list[dict[str, Any]], list[dict[str, Any]]]:
        """Fast deterministic pass (in-lock safe). Returns (result, topic_candidates, history)."""
        dag.threads.lifetime = min(self.topic_window_seconds, dag.ttl_seconds)
        quoted = dag.quoted(node)
        result = explicit_direction(
            mentions=node.mentioned_users, at_all=bool(node.metadata.get("at_all")),
            author=quoted.user_id if quoted else quote_author(node.metadata),
            has_ref=bool(node.reply_to_id), quoted_bot=bool(quoted and quoted.is_bot),
            bot=bot_id, text=node.text, names=bot_names,
        )
        if result is None:
            result = RoutingResult(reason="rule_ambient")
            # Recent active dyad continuation check + cross-interruption bot-thread tracking
            past = [n for n in dag.get_recent_nodes(21) if n.msg_id != node.msg_id and n.timestamp <= node.timestamp][
                -20:
            ]
            for prev in reversed(past):
                gap = node.timestamp - prev.timestamp
                if gap > self.recipient_lifetime:
                    break
                if prev.user_id == node.user_id:
                    if self._switched_to_other(dag, prev, node.user_id, bot_id):
                        break
                    continue
                if gap <= self.recipient_gap:
                    if not (prev.is_bot or (bool(bot_id) and prev.user_id == bot_id)):
                        result = RoutingResult(
                            addressee_ids=(prev.user_id,), addressee_confidence=0.55, reason="rule_recent_peer_exchange",
                        )
                    break
            if (
                not node.reply_to_id
                and (bot_node := self._find_ongoing_bot_thread(dag, node, past, bot_id)) is not None
            ):
                result = RoutingResult(
                    addressee_ids=(bot_id or bot_node.user_id,), addressee_confidence=0.68,
                    bot_is_addressee=True, ongoing_bot_thread=True, reason="rule_recent_bot_exchange",
                )

        topic_id, topic_conf = "", 0.0
        trace = {"source": "none", "candidates": [], "hint": "", "stage": "rules", **result.trace}
        if node.metadata.get("at_all"):
            trace["at_all"] = True
        if node.reply_to_id:
            trace["quote"] = (
                "missing" if quoted is None else "platform" if quoted.msg_id != node.reply_to_id else "node"
            )
        if quoted is not None and (
            not usable(quoted) or node.timestamp - quoted.timestamp > min(self.topic_window_seconds, dag.ttl_seconds)
        ):
            trace["quote"] = "outside_window"
            quoted = None
        if quoted is not None:
            topic_id, topic_conf = (quoted.topic_id, 0.95) if quoted.topic_id else (quoted.msg_id, 0.90)
            trace.update(source="quote", parent=quoted.msg_id)
            if not quoted.topic_id:
                dag.assign_topic(dag.nodes[quoted.msg_id], topic_id)
            dag.assign_topic(node, topic_id)
            candidates = self._build_candidates(dag, node)
        else:
            candidates = self._build_candidates(dag, node)
            node_toks = _lexical_tokens(node.text)
            best_tid, best_score, runner = "", 0.0, 0.0
            for cand in candidates:
                ctoks = _lexical_tokens(cand["summary"] + " " + " ".join(cand["recent_messages"]))
                if node_toks and ctoks:
                    shared = (node_toks & ctoks) - _PARTICLES
                    score = len(shared) / min(len(node_toks), len(ctoks))
                    # Two weak fragments from different messages can appear to be one match.
                    if (
                        0.45 <= score < 0.65
                        and len(shared) >= 2
                        and not any(
                            len(shared & _lexical_tokens(line)) >= 2
                            for line in (cand["summary"], *cand["recent_messages"])
                        )
                    ):
                        continue
                    # Common acknowledgements and a single two-character coincidence are not a topic.
                    if not shared or _FILLER_RE.fullmatch(node.text.strip()) or ending(node.text):
                        continue
                    if len(shared) == 1 and len(next(iter(shared))) < 4:
                        continue
                    if score > best_score:
                        runner = best_score
                        best_tid, best_score = cand["id"], score
                    else:
                        runner = max(runner, score)
            if (
                best_score - runner < 0.1
                or node.reply_to_id
                or not usable(node)
                or node.metadata.get("multi_speaker_ambient")
            ):
                best_tid, best_score = "", 0.0
            if 0.45 <= best_score < 0.65 and len(node_toks) >= 2:
                # An exact, unique phrase in a single turn can contain two strong tokens.
                # Keep the evidence local to one message and exclude filler bigrams.
                target = next(c for c in candidates if c["id"] == best_tid)
                strong = text_keys(node.text)
                phrases = {
                    node.text[i : i + 4].casefold()
                    for i in range(len(node.text[:384]) - 3)
                    if node.text[i : i + 2].casefold() in strong and node.text[i + 2 : i + 4].casefold() in strong
                }
                if any(
                    p in line.casefold() for p in phrases for line in [target["summary"], *target["recent_messages"]]
                ):
                    best_score = 0.65
            continuation, ref, score = (
                dag.threads.continuity(node, bot_id) if self.enabled and not trace.get("at_all") else ("", "", 0.0)
            )
            if continuation and (not best_tid or best_tid == continuation or best_score < 0.45):
                topic_id, topic_conf = continuation, score
                trace.update(source="continuation", parent=ref)
            elif best_score >= 0.65:
                topic_id, topic_conf = best_tid, round(min(0.82, best_score), 3)
                trace.update(source="lexical")
            else:
                if not _FILLER_RE.match(node.text.strip()):
                    topic_id, topic_conf = node.msg_id, 0.50
                    trace.update(source="new")
                if best_score >= 0.45 and not node.reply_to_id and not ending(node.text):
                    trace.update(hint=best_tid, hint_score=round(best_score, 4), stage="lexical_hint")
        trace["candidates"] = [str(c["id"]) for c in candidates]

        result.topic_id, result.topic_confidence, result.trace = topic_id, topic_conf, trace
        skip_ids = {node.msg_id, *(exclude_msg_ids or ())}
        # Limit allocations in a busy room. Keep the segment actually quoted, not its siblings.
        history = []
        for n in reversed(dag.get_recent_nodes(0)):
            if node.timestamp - n.timestamp > dag.threads.lifetime:
                break
            if n.msg_id in skip_ids or node.timestamp < n.timestamp or not usable(n):
                continue
            row = history_row(n)
            if quoted and n.msg_id == quoted.msg_id and n.msg_id != node.reply_to_id:
                row["text"] = str(
                    node.metadata.get("reply_text") or node.metadata.get("reply_to_text") or quoted.text or ""
                )[:300]
                if not row["text"]:
                    continue
            history.append(row)
            if len(history) >= self.history_messages:
                break
        history.reverse()
        return result, candidates, history

    @staticmethod
    def _switched_to_other(dag: ConversationDAG, cur: ConversationNode, user_id: str, bot_id: str) -> bool:
        if switched(cur, user_id, bot_id):
            return True
        other_at = any(u and u != bot_id and u != user_id for u in cur.mentioned_users)
        if other_at and (not bot_id or bot_id not in cur.mentioned_users):
            return True
        cq = dag.quoted(cur)
        c_rep = quote_author(cur.metadata)
        return (cq is not None and not cq.is_bot and cq.user_id not in {bot_id, user_id}) or (
            bool(c_rep) and c_rep not in {bot_id, user_id}
        )

    def _find_ongoing_bot_thread(
        self, dag: ConversationDAG, node: ConversationNode, past: list[ConversationNode], bot_id: str
    ) -> ConversationNode | None:
        if node.is_bot or (bool(bot_id) and node.user_id == bot_id):
            return None
        bystanders = 0
        for idx in range(len(past) - 1, -1, -1):
            cur = past[idx]
            if node.timestamp - cur.timestamp > self.ongoing_thread_window:
                break
            if cur.is_bot or (bool(bot_id) and cur.user_id == bot_id):
                if not usable(cur):
                    continue
                prior = dag.threads.active(cur.topic_id, node.timestamp)
                if prior and prior.closed and prior.owner == node.user_id:
                    break
                replied = dag.quoted(cur)
                if replied is not None and replied.user_id == node.user_id:
                    return cur
                if replied is None and not cur.reply_to_id and idx > 0:
                    before = past[idx - 1]
                    if before.user_id == node.user_id and 0.0 <= cur.timestamp - before.timestamp <= 60.0:
                        return cur
                bystanders += 1
            elif cur.user_id == node.user_id:
                if ending(cur.text) or self._switched_to_other(dag, cur, node.user_id, bot_id):
                    break
            else:
                bystanders += 1
            if bystanders > 6:
                break
        return None

    def _build_candidates(self, dag: ConversationDAG, node: ConversationNode) -> list[dict[str, Any]]:
        return dag.threads.candidates(node, self.topic_window_seconds)

    async def attribute_out_of_lock(
        self,
        *,
        base: RoutingResult,
        text: str,
        author_id: str,
        bot_id: str,
        candidates: list[dict[str, Any]],
        history: list[dict[str, Any]],
        backend: str,
        llm: LLMGateway,
        rerank_provider: str = "",
        chat_provider: str = "",
        umo: str = "", recipients=None, busy=None,
    ) -> RoutingResult:
        """Switchable out-of-lock Rerank or LLM discussion & recipient attribution."""
        if self.enabled and recipients is not None and backend == "rerank":
            return await recipient_route.resolve(self, base, recipients, text, candidates, llm, rerank_provider, chat_provider, umo, busy)
        if (
            not self.enabled
            or not text.strip()
            or base.topic_confidence >= RERANK_HIGH_RULE_CONFIDENCE
            or base.trace.get("quote")
            or base.trace.get("at_all")
            or ending(text)
        ):
            return base
        mode = (backend or "rerank").strip().lower()
        if mode == "rerank":
            return await self._attribute_rerank(base, text, candidates, llm, rerank_provider, umo=umo)
        if mode == "llm":
            return await self._attribute_llm(
                base, text, author_id, bot_id, candidates, history, llm, chat_provider, umo=umo
            )
        return base

    async def _attribute_rerank(
        self,
        base: RoutingResult,
        text: str,
        candidates: list[dict[str, Any]],
        llm: LLMGateway,
        provider_id: str,
        *,
        umo: str = "", recipients=None,
    ) -> RoutingResult:
        extra = recipient_route.rank_documents(recipients)
        if len(candidates) < 2 and not extra:
            base.trace["stage"] = "few_candidates"
            return base
        docs = [
            json.dumps({"discussion": c["summary"], "recent": c["recent_messages"]}, ensure_ascii=False)
            for c in candidates
        ]
        docs.extend(doc for _, doc in extra)
        query = f"判断当前消息是否延续候选中的同一具体事项；相同参与者不代表同一讨论。当前消息：{text[:800]}"
        try:
            rank = getattr(llm, "rerank_topic", None)
            kwargs = dict(top_n=len(docs), provider_id=provider_id, timeout=self.rerank_timeout, umo=umo)
            if callable(rank):
                rows = await rank(query, docs, topic_text=text[:800], **kwargs)
            else:
                rows = await llm.rerank(query, docs, **kwargs)
        except Exception as exc:
            base.trace["stage"] = "rerank_error"
            logger.debug("Rerank attribution unavailable (%s); keeping rule routing.", exc)
            return base
        if extra:
            rows = recipient_route.split_scores(recipients, rows, len(candidates), extra)
        scored: list[tuple[float, str]] = []
        seen: set[int] = set()
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            idx, score = row.get("index"), row.get("relevance_score", row.get("score"))
            if (
                type(idx) is int
                and idx not in seen
                and 0 <= idx < len(candidates)
                and type(score) in (int, float)
                and 0 <= score <= 1
            ):
                seen.add(idx)
                scored.append((float(score), str(candidates[idx]["id"])))
        scored.sort(reverse=True)
        if len(scored) < 2:
            base.trace["stage"] = "rerank_rejected"
            return base
        top_score, top_tid = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        base.trace.update(first=round(top_score, 5), second=round(second, 5), winner=top_tid)
        if top_score >= self.rerank_threshold and (top_score - second) >= self.rerank_margin:
            return RoutingResult(
                topic_id=top_tid,
                topic_confidence=top_score,
                addressee_ids=base.addressee_ids,
                addressee_confidence=base.addressee_confidence,
                bot_is_addressee=base.bot_is_addressee,
                explicit_mention=base.explicit_mention,
                vocative_mention=base.vocative_mention,
                explicit_reply_to_bot=base.explicit_reply_to_bot,
                ongoing_bot_thread=base.ongoing_bot_thread,
                backend_used="rerank",
                reason="rerank_matched",
                trace={**base.trace, "stage": "accepted", "source": "rerank", "hint": ""},
            )
        if (
            0.50 <= top_score < self.rerank_threshold
            and second <= 0.10
            and top_score - second >= 0.50
            and base.topic_confidence < 0.65
            and not ending(text)
            and not base.explicit_reply_to_bot
            and not base.trace.get("quote")
            and not (base.addressee_confidence >= 0.85 and not base.bot_is_addressee)
        ):
            base.trace.update(hint=top_tid, hint_score=round(top_score, 5), stage="rerank_hint")
        else:
            base.trace.update(stage="low_score" if top_score < self.rerank_threshold else "ambiguous")
        return base

    async def _attribute_llm(
        self,
        base: RoutingResult,
        text: str,
        author_id: str,
        bot_id: str,
        candidates: list[dict[str, Any]],
        history: list[dict[str, Any]],
        llm: LLMGateway,
        provider_id: str,
        *,
        umo: str = "",
    ) -> RoutingResult:
        if not history:
            return base
        eligible = sorted({str(r["user_id"]) for r in history if str(r["user_id"]) != author_id})
        payload = json.dumps(
            {
                "speaker_id": author_id,
                "message": text[:1600],
                "eligible_recipients": eligible,
                "history": [
                    {
                        k: v
                        for k, v in h.items()
                        if k in ("id", "user_id", "sender_name", "is_bot", "text", "mentions", "quote_id")
                    }
                    for h in history[-12:]
                ],
                "discussions": candidates,
            },
            ensure_ascii=False,
        )
        try:
            raw = await llm.chat(
                payload, system=DISCUSSION_LLM_SYSTEM_PROMPT, provider_id=provider_id, timeout=self.llm_timeout, umo=umo
            )
            parsed = json.loads(unwrap_fenced_json(raw))
            if not isinstance(parsed, dict):
                return base
            offered = {c["id"] for c in candidates}
            topic = str(parsed.get("topic") or "UNKNOWN")
            t_conf = float(parsed.get("topic_confidence", 0.0))
            r_status = str(parsed.get("recipient_status") or "UNKNOWN")
            r_conf = float(parsed.get("recipient_confidence", 0.0))
            recs = parsed.get("recipients")
            if (
                topic not in (offered | {"NONE", "UNKNOWN"})
                or r_status not in {"MATCH", "NONE", "UNKNOWN"}
                or not isinstance(recs, list)
                or not (0.0 <= t_conf <= 1.0 and 0.0 <= r_conf <= 1.0)
                or any(not isinstance(u, str) or u not in eligible for u in recs)
            ):
                return base
            thr = self.rerank_threshold
            new_topic = topic if topic in offered and t_conf >= thr else base.topic_id
            new_t_conf = t_conf if topic in offered and t_conf >= thr else base.topic_confidence
            explicit_recipient = (
                base.explicit_mention
                or base.explicit_reply_to_bot
                or base.vocative_mention
                or (base.reason in {"rule_explicit_mention", "rule_explicit_quote", "rule_bot_vocative"})
            )
            if not explicit_recipient and r_status == "MATCH" and recs and r_conf >= thr:
                new_addrs = tuple(dict.fromkeys(recs))
                new_r_conf = r_conf
            else:
                new_addrs = base.addressee_ids
                new_r_conf = base.addressee_confidence
            bot_targeted = (
                base.explicit_mention
                or base.vocative_mention
                or base.explicit_reply_to_bot
                or (bool(bot_id) and bot_id in new_addrs)
            )
            return RoutingResult(
                topic_id=new_topic,
                topic_confidence=new_t_conf,
                addressee_ids=new_addrs,
                addressee_confidence=new_r_conf,
                bot_is_addressee=bot_targeted,
                explicit_mention=base.explicit_mention,
                vocative_mention=base.vocative_mention,
                explicit_reply_to_bot=base.explicit_reply_to_bot,
                ongoing_bot_thread=base.ongoing_bot_thread and new_addrs == (bot_id,),
                backend_used="llm",
                reason="llm_attributed",
                trace={
                    **base.trace,
                    "stage": "llm",
                    "source": "llm" if new_topic != base.topic_id else base.trace.get("source", "rules"),
                    "hint": "" if new_topic != base.topic_id else base.trace.get("hint", ""),
                },
            )
        except Exception as exc:
            logger.debug("LLM attribution unavailable/invalid (%s); keeping rule routing.", exc)
            return base
