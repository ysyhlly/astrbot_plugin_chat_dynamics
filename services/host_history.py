"""Read the current conversation for a cold reply context."""

import inspect
import json
import logging
from typing import Any

from ..defaults import DEFAULT_HOST_HISTORY_MESSAGES

logger = logging.getLogger("chat_dynamics.host")


async def _await_value(value):
    return await value if inspect.isawaitable(value) else value


async def _load_host_history(context: Any, umo: str, limit: int = DEFAULT_HOST_HISTORY_MESSAGES) -> list[dict[str, Any]]:
    """Best-effort load recent AstrBot conversation history when in-memory DAG is cold (e.g. after restart)."""
    if limit <= 0 or not umo or (conv_mgr := getattr(context, "conversation_manager", None)) is None:
        return []
    try:
        curr_fn, get_fn = getattr(conv_mgr, "get_curr_conversation_id", None), getattr(conv_mgr, "get_conversation", None)
        if not (callable(curr_fn) and callable(get_fn)) or not (cid := await _await_value(curr_fn(umo))):
            return []
        raw_hist = getattr(await _await_value(get_fn(umo, cid)), "history", None)
        if isinstance(raw_hist, str):
            raw_hist = json.loads(raw_hist) if raw_hist.strip() else []
        if not isinstance(raw_hist, list):
            return []
        return [
            {"user_id": role, "sender_name": role, "is_bot": role == "assistant", "text": text[:300]}
            for entry in raw_hist[-limit:]
            if isinstance(entry, dict)
            and isinstance(text := entry.get("content"), str)
            and text.strip()
            and (role := str(entry.get("role") or "user"))
        ]
    except Exception:
        return []
