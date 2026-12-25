"""Local graph annotations. Deliberately independent from participation labels and raw exports."""

from __future__ import annotations

import json
import math
import re
import time
from collections import Counter
from typing import Any

TOPIC = ("correct", "new", "missed", "wrong", "uncertain")
RECIPIENT = ("correct", "bot", "other", "room", "uncertain")
STAGES = {
    "rules",
    "few_candidates",
    "accepted",
    "rerank_rejected",
    "rerank_error",
    "rerank_hint",
    "lexical_hint",
    "threadlm_hint",
    "topic_join",
    "low_score",
    "ambiguous",
    "llm",
}
SOURCES = {"quote", "continuation", "answer", "rerank", "lexical", "llm", "new", "none"}
QUOTE = {"node", "platform", "missing", "outside_window"}
ACTION = {"reply", "acknowledge", "clarify", "close", "wait", "ignore", "ambient_self_skip"}


def _choice(v: Any, options: Any, fallback: str = "") -> str:
    return v if isinstance(v, str) and v in options else fallback


def _score(v: Any) -> float | None:
    if not isinstance(v, (float, int)) or isinstance(v, bool) or not 0 <= v <= 1 or not math.isfinite(v):
        return None
    return round(v, 4)


def _groups_only(snap: dict[str, Any]) -> bool:
    origin = str(snap.get("umo") or "").casefold()
    return bool(
        re.fullmatch(r"(?:group|[^:\s]+:group(?:message)?):[^:\s]+(?::[^:\s]+)*", origin)
        and not set(origin.split(":")).intersection({"friendmessage", "private", "privatemessage"})
    )


def group_scope(scope: str) -> tuple[str]:
    if not isinstance(scope, str) or not _groups_only({"umo": scope}):
        raise ValueError("请选择一个有效的群聊。")
    return (scope,)


def _item(snap: dict[str, Any]) -> tuple[dict, dict]:
    dec = snap.get("decision_json") or {}
    if not isinstance(dec, dict):
        raise ValueError("快照数据不可用。")
    graph = dec.get("graph") or {}
    route = dec.get("routing") or {}
    if not (
        _groups_only(snap)
        and isinstance(graph, dict)
        and graph.get("version") == 1
        and isinstance(route, dict)
        and route
    ):
        raise ValueError("只支持带有归属证据的新群聊快照。")
    return graph, route


def _features(snap: dict[str, Any], ref: str) -> dict:
    g, r = _item(snap)
    candidates = [str(x) for x in g.get("candidates", [])[:8]]
    choice = str(r.get("topic_id") or "")
    return dict(
        version=1,
        source=_choice(g.get("source"), SOURCES, "none"),
        stage=_choice(g.get("stage"), STAGES, "rules"),
        quote=_choice(g.get("quote"), QUOTE),
        topic_score=_score(r.get("topic_confidence")),
        recipient_score=_score(r.get("addressee_confidence")),
        first=_score(g.get("first")),
        second=_score(g.get("second")),
        hint_score=_score(g.get("hint_score")),
        has_hint=bool(g.get("hint")),
        to_bot=bool(r.get("bot_is_addressee")),
        ongoing=bool(r.get("ongoing_bot_thread")),
        called=bool(r.get("vocative_mention")),
        explicit_mention=bool(r.get("explicit_mention")),
        explicit_reply=bool(r.get("explicit_reply_to_bot")),
        candidate_count=len(candidates),
        predicted_index=candidates.index(choice) if choice in candidates else -1,
        expected_index=candidates.index(ref) if ref and ref in candidates else -1,
        gold_in_candidates=(ref in candidates) if ref else None,
        same_as_choice=(choice == ref) if ref else None,
        action=_choice(snap.get("action"), ACTION, "unknown"),
    )


def _public(row: Any) -> dict:
    return dict(
        topic=row["topic"],
        recipient=row["recipient"],
        expected_ref=row["expected_ref"],
        reviewed_at=row["reviewed_at"],
        revision=row["revision"],
    )


def review_state(store: Any, snap: dict) -> tuple[dict | None, int]:
    if not _groups_only(snap):
        return None, 0
    row = store.fetchone(
        "SELECT * FROM graph_reviews WHERE decision_id=? AND umo=?", (snap["decision_id"], snap["umo"])
    )
    if not row:
        return None, 0
    return (_public(row) if row["topic"] else None), int(row["revision"])


def read_review(store: Any, snap: dict) -> dict | None:
    return review_state(store, snap)[0]


def save_review(store: Any, body: dict) -> dict:
    did = body.get("decision_id")
    rev = body.get("revision")
    if type(did) is not int or not 0 < did < 2**63 or type(rev) is not int or not 0 <= rev < 2**63 - 1:
        raise ValueError("需要有效快照与审核版本。")
    scope = body.get("umo")
    if not isinstance(scope, str) or not scope:
        raise ValueError("请先选择群聊。")
    if "clear" in body and not isinstance(body["clear"], bool):
        raise ValueError("撤销参数无效。")
    if set(body) - {"decision_id", "umo", "revision", "topic", "recipient", "expected_ref", "clear"}:
        raise ValueError("归属标注不接收自由文本。")
    with store.transaction() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        snap = store.get_decision_snapshot(did)
        if not snap or snap["umo"] != scope:
            raise ValueError("快照已过期或会话不匹配。")
        graph, route = _item(snap)
        row = conn.execute("SELECT * FROM graph_reviews WHERE decision_id=? AND umo=?", (did, scope)).fetchone()
        if rev != (row["revision"] if row else 0):
            raise ValueError("该标注已经变化，请重新打开快照。")
        if body.get("clear") is True:
            if not row or not row["topic"]:
                raise ValueError("本条尚无可撤销的标注。")
            # Keep only a revision tombstone. Old browser tabs cannot overwrite a new review after undo.
            conn.execute(
                """UPDATE graph_reviews SET topic='', recipient='', expected_ref='', features_json='{}',
                            reviewed_at=?,revision=? WHERE decision_id=? AND umo=?""",
                (time.time(), rev + 1, did, scope),
            )
            return {"ok": True, "review": None, "revision": rev + 1}
        topic = _choice(body.get("topic"), TOPIC)
        recipient = _choice(body.get("recipient"), RECIPIENT)
        if not topic or not recipient:
            raise ValueError("请分别核对话题和发言对象。")
        ref = body.get("expected_ref", "")
        if not isinstance(ref, str) or len(ref) > 200:
            raise ValueError("参考话题无效。")
        valid = {str(x) for x in graph.get("candidates", [])[:8]}
        valid.update(str(h.get("topic_id") or "") for h in snap["history_window"] if isinstance(h, dict))
        if ref and (ref not in valid or topic not in ("wrong", "missed") or ref == route.get("topic_id")):
            raise ValueError("参考话题必须是原快照中其他候选或历史话题。")
        f = _features(snap, ref)
        conn.execute(
            """INSERT INTO graph_reviews(decision_id,umo,topic,recipient,expected_ref,features_json,reviewed_at,revision)
          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(decision_id) DO UPDATE SET topic=excluded.topic,
          recipient=excluded.recipient,expected_ref=excluded.expected_ref,features_json=excluded.features_json,
          reviewed_at=excluded.reviewed_at,revision=excluded.revision WHERE graph_reviews.umo=excluded.umo""",
            (did, scope, topic, recipient, ref, store.dumps_json(f), time.time(), rev + 1),
        )
        return {"ok": True, "review": read_review(store, snap), "revision": rev + 1}


def export_reviews(store: Any, scope: str) -> dict:
    # No raw text, account, timestamp, message ID, path, participant or topic ID is exported.
    args = group_scope(scope)
    where = " WHERE umo=? AND topic<>''"
    rows = store.fetchall(
        "SELECT topic,recipient,features_json FROM graph_reviews" + where + " ORDER BY decision_id", args
    )
    counts = Counter()
    values = []
    for row in rows:
        t, u = row["topic"], row["recipient"]
        if t not in TOPIC or u not in RECIPIENT:
            continue
        counts["reviewed"] += 1
        if "uncertain" in (t, u):
            counts["uncertain"] += 1
            continue
        try:
            features = json.loads(row["features_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(features, dict) or features.get("version") != 1:
            continue
        allowed = {"source": SOURCES, "stage": STAGES, "quote": QUOTE, "action": ACTION}
        safe = {k: _choice(features.get(k), v) for k, v in allowed.items()}
        for k in ("first", "second", "topic_score", "recipient_score", "hint_score"):
            safe[k] = _score(features.get(k))
        for k in (
            "has_hint",
            "to_bot",
            "ongoing",
            "called",
            "explicit_mention",
            "explicit_reply",
            "gold_in_candidates",
            "same_as_choice",
        ):
            safe[k] = features.get(k) if type(features.get(k)) is bool else None
        for k in ("candidate_count", "predicted_index", "expected_index"):
            v = features.get(k)
            safe[k] = v if type(v) is int and -1 <= v <= 8 else -1
        counts["topic_" + t] += 1
        counts["recipient_" + u] += 1
        values.append({"topic": t, "recipient": u, "features": safe})
    return {
        "format": "graph-review-v1",
        "source": "human",
        "counts": dict(counts),
        "items": values,
        "total": len(values),
    }


def overview(store: Any, scope: str) -> dict:
    args = group_scope(scope)
    where = " WHERE umo=? AND topic<>''"
    row = store.fetchone(
        "SELECT count(*) AS reviewed,coalesce(sum(topic='uncertain' OR recipient='uncertain'),0) AS uncertain FROM graph_reviews"
        + where,
        args,
    )
    return {"reviewed": int(row["reviewed"]), "uncertain": int(row["uncertain"])}


def bind_graph_review(host: Any) -> None:
    def review(body=None, **_kwargs):
        if not isinstance(body, dict):
            raise ValueError("需要归属审核数据。")
        result = save_review(host.store, body)
        host.record_audit(
            "admin", "core", "graph_review", {"decision_id": body["decision_id"], "cleared": not result["review"]}
        )
        return result

    def stats(query=None, **_kwargs):
        return overview(host.store, str((query or {}).get("umo") or "").strip())

    def export(query=None, **_kwargs):
        return export_reviews(host.store, str((query or {}).get("umo") or "").strip())

    for method, part, fn, label in [
        ("POST", "label", review, "保存群聊话题和接收者人工标注"),
        ("GET", "stats", stats, "本地归属审核计数"),
        ("GET", "export", export, "导出已确认的匿名归属评估特征"),
    ]:
        host.handle.register_api(method, "/api/dynamics/core/graph-review/" + part, fn, summary=label)
