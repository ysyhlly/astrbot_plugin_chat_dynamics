"""Transfer platform IDs from paced dispatch to reply finalization."""

from typing import Any

from .platform_send import extract_receipt_msg_ids

_FALLBACK_PLATFORM_MSG_IDS: dict[tuple[int, str, str], list[str]] = {}
_MAX_STASH_ENTRIES = 64


def _extend_unique_ids(target: list[str], *sources: Any) -> None:
    seen = set(target)
    for src in sources:
        for mid in extract_receipt_msg_ids(src):
            if mid not in seen:
                seen.add(mid)
                target.append(mid)


def _stash_platform_msg_ids(scheduler: Any, umo: str, trigger_msg_id: str, ids: list[str]) -> None:
    if not ids:
        return
    try:
        stash = getattr(scheduler, "_delivery_platform_msg_ids", None)
        if not isinstance(stash, dict):
            stash = {}
            scheduler._delivery_platform_msg_ids = stash
        key = (umo, trigger_msg_id)
        stash.pop(key, None)
        stash[key] = list(ids)
        while len(stash) > _MAX_STASH_ENTRIES:
            stash.pop(next(iter(stash)), None)
    except Exception:
        fkey = (id(scheduler), umo, trigger_msg_id)
        _FALLBACK_PLATFORM_MSG_IDS.pop(fkey, None)
        _FALLBACK_PLATFORM_MSG_IDS[fkey] = list(ids)
        while len(_FALLBACK_PLATFORM_MSG_IDS) > _MAX_STASH_ENTRIES:
            _FALLBACK_PLATFORM_MSG_IDS.pop(next(iter(_FALLBACK_PLATFORM_MSG_IDS)), None)


def _pop_platform_msg_ids(scheduler: Any, umo: str, trigger_msg_id: str) -> list[str]:
    stash = getattr(scheduler, "_delivery_platform_msg_ids", None)
    if isinstance(stash, dict):
        return list(stash.pop((umo, trigger_msg_id), ()))
    return list(_FALLBACK_PLATFORM_MSG_IDS.pop((id(scheduler), umo, trigger_msg_id), ()))
