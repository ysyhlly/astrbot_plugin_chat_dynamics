"""Keep only the authorized image source when a turn contains several media types."""

from __future__ import annotations

import re

from .image_context import resolve_attachment_ref

_PICTURE = re.compile(r"截图|图片|照片|相片|表情包|(?:看|读|识|新|旧|的|张)图|图[上中里]|screenshot|photo|image", re.I)
_CLIP = re.compile(r"视频|短片|录像|片段|音轨|原声|音频|声音|听听|画面|video|clip", re.I)
_QUOTED = re.compile(r"引用(?![了着])|回复[的里]|原消息|旧(?:图|视频)|上(?:一)?(?:张图|段视频|条消息|个视频|个短片)")
_CURRENT = re.compile(r"当前|新发|刚(?:刚|才)?[发传贴]|新(?:图|视频)|本条|这次发")
_IGNORE_CLIP = re.compile(
    r"(?:别|不要|不用|无需|不必|不)(?:再)?(?:看|分析|听|读)(?:我?引用的?|刚发的|旧|这个|那个|这段|那段)?"
    r"(?:视频|短片|录像|音频|声音|音轨)(?=[了吧啦，,。；;！？!?\s]|$)"
)


def without_clip_refusal(text):
    """Remove just the video-specific opt-out, leaving other privacy requirements intact."""
    return _IGNORE_CLIP.sub("，", text)


def video_target(text, images, videos):
    """Return (kind, origin). Neither an incidental video nor a quote preview is a request."""
    if not images and len(videos) == 1:
        return "video", next(iter(videos))
    # Only the live speaker's plain words can select a media source.
    words = text.replace("[图片]", "").replace("[视频]", "")
    if _PICTURE.search(words):
        words = without_clip_refusal(words)
    picture, clip = bool(_PICTURE.search(words)), bool(_CLIP.search(words))
    if not picture and not clip:
        picture = bool(re.search(r"[这那]张(?!票|桌|纸|卡|床|椅|券)", words))
        clip = bool(re.search(r"[这那]段(?!话|文字|代码)", words))
    old, new = bool(_QUOTED.search(words)), bool(_CURRENT.search(words))
    choices = {("image", src) for src in images} | {("video", src) for src in videos}
    if (picture and clip) or (old and new):
        return "clarify", ""
    if picture or clip:
        choices = {pair for pair in choices if pair[0] == ("image" if picture else "video")}
    if (picture or clip) and not old and not new and len(choices) > 1:
        new = bool(re.search(r"这(?:条|次|张|段)", words))
    if old or new:
        choices = {pair for pair in choices if pair[1] == ("quoted" if old else "current")}
    if len(choices) == 1:
        return next(iter(choices))
    return ("clarify", "") if images else ("multiple", "")


def batch_target(ctx, batch, clip):
    """A question and a new image can arrive after a quote in the same debounced reply."""
    ic = ctx.extra.get("_image_context") or {}
    if ic.get("missing_quote") and _PICTURE.search(ctx.trigger_text) and not _CLIP.search(ctx.trigger_text):
        return "quoted", None
    if clip.focus != "video" or clip.multiple:
        return clip.focus, clip.image_refs
    images = {src for src in ("current", "quoted") if ic.get(src + "_anchors")}
    if not images:
        return clip.focus, clip.image_refs
    origin = "current" if clip.source == clip.message_id else "quoted"
    kind, chosen = video_target(ctx.trigger_text, images, {origin})
    if kind != "image":
        return kind, None
    if chosen == "quoted":
        return chosen, None
    refs = frozenset(
        ref for item in batch.target_items if item.user_id == ctx.sender_id
        for image in getattr(item, "image_attachments", ()) or () if (ref := resolve_attachment_ref(image))
    )
    return chosen, refs


def event_images(fields, parts):
    """Snapshot the current event before the scheduler concatenates adjacent attachments."""
    images = fields.get("image_attachments")
    if images is None:
        images = [
            {"file_path": p.get("file") or p.get("path"), "url": p.get("url"),
             "bytes": p.get("data"), "base64": p.get("base64")}
            for kind, p in parts if kind == "image"
        ]
    return frozenset(ref for item in images if (ref := resolve_attachment_ref(item)))


def focus_images(ctx, origin, *, allowed_refs=None, message_id="", explicit=False):
    """Only narrow an existing selection. Never restore a blocked or missing attachment."""
    extra = ctx.extra
    ic = extra.get("_image_context") or {}
    if ic.get("blocked") or ic.get("missing_quote"):
        return False
    items = extra.get("image_attachments") or []
    key = origin + "_anchors"
    if ic:
        tags = ic.get(key) or ()
        if ic.get("attached_count") != len(items):
            items = []
        items = [item for i, item in enumerate(items, 1) if f"#{i}" in tags]
    elif origin == "quoted":
        items = extra.get("reply_image_attachments") or []
    if message_id:
        items = [i for i in items if isinstance(i, dict) and i.get("umo", ctx.umo) == ctx.umo
                 and str(i.get("msg_id") or message_id) == message_id
                 and str(i.get("user_id") or ctx.sender_id) == ctx.sender_id]
    if allowed_refs is not None:
        items = [i for i in items if resolve_attachment_ref(i) in allowed_refs]
    extra["image_attachments"] = items
    extra["reply_image_attachments"] = items if origin == "quoted" else []
    extra["_image_context"] = {
        "local_vision": ic.get("local_vision", True),
        "attached_count": len(items),
        "current_anchors": [], "quoted_anchors": [],
        "history_requested": False, "has_inspectable": False,
        "explicit_image_reference": explicit or ic.get("explicit_image_reference", False),
        "text_takes_priority": not explicit and ic.get("text_takes_priority", False),
    }
    extra["_image_context"][key] = [f"#{i}" for i in range(1, len(items) + 1)]
    return bool(items)
