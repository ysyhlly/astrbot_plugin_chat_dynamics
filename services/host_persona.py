"""Resolve the persona for each live AstrBot conversation."""
from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger("chat_dynamics.host")


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


def _extract_persona_prompt(obj: Any) -> str:
    if isinstance(obj, dict):
        return str(obj.get("prompt") or obj.get("system_prompt") or "").strip()
    return str(getattr(obj, "system_prompt", "") or getattr(obj, "prompt", "") or "").strip() if obj is not None else ""


async def resolve_persona(context: Any, umo: str) -> tuple[str | None, str]:
    """Resolve active `(persona_id, persona_system_prompt)` from AstrBot host managers."""
    persona_id, persona_prompt = "", ""
    if (conv_mgr := getattr(context, "conversation_manager", None)) is not None and umo:
        try:
            curr_cid_fn, get_conv_fn = getattr(conv_mgr, "get_curr_conversation_id", None), getattr(conv_mgr, "get_conversation", None)
            if callable(curr_cid_fn) and callable(get_conv_fn):
                cid = await _maybe_await(curr_cid_fn(umo))
                if cid and (conv := await _maybe_await(get_conv_fn(umo, cid))) is not None:
                    raw_pid = str(getattr(conv, "persona_id", "") or "").strip()
                    if raw_pid and raw_pid != "[%None]":
                        persona_id = raw_pid
        except Exception as exc:
            logger.debug("Conversation persona lookup failed for %s: %s", umo, exc)
            return None, ""

    if (persona_mgr := getattr(context, "persona_manager", None)) is not None:
        if persona_id:
            lookup_fn = getattr(persona_mgr, "get_persona", None) or getattr(persona_mgr, "get_persona_v3_by_id", None)
            if callable(lookup_fn):
                try:
                    p_obj = await _maybe_await(lookup_fn(persona_id))
                    persona_id, persona_prompt = ("", "") if p_obj is None else (persona_id, _extract_persona_prompt(p_obj))
                except (LookupError, ValueError) as exc:
                    logger.debug("Persona '%s' lookup failed (%s); falling back to default.", persona_id, exc)
                    persona_id = ""
                except Exception as exc:
                    logger.debug("Persona lookup unavailable for %s: %s", umo, exc)
                    return None, ""
            elif isinstance(pv3 := getattr(persona_mgr, "personas_v3", None), list):
                matched = next((p for p in pv3 if isinstance(p, dict) and str(p.get("name") or "") == persona_id), None)
                persona_id, persona_prompt = ("", "") if matched is None else (persona_id, _extract_persona_prompt(matched))
        if not persona_id and callable(get_default := getattr(persona_mgr, "get_default_persona_v3", None)):
            try:
                default_p = await _maybe_await(get_default(umo=umo))
                if isinstance(default_p, dict):
                    persona_id = str(default_p.get("name") or default_p.get("persona_id") or "").strip()
                    persona_prompt = _extract_persona_prompt(default_p)
            except Exception as exc:
                logger.debug("Default persona lookup failed for %s: %s", umo, exc)
                return None, ""

    if not persona_id and not persona_prompt:
        if isinstance(sel := getattr(getattr(context, "provider_manager", None), "selected_default_persona", None), dict):
            persona_id = persona_id or str(sel.get("name") or "").strip()
            persona_prompt = _extract_persona_prompt(sel)
    return persona_id, persona_prompt
