"""Wake a goal when a new public clue or its own revisit date warrants it."""
from __future__ import annotations

from typing import Any

from ..sdk.agency import connects, growth_flags
from ..sdk.growth import SCHEDULER_RECEIPT, group_id
from . import growth_context as gc
from .agency_context import materials


def priorities(service, pid, mode, now):
    rows = service.store.fetchall(
        "SELECT umo,created_at,json_extract(state_json,'$.priority') priority,"
        "json_extract(state_json,'$.sampled_umo') sampled,json_extract(state_json,'$.parent') parent,"
        "json_extract(state_json,'$.focus') focus,json_extract(state_json,'$.focus_revision') focus_revision FROM autonomy_cycles "
        "WHERE persona_id=? AND mode=? AND trigger='growth' AND created_at>? AND json_valid(state_json) "
        "AND reason NOT IN ('budget_busy','foreground_preempted') ORDER BY created_at DESC",
        (pid, mode, now-30*86400))
    last = {}
    for row in rows:
        if row["focus"]:
            last.setdefault((row["focus"],row["focus_revision"]),row["created_at"])
        last.setdefault(row["umo"], row["created_at"])
    used = any(r["priority"] and r["created_at"] >= now-86400 for r in rows)
    return last, used, [(r["sampled"] or r["umo"], bool(r["priority"])) for r in rows if not r["parent"]]


async def choose(service: Any, pid: str, mode: str, now: float, rooms: dict, base: str) -> dict:
    result = {"scope": base, "priority": False, "wake": "rotation", "focus": "", "clues": []}
    if not growth_flags(service.tuning):
        return result
    last, used, history = priorities(service, pid, mode, now)
    # At most two diversions in every N+2 group opportunities. Time alone has its own rotation.
    # Looking only at the oldest room fails when several rooms would become overdue together.
    recent = [priority for lane, priority in history if lane in rooms or priority][:len(rooms)+1]
    if sum(recent) >= 2:
        used = True
    reply = await service._call("GET", gc.GOALS, params={"persona_id": pid, "view": "attention"},
                                receipt=SCHEDULER_RECEIPT)
    if not (reply and reply.get("ok")):
        return result
    candidates = []
    for row in reply.get("items", [])[:6]:
        lane, pull = row["umo"], row["pull"]
        if (lane and lane not in rooms) or not pull:
            continue
        # Never displace the guaranteed time alone. At most one extra turn in a rolling day.
        if lane != base and (not base or used):
            continue
        valid = await gc.valid_refs(service, pid, lane, row["refs"])
        if valid != set(row["refs"]):
            continue
        prior_review = last.get((row["thread_id"], row["revision"]), 0)
        last_look = max(row["updated_at"], prior_review)
        clues = []
        if lane and row["cues"] and service._last_activity(lane) > last_look:
            fresh = await service._call("GET", gc.MATERIALS, params={
                "persona_id": pid, "umo": lane, "group_id": group_id(lane)})
            if fresh and fresh.get("ok"):
                clues = [m for m in fresh.get("items", []) if m["at"] > last_look and
                         connects(m["text"], row["cues"])][:2]
        packet = row.get("response")
        if packet and packet["at"] > last_look and lane:
            heard = await materials(service, pid, lane, "recall", refs=[packet["ref"]])
            if heard.get("items"):
                clues = [{**heard["items"][0], "feedback": True}]
        overdue = (now-row["revisit_at"])/3600
        if not clues and (overdue < 0 or (prior_review and now-prior_review < 86400)):
            continue
        score = pull + min(4, max(0, overdue)/24) + (5 if clues else 0)
        reason = "feedback" if clues and clues[0].get("feedback") else "clue" if clues else "due"
        candidates.append((score, -last.get(lane, 0), row["thread_id"], lane, reason, clues, row["revision"]))
    if candidates:
        _, _, tid, lane, reason, clues, rev = max(candidates, key=lambda x: x[:3])
        result.update(scope=lane, priority=lane != base, wake=reason, focus=tid, clues=clues, revision=rev)
    return result
