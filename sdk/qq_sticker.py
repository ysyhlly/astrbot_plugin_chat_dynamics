"""Shared QQ (OneBot v11 / aiocqhttp / NapCat) ``sub_type=1`` sticker delivery helpers."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger("chat_dynamics.sdk.qq_sticker")

STICKER_SUMMARY = "[动画表情]"
_MAX_STICKER_BYTES = 20 * 1024 * 1024

__all__ = [
    "STICKER_SUMMARY",
    "build_qq_sticker_segments",
    "is_sticker_attachment",
    "parse_aiocqhttp_umo",
    "resolve_aiocqhttp_client",
    "resolve_sticker_file_value",
    "try_send_qq_sticker",
    "try_send_qq_sticker_for_event",
]


def is_sticker_attachment(att: Any) -> bool:
    """Return True only when an attachment dict is explicitly typed as a sticker."""
    return isinstance(att, dict) and str(att.get("type") or "").strip().lower() == "sticker"


def parse_aiocqhttp_umo(umo: str) -> tuple[str, bool, int] | None:
    """Parse AstrBot 4.30 UMO into ``(platform_id, is_group, target_id)`` or ``None``."""
    raw = str(umo or "").strip()
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    platform_id, msg_type, session_id = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if not platform_id or not session_id:
        return None
    if msg_type == "GroupMessage":
        is_group = True
        raw_id = session_id.split("_")[-1].strip()
    elif msg_type == "FriendMessage":
        is_group = False
        raw_id = session_id
    else:
        return None
    if not (raw_id.isascii() and raw_id.isdigit()):
        return None
    target_id = int(raw_id)
    return (platform_id, is_group, target_id) if target_id > 0 else None


def _get_platform_meta(platform: Any) -> Any:
    meta_attr = getattr(platform, "meta", None)
    if callable(meta_attr):
        try:
            return meta_attr()
        except Exception:
            return None
    return meta_attr


def resolve_aiocqhttp_client(context: Any, platform_id: str) -> Any | None:
    """Resolve the underlying ``aiocqhttp`` ``CQHttp`` client for ``platform_id`` from AstrBot ``context``."""
    if context is None or not platform_id:
        return None
    platform = None
    get_inst = getattr(context, "get_platform_inst", None)
    if callable(get_inst):
        try:
            platform = get_inst(platform_id)
        except Exception:
            platform = None
    if platform is None and (pm := getattr(context, "platform_manager", None)) is not None:
        insts = getattr(pm, "platform_insts", None)
        if not insts and callable(get_insts := getattr(pm, "get_insts", None)):
            try:
                insts = get_insts()
            except Exception:
                insts = ()
        for candidate in insts or ():
            meta = _get_platform_meta(candidate)
            if str(getattr(meta, "id", "") or "").strip() == platform_id:
                platform = candidate
                break
    if platform is None:
        return None
    meta = _get_platform_meta(platform)
    if str(getattr(meta, "name", "") or "").strip().lower() != "aiocqhttp":
        return None
    bot = None
    get_client = getattr(platform, "get_client", None)
    if callable(get_client):
        try:
            bot = get_client()
        except Exception:
            bot = None
    if bot is None:
        bot = getattr(platform, "bot", None)
    return bot if (bot is not None and callable(getattr(bot, "call_action", None))) else None


def _file_uri_to_path_str(raw_val: str) -> str:
    val = str(raw_val or "").strip()
    if not val.startswith("file://"):
        return val
    sp = urlsplit(val)
    path = unquote(sp.path or "")
    if sp.netloc and sp.netloc.lower() != "localhost":
        path = f"//{sp.netloc}{path}"
    if len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
        path = path[1:]
    return path


def _encode_local_file_sync(raw_path: str) -> str:
    p = Path(_file_uri_to_path_str(raw_path))
    try:
        if not p.is_file():
            return ""
        size = p.stat().st_size
        if size <= 0 or size > _MAX_STICKER_BYTES:
            return ""
        raw = p.read_bytes()
    except OSError:
        return ""
    return f"base64://{base64.b64encode(raw).decode('ascii')}" if raw else ""


async def resolve_sticker_file_value(*, file_path: str = "", url: str = "", base64_data: str = "") -> str:
    """Resolve local path (``base64://...`` for cross-container NapCat) or remote URL for OneBot ``file``."""
    fp = str(file_path or "").strip()
    if fp:
        if fp.startswith(("base64://", "http://", "https://")):
            return fp
        if encoded := await asyncio.to_thread(_encode_local_file_sync, fp):
            return encoded
    u = str(url or "").strip()
    if u:
        if u.startswith(("http://", "https://", "base64://")):
            return u
        if encoded := await asyncio.to_thread(_encode_local_file_sync, u):
            return encoded
    b64 = str(base64_data or "").strip()
    if b64:
        return b64 if b64.startswith("base64://") else f"base64://{b64}"
    return ""


def build_qq_sticker_segments(
    file_val: str,
    *,
    reply_to_msg_id: str = "",
    summary: str = STICKER_SUMMARY,
) -> list[dict[str, Any]]:
    """Build NapCat-verified OneBot v11 sticker segments (``sub_type=1``, ``summary='[动画表情]'``)."""
    segments: list[dict[str, Any]] = []
    quote_id = str(reply_to_msg_id or "").strip()
    if quote_id:
        segments.append({"type": "reply", "data": {"id": quote_id}})
    segments.append(
        {
            "type": "image",
            "data": {
                "file": file_val,
                "sub_type": 1,
                "summary": summary or STICKER_SUMMARY,
            },
        }
    )
    return segments


def sticker_receipt_ids(result: Any) -> list[str]:
    """Only explicit successful per-call IDs. A True/async handoff isn't a receipt."""
    if not isinstance(result, dict):
        return []
    if (result.get("retcode") not in (None, 0, "0") or result.get("success") is False
            or str(result.get("status") or "").lower() not in ("", "ok", "sent", "success")):
        return []
    val = result.get("message_id", result.get("msg_id"))
    if type(val) in (str, int) and str(val).strip() not in ("", "0"):
        return [str(val).strip()]
    return sticker_receipt_ids(result.get("data")) if isinstance(result.get("data"), dict) else []


def _extract_event_self_id(event: Any) -> Any:
    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None)
    if isinstance(raw, dict) and raw.get("self_id"):
        return raw["self_id"]
    if sid := getattr(msg_obj, "self_id", None):
        return sid
    return None


def _resolve_event_target(event: Any, umo: str) -> tuple[bool, int] | None:
    if callable(get_gid := getattr(event, "get_group_id", None)):
        try:
            gid_raw = str(get_gid() or "").strip()
        except Exception:
            gid_raw = ""
        if gid_raw:
            gid_clean = gid_raw.split("_")[-1].strip()
            if gid_clean.isascii() and gid_clean.isdigit() and int(gid_clean) > 0:
                return True, int(gid_clean)
            return None
    if (parsed := parse_aiocqhttp_umo(umo)) is not None:
        return parsed[1], parsed[2]
    if ":GroupMessage:" in umo:
        return None
    if callable(get_uid := getattr(event, "get_sender_id", None)):
        try:
            uid_raw = str(get_uid() or "").strip()
        except Exception:
            uid_raw = ""
        if uid_raw.isascii() and uid_raw.isdigit() and int(uid_raw) > 0:
            return False, int(uid_raw)
    return None


async def try_send_qq_sticker(
    context: Any,
    umo: str,
    attachment: dict[str, Any],
    *,
    reply_to_msg_id: str = "",
    summary: str = STICKER_SUMMARY,
    self_id: Any = None,
) -> bool:
    """Send a sticker attachment via OneBot v11 (``sub_type=1``); return False to fall back cleanly."""
    parsed = parse_aiocqhttp_umo(umo)
    if parsed is None:
        return False
    platform_id, is_group, target_id = parsed
    bot = resolve_aiocqhttp_client(context, platform_id)
    if bot is None:
        return False
    file_val = await resolve_sticker_file_value(
        file_path=str(attachment.get("file_path") or ""),
        url=str(attachment.get("url") or ""),
        base64_data=str(attachment.get("base64") or ""),
    )
    if not file_val:
        return False
    segments = build_qq_sticker_segments(file_val, reply_to_msg_id=reply_to_msg_id, summary=summary)
    routing: dict[str, Any] = {"self_id": self_id} if self_id else {}
    try:
        if is_group:
            await bot.call_action("send_group_msg", group_id=target_id, message=segments, **routing)
        else:
            await bot.call_action("send_private_msg", user_id=target_id, message=segments, **routing)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Direct QQ sticker send failed for %s (%s); falling back to normal image.", umo, exc)
        return False


async def try_send_qq_sticker_for_event(
    event: Any,
    file_path: str = "",
    *,
    url: str = "",
    base64_data: str = "",
    context: Any = None,
    reply_to_msg_id: str = "",
    summary: str = STICKER_SUMMARY,
    receipts: list[str] | None = None,
) -> bool:
    """Send a sticker via OneBot v11 (``sub_type=1``) for an AstrBot event; sets ``event._has_send_oper = True``."""
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    plat_fn = getattr(event, "get_platform_name", None)
    if callable(plat_fn):
        try:
            plat_raw = plat_fn()
        except Exception:
            plat_raw = ""
    else:
        plat_raw = getattr(event, "platform_name", "")
    plat_name = str(plat_raw or "").strip().lower()
    if plat_name and plat_name != "aiocqhttp":
        return False

    bot = None
    target: tuple[bool, int] | None = None
    if plat_name == "aiocqhttp":
        cand_bot = getattr(event, "bot", None)
        if cand_bot is not None and callable(getattr(cand_bot, "call_action", None)):
            bot = cand_bot
            target = _resolve_event_target(event, umo)
    if bot is None or target is None:
        parsed = parse_aiocqhttp_umo(umo)
        if parsed is None:
            return False
        platform_id, is_group, target_id = parsed
        bot = resolve_aiocqhttp_client(context, platform_id)
        if bot is None:
            return False
        target = (is_group, target_id)

    file_val = await resolve_sticker_file_value(file_path=file_path, url=url, base64_data=base64_data)
    if not file_val:
        return False
    segments = build_qq_sticker_segments(file_val, reply_to_msg_id=reply_to_msg_id, summary=summary)
    routing: dict[str, Any] = {}
    if sid := _extract_event_self_id(event):
        routing["self_id"] = sid
    is_group, target_id = target
    try:
        if is_group:
            result = await bot.call_action("send_group_msg", group_id=target_id, message=segments, **routing)
        else:
            result = await bot.call_action("send_private_msg", user_id=target_id, message=segments, **routing)
        if receipts is not None:
            receipts.extend(sticker_receipt_ids(result))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Direct QQ sticker send failed for %s (%s); falling back to normal image.", umo or target_id, exc)
        return False
    with contextlib.suppress(Exception):
        event._has_send_oper = True
    return True
