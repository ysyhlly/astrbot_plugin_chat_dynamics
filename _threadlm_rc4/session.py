"""Bounded streaming inference and the read-only AstrBot node adapter."""

from collections import deque

from .encoding import Message
from .model import QuoteAnchor, ThreadLM, _older_quote, _recent, _with_shortlist
from .relations import DURATIONS, InteractionHistory


class Session:
    """One room + account + persona per session. Feed in arrival order, timestamps in seconds."""

    def __init__(self, scope, *, model=None, aliases=None):
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError("会话必须有唯一 scope")
        self.scope = scope.strip()
        self.model = model or ThreadLM()
        self.history = deque(maxlen=self.model.window)
        self._relations = InteractionHistory(self.model.relations) if self.model.relations in DURATIONS else None
        self._archive = (
            deque(maxlen=self.model.quote_window - self.model.window)
            if self.model.quote_window > self.model.window
            else None
        )
        self.aliases = aliases or {}
        self.watermark = None
        self.channel = None

    def clear(self):
        self.history.clear()
        if self._relations is not None:
            self._relations.clear()
        if self._archive is not None:
            self._archive.clear()
        self.watermark = None
        self.channel = None

    def graph(self, *, now=None):
        """Bounded, ID-only DAG of committed turns. Edges point from a response to a prior turn."""
        import math

        if now is None:
            now = self.watermark
        if now is not None and (
            type(now) not in (int, float)
            or not math.isfinite(now)
            or (self.watermark is not None and now < self.watermark)
        ):
            raise ValueError("图快照时间无效或早于最近一条消息")
        turns = [
            p
            for p in self.history
            if now is None or (p.msg.stamp is not None and 0 <= now - p.msg.stamp <= self.model.ttl)
        ]
        seen = set()

        def topic(p):
            if p.recovered and not p.recovered.user:
                return None
            return p.recovered.topic if p.recovered and p.recovered.topic else p.tid

        observed_topics = {topic(t) for t in turns if t.known_topic or (t.recovered and t.recovered.topic)}
        observed_topics.discard(None)
        topics = {}
        nodes = []
        edges = []
        for p in turns:
            m = p.msg
            readout = p.recovered
            tid = topic(p)
            parent = readout.parent if readout else p.parent
            nodes.append(
                dict(
                    msg_id=m.mid,
                    sender_id=m.uid,
                    addressee_ids=([readout.user] if readout.user else []) if readout else list(p.to),
                    topic_id=tid if tid in observed_topics else None,
                    reason=readout.reason if readout else p.reason,
                )
            )
            if tid in observed_topics:
                topics.setdefault(tid, []).append(m.mid)
            if parent and parent in seen:
                edges.append(
                    dict(
                        source=m.mid,
                        target=parent,
                        kind="quote"
                        if m.quote
                        else "self"
                        if p.reason == "correction" or (readout and readout.reason == "self_fallback")
                        else "model",
                    )
                )
            seen.add(m.mid)
        return dict(nodes=nodes, edges=edges, topics=topics)

    def feed(self, row, *, commit=True, trace=False, top_k=0):
        m = Message.parse(row)
        if m.scope != self.scope:
            raise ValueError("消息来自其他会话或缺少 scope")
        if self.channel is not None and m.channel != self.channel:
            raise ValueError("账号、群组或角色改变，请使用新的 Session")
        if any(p.msg.mid == m.mid for p in self.history) or (
            self._archive and any(p.msg.mid == m.mid for p in self._archive)
        ):
            raise ValueError("窗口中已有相同 msg_id")
        if self.watermark is not None and (m.stamp is None or m.stamp < self.watermark):
            raise ValueError("流式输入须按时间顺序")
        if m.hidden:
            excluded = self.model._output(
                m, (), "unknown", "excluded", None, "unknown", "", None, "none", "excluded", None
            )
            return _with_shortlist(excluded, top_k, trace)
        prior = _recent(m, self.history, self.model.window, self.model.ttl)
        old = _older_quote(m, self._archive, self.model.ttl, self.model.window)
        result, turn = self.model._turn(m, prior, self.aliases, trace, ranked=top_k, older=old, graph=self._relations)
        result = _with_shortlist(result, top_k, trace)
        if commit:
            if self._relations is not None:
                self._relations.add(turn)
            if self._archive is not None:
                if m.stamp is not None:
                    while self._archive and (
                        self._archive[0].msg.stamp is None or m.stamp - self._archive[0].msg.stamp > self.model.ttl
                    ):
                        self._archive.popleft()
                if len(prior) == self.model.window:
                    self._archive.append(QuoteAnchor.compact(prior[0]))
            self.history.clear()
            self.history.extend(prior)
            self.history.append(turn)
            self.watermark = m.stamp
            self.channel = m.channel
        return result


def predict_dag(dag, current, *, model=None, aliases=None, trace=False, top_k=0, observations=None, embeddings=None):
    """Read only the prefix before a concrete AstrBot ConversationNode. No DAG writes."""
    if not isinstance(dag.umo, str) or ":groupmessage:" not in dag.umo.lower():
        raise ValueError("仅支持群聊 ConversationDAG")
    if getattr(dag, "nodes", {}).get(current.msg_id) is not current:
        raise ValueError("当前节点不属于传入的会话图")
    model = model or ThreadLM()
    prefix = []
    for mid in dag.chronological_ids:
        n = dag.nodes.get(mid)
        if n is None:
            continue
        if n.timestamp > current.timestamp:
            raise ValueError("会话图顺序异常")
        if current.timestamp - n.timestamp <= min(model.ttl, dag.ttl_seconds):
            prefix.append(n)
        if n is current:
            break
    if not prefix or prefix[-1] is not current:
        raise ValueError("未找到当前消息的顺序位置")
    rows = []
    for n in prefix if model.relations in DURATIONS else prefix[-1 - model.quote_window :]:
        row = dict(
            scope=dag.umo,
            msg_id=n.msg_id,
            user_id=n.user_id,
            sender_name=n.sender_name,
            text=n.text,
            timestamp=n.timestamp,
            topic_id=n.topic_id if n is not current else "",
            reply_to_id=n.reply_to_id,
            mentioned_users=list(n.mentioned_users),
            metadata=dict(n.metadata),
        )
        if not Message.parse(row).hidden:
            if observations is not None and n.msg_id in observations:
                row["vision"] = observations[n.msg_id]
            if embeddings is not None and n.msg_id in embeddings:
                row["embedding"] = embeddings[n.msg_id]
        if n.reply_to_id:
            parent = dag.quoted(n)
            if parent is not None:
                anchor = next((r for r in rows if r["msg_id"] == parent.msg_id), None)
                if anchor:
                    row["reply_to_id"] = parent.msg_id
                    if n is current and parent.text != anchor["text"]:
                        # A multi-bubble receipt is not evidence for every bubble.
                        anchor["text"] = parent.text
            else:
                row["reply_to_id"] = "__unresolved__" + n.msg_id
        rows.append(row)
    result = model.predict(rows, aliases=aliases, trace=trace, top_k=top_k)
    result["quoted_id"] = current.reply_to_id or None
    return result
