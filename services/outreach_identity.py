"""Resolve the current platform account without making a network call."""
from __future__ import annotations

from .platform_send import _get_platform_meta, resolve_aiocqhttp_bot


def current_account(context, umo: str, known: str = "") -> str:
    platform_id = umo.partition(":")[0]
    getter = getattr(context, "get_platform_inst", None)
    try:
        platform = getter(platform_id) if callable(getter) else None
        if platform is None:
            manager = getattr(context, "platform_manager", None)
            instances = getattr(manager, "platform_insts", ()) or getattr(manager, "get_insts", lambda: ())()
            platform = next((item for item in instances if getattr(_get_platform_meta(item), "id", None) == platform_id), None)
        meta = _get_platform_meta(platform)
        if not platform or str(getattr(meta, "id", platform_id)) != platform_id:
            return ""
        if str(getattr(meta, "name", "")).lower() == "aiocqhttp":
            client = resolve_aiocqhttp_bot(context, platform_id)
            sessions = getattr(client, "_wsr_api_clients", None)
            if isinstance(sessions, dict):
                # The host sender chooses a single connected account for this instance.
                if len(sessions) != 1:
                    return ""
                uid, connection = next(iter(sessions.items()))
                account = str(uid or "").strip()
                if connection is None or getattr(connection, "closed", False) is True or not account.isdecimal() or account == "0":
                    return ""
                return account
        raw = getattr(platform, "self_id", None)
        return str(raw).strip() if isinstance(raw, (str, int)) and raw else known
    except Exception:
        return ""
