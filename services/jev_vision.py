"""Ephemeral thumbnails for local System One decisions."""
from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

from ..store.image_store import _download_image_sync
from .image_context import resolve_attachment_ref
from .image_intent import images_disabled, shield_incoming

MAX_BYTES = 12 * 1024 * 1024


def decision_images(tuning, plan, node, dag, inp):
    if images_disabled(tuning) or node.metadata.get("image_blocked"):
        return []
    current = [att for item in plan.target_items if item.user_id == inp.user_id
               for att in item.image_attachments or ()]
    parent = dag.quoted(node) if node.reply_to_id else None
    quoted = inp.metadata.get("reply_image_attachments")
    if not quoted and parent and parent.msg_id == node.reply_to_id:
        quoted = parent.metadata.get("image_attachments")
    if not current and not quoted:
        return []
    meta = {**inp.metadata, "image_attachments": current, "reply_image_attachments": quoted}
    if shield_incoming(tuning, inp.text, meta, parent):
        return []
    return [("current", att) for att in current] + [("quote", att) for att in quoted or ()]


def _thumbnail(ref: str) -> str:
    from PIL import Image, ImageOps

    if ref.startswith(("http://", "https://")):
        raw, _ = _download_image_sync(ref, max_bytes=MAX_BYTES, timeout=1.5)
    elif ref.startswith(("data:image/", "base64://")):
        encoded = ref[9:] if ref.startswith("base64://") else ref.partition(",")[2]
        if len(encoded) > MAX_BYTES * 4 // 3:
            raise ValueError("Image too large")
        raw = base64.b64decode(encoded, validate=True)
    else:
        with Path(ref).open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Image too large")
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 24_000_000:
            raise ValueError("Image resolution too high")
        image.thumbnail((512, 512))
        frame = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGB", frame.size, "white")
        canvas.paste(frame, mask=frame.getchannel("A"))
        output = io.BytesIO()
        canvas.save(output, "JPEG", quality=82)
        return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


async def prepare_images(attachments):
    refs = {}
    for source, attachment in attachments:
        ref = resolve_attachment_ref(attachment)
        if ref:
            refs.setdefault(ref, source)
        if len(refs) == 2:
            break
    results = await asyncio.gather(*(asyncio.to_thread(_thumbnail, ref) for ref in refs), return_exceptions=True)
    pairs = [(source, result) for source, result in zip(refs.values(), results, strict=True) if isinstance(result, str)]
    return [source for source, _ in pairs], [image for _, image in pairs]
