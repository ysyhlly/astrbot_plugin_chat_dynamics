"""Non-delivering, aggregate-only health check in the actual scheduler process."""

from __future__ import annotations

import logging
import time
from typing import Any

from . import growth_context as gc
from .autonomy_actions import action_budget_left, action_count_today


async def startup(service: Any) -> None:
    if not gc.enabled(service, preview=True) or getattr(service, "_growth_diagnosed", False):
        return
    try:
        from astrbot.api import logger
    except ImportError:
        logger = logging.getLogger("chat_dynamics.autonomy")
    try:
        pids = service._collect_personas("")
        if not pids:
            return
        t = service.tuning
        now = time.time()
        ready = True
        for pid in pids:
            rooms = gc.rooms(service, pid)
            scope = max(rooms, key=service._last_activity, default="")
            world = await service._call("GET", gc.GOALS, params={"persona_id":pid,"umo":scope,"view":"reply"})
            memory = await service._call("GET", gc.OPINIONS, params={"persona_id":pid,"umo":scope})
            world_ok = bool(world and world.get("ok") and (world.get("data") or {}).get("persona_id") == pid)
            memory_ok = bool(memory and memory.get("ok"))
            count, left = action_count_today(service,pid,now), action_budget_left(service,pid,now)
            ready = ready and world_ok and memory_ok
            level = "M18" if t.get("autonomy_agency_enabled") else "M10"
            log_data = (f"{level} readiness mode={service.mode()} growth=on limited={bool(t.get('autonomy_growth_writes_only'))} "
                        f"world={world_ok} memory={memory_ok} groups={len(rooms)} actions24h={count} "
                        f"budget_left={left} interval_h={t.get('autonomy_growth_interval_hours',4)} "
                        f"steps={t.get('autonomy_agency_steps',2)} reserve={t.get('autonomy_agency_reserve',1)}")
            if ready or not getattr(service, "_growth_pending", False):
                logger.info(log_data)
        service._growth_pending = not ready
        service._growth_diagnosed = ready
    except Exception as exc:
        if not getattr(service, "_growth_pending", False):
            logger.warning("M10 readiness pending (%s)", type(exc).__name__)
        service._growth_pending = True
