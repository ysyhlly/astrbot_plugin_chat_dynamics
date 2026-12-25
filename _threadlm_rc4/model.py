from __future__ import annotations

import copy
import math

from . import acts, full, recovery
from .context import QuoteAnchor as QuoteAnchor
from .context import Turn, _age, _detailed, _kind, _prediction_prefix, _resolve_calls, _title
from .context import _older_quote as _older_quote
from .context import _recent as _recent
from .context import _with_shortlist as _with_shortlist
from .dialogue import POLICIES, rerank, topic_evidence
from .encoding import Message, address, encode, name_index
from .focus import corroborate
from .language import add_projections, projections
from .network import (
    decode,
    kernel_for,
    load_weights,
    pool_topics,
    project,
    query_features,
    sparse_features,
    suppress_ties,
    validate,
)
from .relations import DURATIONS, MODES, InteractionHistory, confirmed_target


class ThreadLM:
    """Hand-weighted decoder. One instance can serve many independent input windows."""

    def __init__(
        self,
        *,
        weights=None,
        scales=None,
        window=32,
        ttl=900.0,
        backend=None,
        quote_window=None,
        policy="balanced",
        relations="window",
        compatibility="full",
        reranker=None,
        coverage="off",
        no_topic="off",
    ):
        if policy not in POLICIES:
            raise ValueError("policy 应为 balanced、precision、recall、v03 或 legacy")
        if relations not in MODES:
            raise ValueError("relations 应为 off、window、hour 或 day")
        self.relations = relations if policy not in ("v03", "legacy") else "off"
        if compatibility not in acts.MODES:
            raise ValueError("compatibility 应为 off、acts 或 full")
        if reranker is not None and not callable(reranker):
            raise ValueError("reranker 须为本地评分函数")
        self.compatibility = compatibility if policy not in ("v03", "legacy") else "off"
        self.reranker = reranker
        if coverage not in (*recovery.MODES, *full.COVERAGE_MODES):
            raise ValueError("coverage 应为 off、careful、expanded、wide、all、adaptive 或 forced")
        if no_topic not in full.NO_TOPIC_MODES:
            raise ValueError("no_topic 应为 off、root、self 或 previous")
        if coverage == "forced" and no_topic != "off":
            raise ValueError("forced 假设正在回复他人。如需自己开题或接续，请使用 all")
        if (coverage != "off" or no_topic != "off") and (policy != "balanced" or compatibility != "full"):
            raise ValueError("补判仅适用于均衡策略和完整接话判断")
        self.coverage = coverage
        self.no_topic = no_topic
        self.policy = policy
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 128:
            raise ValueError("window 应在 1 到 128 之间")
        if quote_window is None:
            quote_window = window
        if type(quote_window) is not int or not window <= quote_window <= 128:
            raise ValueError("quote_window 不能小于 window，最大为 128")
        self.quote_window = quote_window
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl 须为正的秒数")
        self.window, self.ttl = window, ttl
        self.backend = backend
        self.weights = copy.deepcopy(weights) if weights is not None else load_weights()
        validate(self.weights)
        self.tables = projections(self.weights)
        for k, v in (scales or {}).items():
            if k not in self.weights["scales"] or not isinstance(v, (float, int)) or not 0 <= v <= 3:
                raise ValueError("未知注意力头或倍率不在 0–3 内")
            self.weights["scales"][k] = float(v)
        if backend is not None:
            backend.validate(self.weights)
        self._kernel = kernel_for(self.weights) if backend is None else None
        self._refine = policy != "legacy" and all(any(r.values()) for r in self.weights["readout"].values())

    def predict(self, messages, *, aliases=None, trace=False, top_k=0):
        """Infer the last message. Optional topic_id on previous messages is contextual input."""
        return self.analyze(messages, aliases=aliases, trace=trace, top_k=top_k, _last=True)[-1]

    def analyze(self, messages, *, aliases=None, trace=False, top_k=0, _last=False):
        """Replay in arrival order. Never look at later turns, even at equal timestamps."""
        if not isinstance(messages, (list, tuple)) or not messages:
            raise ValueError("至少需要一条消息")
        parsed = [Message.parse(row) for row in messages]
        preload = None
        if _last:
            last = parsed[-1]
            prefix = _prediction_prefix(parsed, self.window, self.quote_window, self.ttl)
            if self.relations in DURATIONS and last.stamp is not None and not last.hidden:
                preload = InteractionHistory(self.relations)
                preload.prime(parsed[:-1], last, self, aliases)
            parsed = prefix
        seen = set()
        by_scope = {}
        archives = {}
        interactions = {}
        clocks = {}
        results = []
        for pos, m in enumerate(parsed):
            key = (m.scope, m.channel, m.mid)
            if key in seen:
                raise ValueError("同一会话的消息编号重复")
            seen.add(key)
            history = by_scope.setdefault((m.scope, m.channel), [])
            archive = archives.setdefault((m.scope, m.channel), []) if self.quote_window > self.window else None
            active = _recent(m, history, self.window, self.ttl)
            if m.hidden:
                excluded = self._output(
                    m, (), "unknown", "excluded", None, "unknown", "", None, "none", "excluded", None
                )
                results.append(_with_shortlist(excluded, top_k, trace))
                continue
            is_last = pos == len(parsed) - 1
            graph = None
            if self.relations in DURATIONS:
                if key[:2] not in interactions:
                    interactions[key[:2]] = InteractionHistory(self.relations)
                graph = interactions[key[:2]]
                previous = clocks.get(key[:2])
                if previous is not None and (m.stamp is None or m.stamp < previous):
                    raise ValueError("扩展互动记录需要按时间顺序输入")
                clocks[key[:2]] = m.stamp
            context_only = _last and not is_last and bool(m.topic)
            result, turn = self._turn(
                m,
                active,
                aliases or {},
                bool(trace) and (not _last or is_last),
                ranked=top_k if (not _last or is_last) else 0,
                context_only=context_only,
                older=_older_quote(m, archive, self.ttl, self.window),
                graph=preload if is_last and preload is not None else graph,
            )
            if graph is not None:
                graph.add(turn)
            if not is_last and m.topic:
                turn.tid = m.topic
                turn.known_topic = True
                turn.title = m.label or next((p.title for p in active if p.tid == m.topic), turn.title)
                result.update(topic_id=turn.tid, topic_label=turn.title or None, topic_status="provided")
                if "route" in result:
                    result["route"]["topic_id"] = turn.tid
                    if not (m.quote or m.mentions):
                        result["route"]["kind"] = "provided"
            history.append(turn)
            if len(history) > self.window:
                evicted = history.pop(0)
                if archive is not None:
                    archive.append(QuoteAnchor.compact(evicted))
                    if len(archive) > self.quote_window - self.window:
                        del archive[0]
            results.append(_with_shortlist(result, top_k, trace))
        return results

    @staticmethod
    def _output(m, ids, kind, source, tid, status, title, parent, reply_source, reason, trace):
        out = {
            "msg_id": m.mid,
            "sender_id": m.uid,
            "addressee_kind": kind,
            "addressee_ids": list(ids),
            "addressee_source": source,
            "topic_id": tid,
            "topic_status": status,
            "topic_label": title or None,
            "reply_to_id": parent.msg.mid if parent else None,
            "reply_source": reply_source,
            "reply_to_user_id": parent.msg.uid if parent else None,
            "reply_text": parent.msg.text if parent else None,
            "quoted_id": m.quote or None,
            "reason": reason,
        }
        if trace is not None:
            out["trace"] = trace
        return out

    def _turn(self, m, active, aliases, trace, *, context_only=False, ranked=0, older=None, graph=None):
        names = name_index([p.msg for p in active] + [m], aliases)
        ids, source, clean = address(m, names)
        # Share only immutable lexical data from the current, unexpired session.
        # Names, reply targets, elapsed time and topic membership are always fresh.
        q = next((p.enc for p in reversed(active) if p.clean == clean), None)
        if q is None:
            q = encode(clean)
        f = q.flags
        act = acts.classify(m, q) if self.compatibility != "off" else None
        parent = next((p for p in active if p.msg.mid == m.quote), older)
        if parent and m.author and parent.msg.uid != m.author:
            parent = None
        missing = bool(m.quote and not parent)
        unresolved = source == "unresolved_name"
        kind = _kind(ids, m.uid)
        if source == "all" or (not source and "room" in f):
            source = source or "public"
            kind = "room"
        if parent and not source:
            ids, source = (parent.msg.uid,), "quote"
            kind = _kind(ids, m.uid)
        if missing and not source and m.author and older is None and not any(p.msg.mid == m.quote for p in active):
            ids, source = (m.author,), "quote_author"
            kind = _kind(ids, m.uid)
        explicit = bool(ids or kind == "room" or unresolved)
        shift = "shift" in f
        correction = "correction" in f and not m.quote
        if correction and not explicit:
            kind, source, explicit = "self", "correction", True
        tid, status, label = None, "unknown", ""
        reply_source = "quote" if parent else "none"
        reason = "insufficient"
        trace_obj = {"candidates": [], "tokens": {}} if trace else None

        def inherit(p):
            return p.tid, "continued", p.title if isinstance(p, QuoteAnchor) else (p.title or _title(p.enc.raw))

        def new_topic():
            tid = "t:" + m.mid
            used = {p.tid for p in active}
            while tid in used:
                tid = "t:" + tid
            return tid, "new", _title(clean)

        if context_only:
            tid, status, label = m.topic, "provided", m.label or _title(clean)
            reason = "provided"
        elif shift:
            tid, status, label = new_topic()
            reason = "topic_shift"
            if not explicit:
                kind, source = "room", "public"
        elif parent:
            tid, status, label = inherit(parent)
            reason = "quote"
        elif missing:
            reason = "unavailable_quote"
        elif not q.usable or "noise" in f or "close" in f:
            reason = "no_text" if not q.usable else "reaction"
        else:
            active = _resolve_calls(active, names, m)
            visible = list(reversed(active))
            usable = [
                (i, p)
                for i, p in enumerate(visible, 1)
                if p.enc.usable and not ("close" in p.enc.flags or "noise" in p.enc.flags)
            ]
            own = next((p for p in visible if p.msg.uid == m.uid), None)
            if correction:
                own_turns = [p for i, p in usable if p.msg.uid == m.uid]
                if own_turns:
                    parent = own_turns[0]
                    tid, status, label = inherit(parent)
                    reason, reply_source = "correction", "self"
            if not correction and usable and not unresolved:
                candidates, vectors = self._features(m, q, ids, own, usable)
                public = kind == "room"
                adjust = self._refine and not explicit
                if adjust:
                    topic_evidence(q, candidates, vectors, self.weights["scales"])
                    if self.policy != "v03":
                        corroborate(q, candidates, vectors, self.weights["scales"]["words"])
                decoded = decode(
                    self.weights,
                    vectors,
                    candidates,
                    m.uid,
                    mask_reply=public or len(ids) > 1,
                    address=ids,
                    trace=trace,
                    ranked=ranked,
                    kernel=self._kernel,
                )
                if adjust:
                    decoded = rerank(
                        m,
                        q,
                        visible,
                        candidates,
                        vectors,
                        decoded,
                        self.policy,
                        self.weights["scales"],
                        trace,
                        ranked,
                        self.relations,
                        graph,
                    )
                tid, mid, target, picks, audit = decoded
                if trace:
                    trace_obj = _detailed(vectors, candidates, q, audit)
                elif ranked:
                    labels = {p.tid: p.title or None for p in candidates}
                    for t in audit["topic"]:
                        t["label"] = labels[t["id"]]
                    trace_obj = {"tokens": audit}
                ti, ri, _ = picks
                if tid:
                    tid, status, label = inherit(candidates[ti])
                    reason = "topic"
                if mid:
                    parent, reply_source = candidates[ri], "model"
                    reason = "model"
                if not explicit and target:
                    ids, kind, source = (target,), "single", "model"
                    reason = "relationship" if any(v.get("relationship") for v in vectors) else "model"
                if (
                    not explicit
                    and not target
                    and tid
                    and candidates[ti].msg.uid == m.uid
                    and vectors[ti]["continuing"]
                ):
                    ids, source = candidates[ti].to, "continuation"
                    kind = _kind(ids, m.uid)
                    reason = "continuation"
                elif not explicit and not target and tid and candidates[ti].msg.uid == m.uid:
                    kind, source = "self", "continuation"
            if not tid and not correction and not unresolved:
                short = len(q.raw) <= 4
                ambiguous = (
                    "vague" in f
                    or "follow" in f
                    or "echo" in f
                    or (short and "question" not in f)
                    or bool(q.answer and "reply" in f)
                )
                question = "question" in f
                if kind == "room" or (not ambiguous and (question or "new" in f or len(q.raw) >= 5)):
                    tid, status, label = new_topic()
                    reason = "new" if reason == "insufficient" else reason
                    if not explicit and not ids and "second" not in f and "reply" not in f:
                        kind, source = "room", "opening"
        if (
            self._refine
            and act is not None
            and not (explicit or m.quote or context_only or correction or shift)
            and source not in {"continuation", "public", "correction"}
        ):
            decision = acts.choose(
                m,
                q,
                act,
                active,
                self.policy,
                self.compatibility,
                self.weights["scales"],
                ids[0] if len(ids) == 1 else None,
                parent.msg.mid if parent else None,
                tid,
                self.reranker,
            )
            if (
                decision is None
                and not ids
                and parent is None
                and status != "continued"
                and not act.stop
                and not q.flags & acts.PUBLIC
                and q.raw
                and not q.raw.startswith(("“", "「", "『", '"', "转发", "引用"))
            ):
                decision = acts.directed_response(m, q, act, active, self.policy, self.weights["scales"])
            if decision is not None:
                ref = decision.anchor
                if decision.kind == "new":
                    tid, status, label = new_topic()
                elif decision.kind in {"link", "both", "topic"}:
                    tid, status, label = inherit(ref)
                else:
                    tid, status, label = None, "unknown", ""
                ids = (ref.msg.uid,) if decision.kind in {"actor", "both", "link"} else ()
                kind, source = ("single", "model") if ids else ("unknown", "insufficient")
                parent = ref if decision.kind == "link" else None
                reply_source = "model" if parent else "none"
                reason = decision.rationale
                if trace or ranked:
                    trace_obj = acts.diagnostics(trace_obj, decision, act, trace, ranked)
        if unresolved:
            reason = "unresolved_name"
        if status == "unknown" and explicit and reason == "insufficient":
            reason = source or reason
        out = self._output(
            m, ids, kind, source or "insufficient", tid, status, label, parent, reply_source, reason, trace_obj
        )
        # Even a previously unclassified utterance can be pointed to later.
        state = Turn(
            m,
            q,
            tid or ("t:" + m.mid),
            label or _title(clean),
            ids,
            source in ("mention", "vocative", "quote", "quote_author"),
            parent.msg.mid if parent else "",
            clean,
            confirmed_target(m, source, ids, parent.msg.uid if parent else ""),
            act,
            bool(tid),
            reason,
        )
        if (
            self.coverage != "off"
            and self._refine
            and not context_only
            and not explicit
            and not missing
            and not parent
            and not m.topic
            and not m.label
            and all(self.weights["scales"][k] for k in ("recent", "words", "answer", "contact"))
        ):
            level = "expanded" if self.coverage in full.COVERAGE_MODES else self.coverage
            recovery.enrich(state, active, out, level, trace, ranked)
        if not context_only and (self.coverage in full.COVERAGE_MODES or self.no_topic != "off"):
            mode = self.coverage
            if mode == "adaptive" and not (
                self._refine and all(self.weights["scales"][k] for k in ("recent", "words", "answer", "contact"))
            ):
                mode = "all"
            full.complete(state, active, out, mode, self.no_topic, trace, ranked, graph=graph)
        return out, state

    def _features(self, m, q, ids, own, usable):
        candidates, vectors = [], []
        seen_authors, answered = set(), set()
        dyad = len({p.msg.uid for dist, p in usable if dist <= 8 and p.msg.uid != m.uid}) == 1
        contacts = [
            p
            for d, p in usable
            if p.msg.uid != m.uid and p.explicit and m.uid in p.to and _age(m.stamp, p.msg.stamp, d) <= 150 and d <= 12
        ]
        contact_count = len({p.msg.uid for p in contacts})
        common = query_features(q, contact_count)
        for dist, p in usable:
            u = p.msg.uid
            age = _age(m.stamp, p.msg.stamp, dist)
            same = u == m.uid
            direct = u in ids
            inbound = bool(not same and m.uid in p.to and p.explicit and age <= 150 and dist <= 12)
            returns = bool(
                own
                and own.explicit
                and u in own.to
                and u not in seen_authors
                and _age(m.stamp, own.msg.stamp, dist) <= 120
                and dist <= 12
            )
            third = bool(p.to and m.uid not in p.to and not same and p.explicit and u not in p.to)
            continuing = bool(
                own is p
                and dist == 1
                and age <= 32
                and p.explicit
                and p.to
                and not ids
                and "new" not in q.flags
                and "vague" not in q.flags
                and (q.flags & {"second", "follow", "reply"})
            )
            if p.parent:
                answered.add(p.parent)
            vector = sparse_features(
                q,
                p.enc,
                distance=dist,
                age=age,
                to=direct,
                same=same,
                incoming=inbound,
                returns=returns,
                has_target=bool(ids),
                third=third,
                answered=p.msg.mid in answered,
                continuing=continuing,
                was_mine=bool(own and p.parent == own.msg.mid),
                common=common,
                newest=bool(contacts and p is contacts[0]),
                exchanged=bool(own and p.msg.uid in own.to and own.explicit and inbound),
            )
            vector["recent_pair"] = int(dyad and age < 60)
            candidates.append(p)
            vectors.append(vector)
            seen_authors.add(u)
        suppress_ties(vectors, q)
        pool_topics(vectors, q, candidates, self.weights, self._kernel)
        if self.backend is None:
            add_projections(vectors, q, candidates, self.tables)
            project(vectors, self.weights, self._kernel)
        else:
            self.backend.forward(vectors, q, candidates)
        return candidates, vectors
