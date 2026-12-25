"""M2 interest migration: repeated live group topics gently heat World staged interests."""

from __future__ import annotations

import re
from typing import Any

_WS_RE = re.compile(r"\s+")
_MIN_TOPIC_MESSAGES = 3
_TOPIC_WINDOW_SECONDS = 3600.0
_MAX_GROUPS = 4
_MAX_TOPICS_PER_GROUP = 3


def _clean_topic(label: str) -> str:
    text = _WS_RE.sub(" ", str(label or "")).strip()
    text = text.strip("。.!！?？,，;；:：~～\"'“”")
    if (len(text) > 20 or re.search(r"[\[\]{}@<>:/%]|[0-9]{5,}|(?:图片|表情包|转发消息|聊天记录)", text)
            or re.search(r"你们|我们|群主|男的女的|这不我吗|哈哈|怎么|什么|谁|[嘛啊吗吧呀呢]$", text)):
        return ""
    return text


def active_group_topics(scheduler: Any, umo: str, *, now: float) -> list[dict[str, Any]]:
    sess = getattr(scheduler, "_sessions", {}).get(umo)
    dag = getattr(sess, "dag", None) if sess is not None else None
    topics = getattr(dag, "topics", None) or {}
    out: list[dict[str, Any]] = []
    for topic in topics.values():
        updated = float(getattr(topic, "updated_at", 0.0) or 0.0)
        if now - updated > _TOPIC_WINDOW_SECONDS:
            continue
        msg_count = len(getattr(topic, "message_ids", []) or [])
        if msg_count < _MIN_TOPIC_MESSAGES:
            continue
        label = _clean_topic(getattr(topic, "label", ""))
        if len(label) < 2:
            continue
        out.append({"label": label, "message_count": msg_count, "updated_at": updated})
    out.sort(key=lambda x: (-x["message_count"], -x["updated_at"]))
    return out[:_MAX_TOPICS_PER_GROUP]


async def migrate_group_interests(service: Any, persona_id: str, groups: list[dict[str, Any]], *, now: float) -> int:
    """Only an eligible group's *repeated* current topic heats a staged interest (best-effort)."""
    seen = getattr(service, "_interest_seen", None)
    if not isinstance(seen, dict):
        return 0
    reinforced = 0
    for group in groups[:_MAX_GROUPS]:
        umo = str(group.get("umo") or "")
        for topic in active_group_topics(service.scheduler, umo, now=now):
            key = (persona_id, umo, topic["label"])
            if float(seen.get(key, 0.0)) >= float(topic["updated_at"]):
                continue
            res = await service._call("POST", "/api/dynamics/world/horizons/interests", body={
                "persona_id": persona_id, "topic": topic["label"],
                "summary": f"群聊里反复出现的闲谈（{topic['message_count']} 条消息）",
                "heat_score": 1.0, "origin_umo": umo,
            })
            if isinstance(res, dict) and res.get("ok"):
                seen[key] = float(topic["updated_at"])
                reinforced += 1
    if reinforced:
        await service._adjust_state(persona_id, {"curiosity": min(6.0, 2.0 * reinforced)}, now)
    if len(seen) > 1000:
        for k in list(seen)[: len(seen) - 500]:
            seen.pop(k, None)
    return reinforced
