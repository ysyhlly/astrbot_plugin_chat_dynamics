"""Short-TTL postscript: after a reply, occasionally consider adding one more line."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import uuid
from typing import Any

from .. import defaults as d
from .autonomy_delivery import draft_and_send
from .autonomy_gate import candidate_groups

logger = logging.getLogger("chat_dynamics.autonomy.postscript")

_POSTSCRIPT_CUE_RE = re.compile(
    r"(?:对了|还有一点|还有一句|还有个事|等等|等下|等会|待会|回头|晚点|想起来|忘了说|忘了讲|补充一下|顺便说|哦对)"
)
_TRAILING_OPEN_RE = re.compile(r"(?:[，,、：:]|…+|\.{3,}|——)\s*$")


def extract_postscript_seed(text: str, metadata: dict[str, Any] | None = None) -> str:
    """Return a short seed when the just-sent reply has an unfinished-thought hook; else ''."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    meta = metadata if isinstance(metadata, dict) else {}
    if meta.get("followup_cue_id"):
        return raw[-180:]
    if _POSTSCRIPT_CUE_RE.search(raw) or _TRAILING_OPEN_RE.search(raw):
        return raw[-180:]
    return ""


def on_reply_sent(service: Any, event: Any) -> None:
    """Bus hook: cheap, synchronous; only enqueues a seed-bearing reply for a short later check."""
    try:
        meta = event.metadata if isinstance(getattr(event, "metadata", None), dict) else {}
        if meta.get("proactive") or meta.get("autonomy") or meta.get("is_private"):
            return
        if service.mode() == "off":
            return
        umo = str(getattr(event, "umo", "") or "").strip()
        if not umo or not str(getattr(event, "group_id", "") or "").strip():
            return
        seed = extract_postscript_seed(getattr(event, "reply_text", ""), meta)
        if not seed:
            service._postscripts.pop(umo, None)
            return
        now = time.time()
        lo = float(d.DEFAULT_AUTONOMY_POSTSCRIPT_MIN_DELAY_SECONDS)
        hi = max(lo, float(d.DEFAULT_AUTONOMY_POSTSCRIPT_MAX_DELAY_SECONDS))
        service._postscripts[umo] = {
            "mode": service.mode(), "umo": umo, "group_id": str(getattr(event, "group_id", "") or ""),
            "persona_id": str(getattr(event, "persona_id", "") or ""),
            "reply_ts": float(getattr(event, "timestamp", 0.0) or now),
            "due_at": now + random.uniform(lo, hi), "seed": seed,
            "bot_msg_id": str(meta.get("bot_msg_id") or ""),
        }
    except Exception as exc:  # the hot reply path must never be disturbed by this hook
        logger.debug("Postscript scheduling skipped: %s", exc)


async def run_due(service: Any, now: float, *, only_persona: str = "", results: list[dict] | None = None) -> int:
    if service.mode() == "off":
        if not only_persona:
            service._postscripts.clear()
        return 0
    did = 0
    for umo, item in list(service._postscripts.items()):
        pid = str(item.get("persona_id") or "").strip() or "default"
        if only_persona and pid != only_persona:
            continue
        if service._postscripts.get(umo) is not item:
            continue
        if float(item.get("due_at") or 0.0) > now:
            continue
        lock = service._locks.setdefault(pid, asyncio.Lock())
        if lock.locked():
            continue
        service._postscripts.pop(umo, None)
        if item.get("mode") != service.mode() or service._last_activity(umo) > float(item.get("reply_ts") or 0.0):
            continue
        if now - float(item.get("reply_ts") or 0.0) > d.DEFAULT_AUTONOMY_POSTSCRIPT_TTL_SECONDS:
            continue
        try:
            async with lock:
                result = await _run_postscript(service, item, now)
            did += 1
        except Exception as exc:
            logger.warning("Postscript cycle failed for %s: %s", umo, exc)
            result = {"action": "stay", "reason": "cycle_error"}
        if results is not None:
            results.append({"persona_id": pid, "umo": umo, **(result or {"action": "stay", "reason": "context_changed"})})
    return did


async def _run_postscript(service: Any, item: dict[str, Any], now: float) -> dict | None:
    pid = str(item.get("persona_id") or "").strip() or "default"
    umo = str(item.get("umo") or "")
    gid = str(item.get("group_id") or "")
    mode = service.mode()
    ws = await service._get_world_state(pid)
    if not ws or (ws.get("persona_id") and ws.get("persona_id") != pid):
        return
    state = dict(ws.get("autonomy") or {})
    clock = dict(ws.get("clock") or {})
    groups = candidate_groups(service.scheduler, service.repo, pid, tuning=service.tuning, now=now, clock=clock, allow_active=True)
    group = next((g for g in groups if g.get("umo") == umo), None)
    if group is None or group["group_id"] != gid or service._last_activity(umo) > float(item["reply_ts"]):
        return

    cycle_id = f"cyc_{uuid.uuid4().hex[:16]}"
    started = time.monotonic()
    service.repo.insert_cycle(
        cycle_id=cycle_id, persona_id=pid, started_at=now, mode=mode, trigger="postscript", state=state,
        candidates=[{"source": "postscript", "seed": str(item.get("seed") or "")[:120]}],
    )

    result = await draft_and_send(
        service, pid=pid, mode=mode, group=group, ws=ws, cycle_id=cycle_id, now=now, started_mono=started,
        decision={"postscript": True}, post=item,
    )
    service.repo.finish_cycle(cycle_id, finished_at=time.time(),
                              latency_ms=round((time.monotonic() - started) * 1000, 1), **result)
    if result["action"] == "speak":
        service._schedule_next(pid, now, ran=True)
    return {"cycle_id": cycle_id, "action": result["action"], "reason": result["reason"], "mode": mode}
