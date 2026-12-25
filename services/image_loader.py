"""Resolve an AstrBot attachment using the host media API, with a local-file fallback."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import mimetypes
from pathlib import Path


def _read_local_image_sync(ref: str) -> tuple[str, str] | None:
    if ref.startswith(("http://", "https://")):
        return None
    from .image_context import _strip_file_uri
    p = Path(_strip_file_uri(ref))
    if not p.is_file() or p.stat().st_size > 18 * 1024 * 1024:
        return None
    raw = p.read_bytes()
    mime, _ = mimetypes.guess_type(str(p))
    return base64.b64encode(raw).decode("ascii"), mime or "image/jpeg"


async def _load_image_base64(ref: str) -> tuple[str, str] | None:
    if not ref:
        return None
    if ref.startswith(("data:image/", "base64://")):
        if ref.startswith("base64://"):
            return ref[9:], "image/jpeg"
        header, _, payload = ref.partition(",")
        return (payload, header[5:].split(";")[0]) if payload and header.endswith(";base64") else None
    with contextlib.suppress(ImportError):
        from astrbot.core.utils.media_utils import resolve_media_ref_to_base64_data

        media = await resolve_media_ref_to_base64_data(ref, media_type="image")
        if media is not None and getattr(media, "base64_data", None):
            return str(media.base64_data), str(getattr(media, "mime_type", None) or "image/jpeg")
    return await asyncio.to_thread(_read_local_image_sync, ref)
