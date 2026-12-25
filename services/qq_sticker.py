"""QQ (OneBot v11 / aiocqhttp / NapCat) custom sticker delivery helpers (delegates to ``chat_dynamics.sdk``)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..sdk.qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
    try_send_qq_sticker,
    try_send_qq_sticker_for_event,
)

__all__ = [
    "STICKER_SUMMARY",
    "build_qq_sticker_segments",
    "deliver_segment_with_attachments",
    "is_incoming_sticker",
    "collection_metadata",
    "is_sticker_attachment",
    "parse_aiocqhttp_umo",
    "resolve_aiocqhttp_client",
    "resolve_sticker_file_value",
    "try_send_qq_sticker",
    "try_send_qq_sticker_for_event",
]


def _marked(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    kinds = [str(item[k]) for k in ("sub_type", "subType") if k in item]
    if kinds:
        return all(kind == "1" for kind in kinds)
    return item.get("summary") in ("[动画表情]", "[表情包]")


def _chain(event: Any) -> tuple[Any, Any]:
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    return raw, raw.get("message") if isinstance(raw, Mapping) else getattr(raw, "message", None)


def is_incoming_sticker(event: Any, attachments: Any) -> bool:
    """Count a current OneBot sticker only. A photo, quoted image or typed placeholder is not a sticker."""
    if any(is_sticker_attachment(a) or _marked(a) for a in attachments or ()):
        return True
    _, chain = _chain(event)
    return isinstance(chain, (list, tuple)) and any(
        isinstance(seg, Mapping) and seg.get("type") == "image" and _marked(seg.get("data"))
        for seg in chain
    )


def collection_metadata(event: Any, attachments: Any, group_id: str, sender: str, card: str) -> dict[str, Any]:
    """Match only top-level OneBot images. Never forward the raw event, full card, or quoted attachments."""
    raw, chain = _chain(event)
    if not (isinstance(raw, Mapping) and isinstance(chain, (list, tuple)) and isinstance(attachments, list)
            and raw.get("message_type") == "group" and str(raw.get("group_id")) == group_id
            and str(raw.get("user_id")) == sender and sender != str(raw.get("self_id"))
            and raw.get("post_type", "message") == "message" and group_id.isdecimal() and card):
        return {}
    images = [s.get("data") for s in chain if isinstance(s, Mapping) and s.get("type") == "image"]
    if len(images) != len(attachments):
        return {}
    indexes = [i for i, data in enumerate(images) if _marked(data) and isinstance(attachments[i], dict)]
    if not indexes:
        return {}
    # Only fixed traits from the active role description count, never example dialogue or room memory.
    head = re.split(r"【(?:群聊语感|示例|对话示范)|\n(?:示例|样例|例句)", card[:1200], maxsplit=1)[0]
    lines = [line for line in head.splitlines() if ("高兴趣" in line or "性格" in line or "你是" in line or "风格" in line)]
    profile = " ".join(lines)[:600]
    traits = [word for word in ("冷吐槽", "小傲娇", "松弛", "有主见", "熟人互损", "接梗", "宅系", "写手",
                                "小说叙事", "推理悬疑", "游戏机制", "逃课流", "游戏玩家")
              if re.search(r"(?<!不)(?<!不爱)(?<!拒绝)(?<!禁止)(?<!不喜欢)" + word, profile)]
    if not traits:
        return {}
    return {"qq_sticker_indices": tuple(indexes), "sticker_traits": tuple(traits),
            "sticker_self": "吾辈" if "吾辈" in profile and "自称" in profile else ""}


async def deliver_segment_with_attachments(
    context: Any,
    umo: str,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    *,
    reply_to_msg_id: str = "",
) -> None:
    """Send text and sticker/image attachments as separate bubbles (QQ stickers via OneBot ``sub_type=1``)."""
    sender = getattr(context, "send_message", None)
    clean_text = (text or "").strip()
    atts = [a for a in (attachments or ()) if isinstance(a, dict)]
    if not clean_text and not atts:
        return
    quote_id = str(reply_to_msg_id or "").strip()
    quoted = False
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

    if clean_text and callable(sender):
        if has_astrbot:
            chain = MessageChain()
            if quote_id and Reply is not None:
                chain.chain.append(Reply(id=quote_id))
            chain.message(text)
            await sender(umo, chain)
        else:
            await sender(umo, text)
        quoted = True

    for att in atts:
        att_quote = quote_id if (quote_id and not quoted) else ""
        if is_sticker_attachment(att) and await try_send_qq_sticker(context, umo, att, reply_to_msg_id=att_quote):
            if att_quote:
                quoted = True
            continue
        if not callable(sender):
            continue
        if has_astrbot:
            fp, url = str(att.get("file_path") or "").strip(), str(att.get("url") or "").strip()
            img = Image.fromFileSystem(fp) if fp else (Image.fromURL(url) if url else None)
            if img is not None:
                chain = MessageChain()
                if att_quote and Reply is not None:
                    chain.chain.append(Reply(id=att_quote))
                    quoted = True
                chain.chain.append(img)
                await sender(umo, chain)
        else:
            await sender(umo, {"text": "", "attachments": [att]})
            if att_quote:
                quoted = True
