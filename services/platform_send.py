"""Platform-aware segment delivery with real QQ/OneBot `message_id` receipt capture."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from typing import Any

from .qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
)

logger = logging.getLogger("chat_dynamics.platform_send")

__all__ = [
    "DeliveryUncertain",
    "deliver_segment_with_receipts",
    "receipt_health",
    "extract_receipt_msg_ids",
    "resolve_aiocqhttp_bot",
    "send_chain_with_receipt",
    "try_send_qq_sticker_with_receipt",
]


class DeliveryUncertain(RuntimeError):
    """A platform send may have completed. Never resubmit it via a fallback."""


class DeliveryRejected(RuntimeError):
    """The adapter explicitly declined this delivery."""


_RECEIPTS: Counter[str] = Counter()
_LAST_CONFIRMED = 0.0


def receipt_health() -> dict[str, Any]:
    """Only aggregated, process-local counters. No destinations or message IDs."""
    return {"mode": "per_dispatch", "last_confirmed_at": _LAST_CONFIRMED, **_RECEIPTS}


def _rejected(value: Any) -> bool:
    return value is False or (isinstance(value, dict) and (
        value.get("retcode") not in (None, 0, "0") or str(value.get("status") or "").strip().lower() in ("failed", "error")
        or value.get("success") is False
    ))


def _pending(value: Any) -> bool:
    """OneBot async acceptance is not a rejection and must not trigger an image retry."""
    return isinstance(value, dict) and (
        value.get("retcode") in (1, "1") or str(value.get("status") or "").strip().lower() == "async"
    )


class _ReceiptClient:
    """Capture OneBot responses for this call without modifying the shared CQHttp client.

    Some AstrBot releases serialize the message correctly but discard the result of
    _dispatch_send. A per-send delegate also works with hosts that return it.
    """

    def __init__(self, client: Any) -> None:
        self.client = client
        self.responses: list[Any] = []
        self.started = False

    def __getattr__(self, name: str) -> Any:
        fn = getattr(self.client, name)
        if name not in ("send_group_msg", "send_private_msg", "call_action", "send"):
            return fn

        async def capture(*args: Any, **kwargs: Any) -> Any:
            self.started = True
            result = await fn(*args, **kwargs)
            self.responses.append(result)
            return result

        return capture


def _onebot_ids(receipt: Any) -> list[str]:
    """Validate each QQ dispatch separately. Other adapters may use opaque identifiers."""
    if isinstance(receipt, (tuple, list)):
        ids = [mid for part in receipt for mid in _onebot_ids(part)]
    elif isinstance(receipt, dict):
        if _pending(receipt) or _rejected(receipt) or receipt.get("error"):
            raise DeliveryUncertain("Unconfirmed component in OneBot receipt")
        status = receipt.get("status")
        if status is not None and str(status).strip().lower() not in ("ok", "success"):
            raise DeliveryUncertain("OneBot status is not final")
        fields = []
        for k in ("message_id", "msg_id"):
            if k in receipt:
                if type(receipt[k]) not in (int, str):
                    raise DeliveryUncertain("Invalid OneBot identifier type")
                fields.append(_onebot_ids(receipt[k]))
        if isinstance(receipt.get("data"), (dict, list, tuple)):
            fields.append(_onebot_ids(receipt["data"]))
        for key in ("parts", "receipts", "results"):
            if isinstance(values := receipt.get(key), (list, tuple)):
                if key == "parts":
                    values = [
                        v[1] if isinstance(v, (tuple, list)) and len(v) == 2 and type(v[0]) is int else v
                        for v in values
                    ]
                fields.append(_onebot_ids(values))
        if not fields or any(v != fields[0] for v in fields[1:]):
            raise DeliveryUncertain("Missing or inconsistent OneBot identifiers")
        ids = fields[0]
    else:
        raw = str(receipt).strip() if type(receipt) in (int, str) else ""
        if not re.fullmatch(r"-?[1-9][0-9]*", raw):
            raise DeliveryUncertain("Invalid OneBot identifier")
        ids = [raw]
    if not ids or len(ids) != len(set(ids)):
        raise DeliveryUncertain("Empty or repeated OneBot identifiers")
    return ids


def _confirmed_ids(value: Any, *, captured: list[Any] | None = None) -> list[str]:
    global _LAST_CONFIRMED
    if _pending(value) or any(_pending(part) for part in captured or ()):
        _RECEIPTS["uncertain"] += 1
        raise DeliveryUncertain("OneBot delivery is still pending")
    if _rejected(value) or any(_rejected(part) for part in captured or ()):
        _RECEIPTS["declined"] += 1
        raise DeliveryRejected("OneBot rejected the outgoing message")
    try:
        # The adapter can return None/True instead of the protocol response.
        # Only a real, complete client response can confirm those calls.
        forwarded = [] if value is None or value is True else _onebot_ids(value)
        observed = _onebot_ids(captured) if captured else []
        if not (observed or forwarded) or (observed and forwarded and observed != forwarded):
            raise DeliveryUncertain("OneBot receipt absent or ambiguous")
    except DeliveryUncertain:
        _RECEIPTS["uncertain"] += 1
        raise
    if observed and not forwarded:
        _RECEIPTS["recovered"] += 1
    _LAST_CONFIRMED = time.time()
    _RECEIPTS["confirmed"] += 1
    return observed or forwarded


def _extend_unique(target: list[str], items: list[str]) -> None:
    seen = set(target)
    for item in items:
        if item and item not in seen:
            seen.add(item)
            target.append(item)


def extract_receipt_msg_ids(receipt: Any) -> list[str]:
    """Extract deduplicated platform `message_id` strings from a OneBot or sender receipt."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, int):
            if val == 0:
                return
            text = str(val)
        elif isinstance(val, str):
            text = val.strip()
            if not text or text == "0":
                return
        else:
            return
        if text not in seen:
            seen.add(text)
            out.append(text)

    def _walk(obj: Any) -> None:
        if obj is None or isinstance(obj, bool):
            return
        if isinstance(obj, (int, str)):
            _add(obj)
            return
        if isinstance(obj, dict):
            if _rejected(obj):
                return
            if "message_id" in obj:
                _add(obj.get("message_id"))
            if "msg_id" in obj:
                _add(obj.get("msg_id"))
            if isinstance(data := obj.get("data"), (dict, list, tuple)):
                _walk(data)
            if isinstance(parts := obj.get("parts"), (list, tuple)):
                for part in parts:
                    if (
                        isinstance(part, (list, tuple))
                        and len(part) == 2
                        and isinstance(part[0], int)
                        and not isinstance(part[0], bool)
                    ):
                        _walk(part[1])
                    else:
                        _walk(part)
            for key in ("receipts", "results"):
                if isinstance(sub := obj.get(key), (list, tuple)):
                    _walk(sub)
            return
        if isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)

    _walk(receipt)
    return out


def _get_platform_meta(platform: Any) -> Any:
    meta_attr = getattr(platform, "meta", None)
    if callable(meta_attr):
        try:
            return meta_attr()
        except Exception:
            return None
    return meta_attr


def resolve_aiocqhttp_bot(context: Any, platform_id: str) -> Any | None:
    """Resolve the matching `aiocqhttp` adapter's `bot` client from AstrBot `context`."""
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
    return bot


def _import_aiocqhttp_message_event() -> Any | None:
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

        return AiocqhttpMessageEvent
    except ImportError:
        return None


async def _send_host(sender: Any, umo: str, message: Any) -> list[str]:
    """The standard AstrBot sender returns a platform match, sometimes an opaque receipt."""
    try:
        receipt = await sender(umo, message)
    except (TimeoutError, ConnectionError, OSError) as exc:
        raise DeliveryUncertain("Host transport outcome unknown") from exc
    if isinstance(receipt, dict) and str(receipt.get("status") or "").strip().lower() in {"async", "pending", "queued"}:
        raise DeliveryUncertain("Host transport still pending")
    if _rejected(receipt):
        raise DeliveryRejected("Host declined outgoing message")
    return extract_receipt_msg_ids(receipt)


async def _send_chain_or_fallback(context: Any, umo: str, chain: Any) -> tuple[bool, list[str]]:
    """Dispatch `chain` directly via `AiocqhttpMessageEvent.send_message` when available, else `context.send_message`."""
    parsed = parse_aiocqhttp_umo(umo)
    if parsed is not None:
        platform_id, is_group, target_id = parsed
        bot = resolve_aiocqhttp_bot(context, platform_id)
        event_cls = _import_aiocqhttp_message_event() if bot is not None else None
        send_fn = getattr(event_cls, "send_message", None) if event_cls is not None else None
        method = "send_group_msg" if is_group else "send_private_msg"
        if bot is not None and callable(send_fn) and callable(getattr(bot, method, None)):
            tapped = _ReceiptClient(bot)
            try:
                receipt = await send_fn(
                    bot=tapped, message_chain=chain, event=None, is_group=is_group, session_id=str(target_id),
                )
            except asyncio.CancelledError:
                if tapped.started:
                    _RECEIPTS["uncertain"] += 1
                raise
            except Exception as exc:
                if not tapped.started:
                    raise
                _RECEIPTS["uncertain"] += 1
                raise DeliveryUncertain("OneBot transport stopped after dispatch") from exc
            return True, _confirmed_ids(receipt, captured=tapped.responses)
    sender = getattr(context, "send_message", None)
    if not callable(sender):
        raise DeliveryRejected("No host sender available")
    return True, await _send_host(sender, umo, chain)


async def send_chain_with_receipt(context: Any, umo: str, chain: Any) -> list[str]:
    """Send an AstrBot `MessageChain` and return any captured platform `message_id` strings."""
    _, ids = await _send_chain_or_fallback(context, umo, chain)
    return ids


async def try_send_qq_sticker_with_receipt(
    context: Any,
    umo: str,
    attachment: dict[str, Any],
    *,
    reply_to_msg_id: str = "",
    summary: str = STICKER_SUMMARY,
) -> tuple[bool, list[str]]:
    """Send a QQ sticker via OneBot v11 (`sub_type=1`) and return `(sent, platform_msg_ids)`."""
    parsed = parse_aiocqhttp_umo(umo)
    if parsed is None:
        return False, []
    platform_id, is_group, target_id = parsed
    bot = resolve_aiocqhttp_client(context, platform_id)
    if bot is None:
        return False, []
    file_val = await resolve_sticker_file_value(
        file_path=str(attachment.get("file_path") or ""),
        url=str(attachment.get("url") or ""),
        base64_data=str(attachment.get("base64") or ""),
    )
    if not file_val:
        return False, []
    segments = build_qq_sticker_segments(file_val, reply_to_msg_id=reply_to_msg_id, summary=summary)
    try:
        if is_group:
            receipt = await bot.call_action("send_group_msg", group_id=target_id, message=segments)
        else:
            receipt = await bot.call_action("send_private_msg", user_id=target_id, message=segments)
        return True, _confirmed_ids(receipt)
    except asyncio.CancelledError:
        _RECEIPTS["uncertain"] += 1
        raise
    except DeliveryUncertain:
        raise
    except (TimeoutError, ConnectionError, OSError) as exc:
        _RECEIPTS["uncertain"] += 1
        raise DeliveryUncertain("OneBot sticker delivery not confirmed") from exc
    except Exception as exc:
        # Only explicit rejection / pre-send offline errors are safe to retry.
        if not isinstance(exc, DeliveryRejected) and not (
            isinstance(exc, RuntimeError) and "offline" in str(exc).lower()
        ):
            _RECEIPTS["uncertain"] += 1
            raise DeliveryUncertain("OneBot sticker transport outcome unknown") from exc
        logger.warning("QQ sticker declined, using ordinary image (%s)", type(exc).__name__)
        return False, []


async def deliver_segment_with_receipts(
    context: Any,
    umo: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    *,
    reply_to_msg_id: str = "",
) -> list[str]:
    """Send text and sticker/image attachments as separate bubbles, returning captured platform `message_id`s."""
    sender = getattr(context, "send_message", None)
    clean_text = (text or "").strip()
    atts = [a for a in (attachments or ()) if isinstance(a, dict)]
    if not clean_text and not atts:
        return []
    quote_id = str(reply_to_msg_id or "").strip()
    quoted = False
    msg_ids: list[str] = []
    try:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image

        try:
            from astrbot.api.message_components import Reply
        except ImportError:
            Reply = None  # type: ignore[assignment]
        has_astrbot = True
    except ImportError:
        MessageChain = Image = Reply = None  # type: ignore[assignment]
        has_astrbot = False

    if not has_astrbot and not callable(sender) and (clean_text or not any(is_sticker_attachment(a) for a in atts)):
        raise DeliveryRejected("No applicable host transport")
    if clean_text:
        if has_astrbot:
            chain = MessageChain()
            if quote_id and Reply is not None:
                chain.chain.append(Reply(id=quote_id))
            chain.message(text)
            sent, ids = await _send_chain_or_fallback(context, umo, chain)
            if sent:
                _extend_unique(msg_ids, ids)
                quoted = True
        elif callable(sender):
            _extend_unique(msg_ids, await _send_host(sender, umo, text))
            quoted = True

    for att in atts:
        att_quote = quote_id if (quote_id and not quoted) else ""
        if is_sticker_attachment(att):
            sent, ids = await try_send_qq_sticker_with_receipt(context, umo, att, reply_to_msg_id=att_quote)
            if sent:
                _extend_unique(msg_ids, ids)
                if att_quote:
                    quoted = True
                continue
        if has_astrbot:
            fp, url = str(att.get("file_path") or "").strip(), str(att.get("url") or "").strip()
            img = Image.fromFileSystem(fp) if fp else (Image.fromURL(url) if url else None)
            if img is None:
                raise DeliveryRejected("Missing image attachment")
            chain = MessageChain()
            if att_quote and Reply is not None:
                chain.chain.append(Reply(id=att_quote))
            chain.chain.append(img)
            sent, ids = await _send_chain_or_fallback(context, umo, chain)
            if sent:
                _extend_unique(msg_ids, ids)
                if att_quote:
                    quoted = True
        elif callable(sender):
            _extend_unique(msg_ids, await _send_host(sender, umo, {"text": "", "attachments": [att]}))
            if att_quote:
                quoted = True

    return msg_ids
