"""One projection for the console. Never mutate the stored snapshot or replay inputs."""

from __future__ import annotations

import re

_SAFE_CODE = re.compile(r"[a-z][a-z0-9_.:-]{0,63}")
_SNAPSHOT = "decision_id umo msg_id user_id reply_to_id reply_to_sender_id explicit_mention explicit_reply_to_bot mpm labeled_at created_at graph_review_revision"
_HISTORY = "id user_id is_bot reply_to_id topic_id thread_id timestamp"
_DECISION = "should_reply confidence join_probability target_msg_id delay_scale wait_for_completion timestamp"
_ROUTE = "topic_id topic_confidence addressee_confidence bot_is_addressee explicit_mention vocative_mention explicit_reply_to_bot ongoing_bot_thread"
_GRAPH = "version persona_id bot_id at_all first second hint_score topic_id"


def show_messages(scheduler):
    return (getattr(scheduler, "runtime_tuning", None) or {}).get("console_show_message_content") is True


def _pick(obj, fields, codes=""):
    if not isinstance(obj, dict):
        return {}
    result = {k: obj[k] for k in fields.split() if k in obj and isinstance(obj[k], (str, float, int, type(None)))}
    for k in codes.split():
        if k in obj:
            value = obj[k]
            result[k] = value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else ""
    return result


def _ids(seq):
    return [v for v in seq if isinstance(v, (int, str))] if isinstance(seq, (tuple, list)) else []


def _route(raw):
    if not isinstance(raw, dict):
        return {}
    result = _pick(raw, _ROUTE, "reason backend_used")
    if "addressee_ids" in raw:
        result["addressee_ids"] = _ids(raw["addressee_ids"])
    return result


def decision(raw):
    if not isinstance(raw, dict):
        return {}
    result = _pick(raw, _DECISION, "action state length reason backend")
    if "routing" in raw:
        result["routing"] = _route(raw["routing"])
    graph = raw.get("graph")
    if isinstance(graph, dict):
        result["graph"] = _pick(graph, _GRAPH, "source stage quote")
        result["graph"]["candidates"] = _ids(graph.get("candidates"))
    return result


def project(snapshot, visible):
    if snapshot is None:
        return None
    if visible:
        return {**snapshot, "content_hidden": False}
    out = _pick(snapshot, _SNAPSHOT, "label action vibe_mode")
    history = snapshot.get("history_window")
    out.update(
        content_hidden=True, sender_name="", reply_to_sender_name="", trigger_text="[正文已隐藏]",
        reply_to_text="", label_note="", plugin_decision_blocks={},
        decision_json=decision(snapshot.get("decision_json")), mentioned_ids=_ids(snapshot.get("mentioned_ids")),
        history_window=[{**_pick(h, _HISTORY), "text": "[正文已隐藏]", "sender_name": ""}
                        for h in (history if isinstance(history, list) else []) if isinstance(h, dict)],
    )
    if "graph_review" in snapshot:
        out["graph_review"] = _pick(snapshot["graph_review"], "expected_ref revision reviewed_at", "topic recipient") or None
    return out


def replay_side(side):
    # Only the supplied pacing sample is rendered in the timeline. Model-generated
    # goals, plugin extras and arbitrary historical trace values are not public.
    return {**side, "decision": decision(side.get("decision")), "routing": _route(side.get("routing"))}


def export_full(host, body):
    if not isinstance(body, dict) or not show_messages(host.scheduler) or body.get("include_content") is not True:
        raise ValueError("请先开启控制台显示消息正文并单独确认本次原文导出。")
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo.strip() or body.get("confirmed_umo") != umo:
        raise ValueError("请选择并确认一个会话。")
    from .decision_replay import export_decision_snapshots

    result = export_decision_snapshots(host.scheduler, umo=umo, action=str(body.get("action") or ""),
                                       label=str(body.get("label") or ""), include_content=True)
    host.record_audit("admin", "core", "export_snapshot_content", {"umo": umo, "count": result["total"]})
    return result
