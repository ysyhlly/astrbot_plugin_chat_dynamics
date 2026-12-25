"""Per-session, bounded graph. Keep transport IDs intact for platform replies and feedback."""

from __future__ import annotations

import math
import time
from typing import Any

from ..defaults import DEFAULT_DAG_MAX_NODES, DEFAULT_DAG_TTL_SECONDS
from ..models import ConversationNode, TopicRecord
from .graph_identity import ReceiptIndex, quote_author
from .topic_state import ThreadBook

_EDGE_KINDS = frozenset({"reply", "mention", "inferred_reply"})


class _DispatchReceipts(ReceiptIndex):
    """A combined bot node can have a different earliest possible time for each platform bubble."""

    def resolve(self, dag: Any, raw: str, now: float, sender: str = "") -> ConversationNode | None:
        node = super().resolve(dag, raw, now, sender)
        if node is not None and node.is_bot and now < node.metadata.get("_receipt_starts", {}).get(raw, node.timestamp):
            return None
        return node


class ConversationDAG:
    """Deterministic, cycle-safe per-UMO conversation graph with reply & topic links."""

    def __init__(
        self,
        umo: str,
        *,
        max_nodes: int = DEFAULT_DAG_MAX_NODES,
        ttl_seconds: float = DEFAULT_DAG_TTL_SECONDS,
    ) -> None:
        self.umo = umo
        self.max_nodes = max(16, int(max_nodes))
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.nodes: dict[str, ConversationNode] = {}
        self.chronological_ids: list[str] = []
        self._order_dirty = False
        self._waiting_children: dict[str, set[str]] = {}
        self.topics: dict[str, TopicRecord] = {}
        self.receipts = _DispatchReceipts()
        self.threads = ThreadBook(self)
        self._last_prune = 0.0

    def quoted(self, node: ConversationNode) -> ConversationNode | None:
        return self.receipts.resolve(self, node.reply_to_id, node.timestamp, quote_author(node.metadata))

    def connect_quote(self, node: ConversationNode) -> bool:
        if not node.reply_to_id:
            return False
        parent = self.quoted(node)
        if parent is None:
            if node.reply_to_id not in self.nodes and node.reply_to_id not in self.receipts.aliases:
                self._waiting_children.setdefault(node.reply_to_id, set()).add(node.msg_id)
            return False
        if node.timestamp - parent.timestamp > min(self.ttl_seconds, self.threads.lifetime):
            return False
        if not self._link_parent(node.msg_id, parent.msg_id, kind="reply"):
            return False
        self._adopt_thread(node.msg_id, parent.thread_id)
        node.metadata["resolved_parent_id"] = parent.msg_id
        return True

    def _rebuild(self, topic: TopicRecord) -> None:
        members = sorted(
            (
                self.nodes[mid]
                for mid in topic.message_ids
                if mid in self.nodes and self.nodes[mid].topic_id == topic.topic_id
            ),
            key=lambda n: n.timestamp,
        )
        if not members:
            self.topics.pop(topic.topic_id, None)
            return
        topic.message_ids = [n.msg_id for n in members]
        topic.participants = {n.user_id for n in members}
        topic.created_at, topic.updated_at = members[0].timestamp, members[-1].timestamp
        topic.label = members[0].text.strip()[:48] or topic.topic_id

    def add_message(
        self,
        *,
        msg_id: str,
        user_id: str,
        sender_name: str,
        text: str,
        timestamp: float | None = None,
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        is_bot: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> ConversationNode:
        if msg_id in self.nodes:
            return self.nodes[msg_id]
        ts = time.time() if timestamp is None else float(timestamp)
        node = ConversationNode(
            msg_id=msg_id,
            user_id=user_id,
            sender_name=sender_name,
            text=text,
            timestamp=ts,
            reply_to_id=reply_to_id or "",
            mentioned_users=list(mentioned_users or ()),
            thread_id=msg_id,
            is_bot=is_bot,
            metadata=dict(metadata or {}),
        )
        self.nodes[msg_id] = node
        if self.chronological_ids:
            last = self.nodes.get(self.chronological_ids[-1])
            if last is not None and ts < last.timestamp:
                self._order_dirty = True
        self.chronological_ids.append(msg_id)

        self.connect_quote(node)
        for waiting_id in self._waiting_children.pop(msg_id, set()):
            if child := self.nodes.get(waiting_id):
                self.connect_quote(child)
        if len(self.nodes) > self.max_nodes or ts - self._last_prune > min(60.0, self.ttl_seconds):
            self.prune(now=ts)
        return node

    def _link_parent(self, child_id: str, parent_id: str, *, kind: str) -> bool:
        if kind not in _EDGE_KINDS or child_id == parent_id:
            return False
        child, parent = self.nodes.get(child_id), self.nodes.get(parent_id)
        if child is None or parent is None:
            return False
        if child.edge_kinds.get(parent_id) == "reply" and kind != "reply":
            return False
        # Cycle check: parent must not be reachable downward from child.
        stack, visited = [child_id], set()
        while stack:
            curr = stack.pop()
            if curr == parent_id:
                return False
            if curr in visited:
                continue
            visited.add(curr)
            if (curr_node := self.nodes.get(curr)) is not None:
                stack.extend(curr_node.child_ids - visited)
        child.parent_ids.add(parent_id)
        parent.child_ids.add(child_id)
        child.edge_kinds[parent_id] = kind
        return True

    def _adopt_thread(self, node_id: str, thread_id: str) -> None:
        start = self.nodes.get(node_id)
        if start is None or not thread_id or start.thread_id == thread_id:
            return
        stack, visited = [node_id], set()
        while stack:
            curr_id = stack.pop()
            if curr_id in visited:
                continue
            visited.add(curr_id)
            curr = self.nodes.get(curr_id)
            if curr is None:
                continue
            curr.thread_id = thread_id
            for cid in sorted(curr.child_ids):
                c_node = self.nodes.get(cid)
                if c_node is not None and c_node.edge_kinds.get(curr_id) in {"reply", "inferred_reply"}:
                    stack.append(cid)

    def link_inferred_reply(self, child_id: str, parent_id: str, *, confidence: float) -> bool:
        child, parent = self.nodes.get(child_id), self.nodes.get(parent_id)
        if child is None or parent is None or child_id == parent_id:
            return False
        if child.reply_to_id or any(k in ("reply", "inferred_reply") for k in child.edge_kinds.values()):
            return False
        if child.timestamp < parent.timestamp - 0.05:
            return False
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            return False
        if not self._link_parent(child_id, parent_id, kind="inferred_reply"):
            return False
        child.metadata["inferred_parent_id"] = parent_id
        child.metadata["inferred_confidence"] = float(confidence)
        self._adopt_thread(child_id, parent.thread_id)
        return True

    def assign_topic(self, node: ConversationNode, topic_id: str) -> TopicRecord:
        tid = topic_id or node.msg_id
        old_id = node.topic_id
        if old_id and old_id != tid:
            if (prior_state := self.threads.entries.get(old_id)) and prior_state.latest == node.msg_id:
                self.threads.entries.pop(old_id, None)
            node.topic_id = ""
            if prior := self.topics.get(old_id):
                self._rebuild(prior)
        topic = self.topics.get(tid)
        if topic is None:
            topic = TopicRecord(
                topic_id=tid,
                label=node.text.strip()[:48] or tid,
                created_at=node.timestamp,
                updated_at=node.timestamp,
            )
            self.topics[tid] = topic
        if node.msg_id not in topic.message_ids:
            topic.message_ids.append(node.msg_id)
        topic.participants.add(node.user_id)
        topic.updated_at = max(topic.updated_at, node.timestamp)
        node.topic_id = tid
        if node.timestamp < topic.created_at:
            self._rebuild(topic)
        return topic

    def get_recent_nodes(self, limit: int = 20) -> list[ConversationNode]:
        if self._order_dirty:
            self.chronological_ids.sort(key=lambda mid: self.nodes[mid].timestamp if mid in self.nodes else 0.0)
            self._order_dirty = False
        ids = self.chronological_ids if limit <= 0 else self.chronological_ids[-limit:]
        return [self.nodes[mid] for mid in ids if mid in self.nodes]

    def last_bot_node(self) -> ConversationNode | None:
        for node in reversed(self.get_recent_nodes(50)):
            if node.is_bot:
                return node
        return None

    def prune(self, *, now: float | None = None) -> int:
        cur = time.time() if now is None else float(now)
        self._last_prune = max(cur, self._last_prune)
        cutoff = cur - self.ttl_seconds
        ordered = self.get_recent_nodes(0)
        keep_ids = {n.msg_id for n in ordered[-self.max_nodes :] if n.timestamp >= cutoff}
        drop_ids = [mid for mid in list(self.nodes) if mid not in keep_ids]
        for mid in drop_ids:
            node = self.nodes.pop(mid, None)
            if node is None:
                continue
            self.receipts.discard(node)
            for pid in node.parent_ids:
                if (p := self.nodes.get(pid)) is not None:
                    p.child_ids.discard(mid)
            for cid in node.child_ids:
                if (c := self.nodes.get(cid)) is not None:
                    c.parent_ids.discard(mid)
                    c.edge_kinds.pop(mid, None)
                    if c.metadata.get("resolved_parent_id") == mid:
                        c.metadata.pop("resolved_parent_id", None)
                    if c.metadata.get("inferred_parent_id") == mid:
                        c.metadata.pop("inferred_parent_id", None)
                        c.metadata.pop("inferred_confidence", None)
        if drop_ids:
            self.chronological_ids = [mid for mid in self.chronological_ids if mid in self.nodes]
            for topic in list(self.topics.values()):
                if any(mid not in self.nodes for mid in topic.message_ids):
                    self._rebuild(topic)
            for pid, children in list(self._waiting_children.items()):
                alive = {c for c in children if c in self.nodes}
                if alive:
                    self._waiting_children[pid] = alive
                else:
                    self._waiting_children.pop(pid, None)
        self.threads.prune(cur)
        return len(drop_ids)
