"""Handle official QQ Linux playback links for a single revalidated group video.

QQ may identify the original HEVC file while serving a distinct H.264 MP4.
A rendition needs its own evidence. Never turn off the original's size or
checksum checks, and never open the QQ client's paths on this machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from urllib.parse import parse_qsl, urlsplit

import httpx

from . import napcat_video as nv
from . import video_decode as decoder

log = logging.getLogger("chat_dynamics.qq_playback")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.mp4", re.I)
_HEX = re.compile(r"([0-9a-f]{32})\.mp4", re.I)
_CACHE = re.compile(
    r"/(?:root|app)/\.config/QQ/nt_qq_[0-9a-f]{32}/nt_data/Video/[0-9]{4}-(?:0[1-9]|1[0-2])/Ori/([a-fA-F0-9]{32})\.mp4"
)
_SERVERS = frozenset({"multimedia.nt.qq.com.cn", "multimedia.nt.qq.com"})


def _playback(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 8192 or "\\" in url or re.search(r"[\x00-\x20\x7f]", url):
        return ""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower().removesuffix(":443") not in _SERVERS
            or parsed.path != "/download"
            or parsed.fragment
        ):
            return ""
        pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=24)
        q = dict(pairs)
        if len(pairs) != len(q) or q.get("appid") != "1415" or not 16 <= len(q.get("rkey", "")) <= 2048:
            return ""
        if (q.get("format"), q.get("orgfmt"), q.get("spec")) == ("t264", "t265", "200300"):
            return "h264"
        if q.get("format") == "origin" and q.get("spec") == "0":
            return "original"
    except (ValueError, TypeError):
        pass
    return ""


def defer_direct(part):
    """A UUID has no digest. A transcoded link does not identify the original bytes."""
    name = part.get("file")
    return bool(isinstance(name, str) and (_UUID.fullmatch(name) or _playback(part.get("url")) == "h264"))


def _cache_digest(value):
    m = _CACHE.fullmatch(value) if isinstance(value, str) and len(value) < 512 else None
    return m[1].lower() if m else ""


def candidate(part, fresh):
    name = part.get("file")
    if not isinstance(name, str) or not (_HEX.fullmatch(name) or _UUID.fullmatch(name)):
        return False
    sources = (part.get("url"), fresh.get("url"))
    if any(isinstance(u, str) and re.match(r"^[A-Za-z]:[\\/]", u) for u in sources):
        return False
    return any(_cache_digest(u) or _playback(u) for u in sources)


def check_response(headers, length, mode):
    """A QQ CDN rendition must carry matching variant, full range and byte counts."""
    spec = "200300" if mode == "h264" else "0"
    if (
        mode not in ("h264", "original")
        or length is None
        or int(length) <= 0
        or headers.get("x-spec") != spec
        or headers.get("size") != length
        or headers.get("content-range") != f"bytes 0-{int(length) - 1}/{length}"
        or headers.get("content-type", "").split(";")[0].lower() not in ("video/mp4", "application/octet-stream")
    ):
        raise nv.VideoFetchError("playback_headers")


def _fingerprint(raw):
    if (
        not raw
        or len(raw) > decoder.MAX_BYTES
        or len(raw) < 32
        or raw[4:8] != b"ftyp"
        or not 16 <= int.from_bytes(raw[:4], "big") <= min(4096, len(raw))
        or b"avc1" not in raw
        or b"moov" not in raw
        or b"mdat" not in raw
    ):
        raise nv.VideoFetchError("playback_format")
    return hashlib.sha256(raw).digest()


def _check_clip(clip, record, scope):
    if (
        str(record.get("self_id")) != scope["bot"]
        or str(record.get("real_seq")) != scope["sequence"]
        or str(record.get("message_id")) != scope["message"]
        or str(record.get("group_id")) != scope["group"]
        or str(record.get("user_id")) != scope["sender"]
        or record.get("message_type") != "group"
        or str((record.get("sender") or {}).get("user_id")) != scope["sender"]
        or clip.multiple
        or clip.denied
        or clip.focus != "video"
    ):
        raise nv.VideoFetchError("playback_identity")


def _check_metadata(part, fresh, ref, digest):
    """Match the attachment ID before accepting a new delivery URL."""
    if (
        fresh.get("file") != ref.name
        or part.get("file") != ref.name
        or nv.download_identity(part, fresh)[0] != ref.size
        or fresh.get("file_size") in ("", None)
    ):
        raise nv.VideoFetchError("wrong_file_id")
    proofs = {value for value in (digest, nv.download_identity(part, fresh)[1]) if value}
    for obj in (part, fresh):
        src = obj.get("url")
        if not src or _playback(src):
            continue
        cached = _cache_digest(src)
        if not cached:
            raise nv.VideoFetchError("invalid_qq_source")
        proofs.add(cached)
    if len(proofs) > 1:
        raise nv.VideoFetchError("wrong_file_id")
    return next(iter(proofs), "")


async def read(event, clip, first, *, refresh, download):
    """Resolve a sequence-bound video. All retries recheck the same sender and privacy rules."""
    part = clip.part
    fresh, record = first
    size = nv.download_identity(part, fresh)[0]
    name = part.get("file")
    if not size or not candidate(part, fresh):
        raise nv.VideoFetchError("invalid_qq_source")
    ref = nv.FileRef(name, size)
    scope = nv.request_scope(event, clip, record, ref)
    if not scope or event.get_platform_name() not in ("onebot", "aiocqhttp"):
        raise nv.VideoFetchError("invalid_adapter")
    bot = scope["bot"]
    socket = getattr(event.bot, "_wsr_api_clients", {}).get(bot)

    def connected():
        if (
            socket is None
            or str(getattr(socket, "headers", {}).get("X-Self-ID")) != bot
            or str(event.get_self_id()) != bot
            or event.bot._wsr_api_clients.get(bot) is not socket
        ):
            raise nv.VideoFetchError("connection_changed")

    connected()
    _check_clip(clip, record, scope)
    digest = _check_metadata(part, fresh, ref, "")
    initial = part.get("url")
    pending = []
    if _playback(initial):
        pending.append(initial)
    # The normal Linux stream works for unchanged originals. A missing path
    # or a reported size for a different rendition needs a separate CDN read.
    if _HEX.fullmatch(name) and not pending and not _playback(fresh.get("url")):
        try:
            raw = await asyncio.wait_for(nv.read_stream(event, ref, scope=scope), timeout=5)
            connected()
            return raw
        except nv.VideoFetchError as exc:
            if str(exc) not in ("napcat_download_failed", "bad_chunk", "incomplete_stream", "stream_unsupported"):
                raise
        except asyncio.TimeoutError:
            pass
    seen = set()
    first_hash = None
    confirmed_link = None
    reread = False
    reads = 0
    # The Linux client sometimes returns only a local cache path until the
    # per-message playback ticket is available. Limit both work and wall time.
    for attempt in range(21):
        connected()
        if attempt:
            await asyncio.sleep(min(0.45, 0.07 * attempt))
            result = await refresh()
            if not result:
                raise nv.VideoFetchError("source_unavailable")
            fresh, record = result
            connected()
            _check_clip(clip, record, scope)
            digest = _check_metadata(part, fresh, ref, digest)
        source = fresh.get("url")
        if _playback(source) and source not in pending and source not in seen:
            pending.append(source)
        # A freshly validated, matching cache descriptor may be the only
        # thing QQ returns on the next lookup. When it confirms the original
        # digest, re-read the signed playback bytes in a second TLS session
        # rather than requiring the client to issue another ticket.
        if (
            attempt
            and not pending
            and confirmed_link
            and not reread
            and _cache_digest(source)
            and _cache_digest(source) == digest
        ):
            reread = True
            seen.discard(confirmed_link)
            pending.append(confirmed_link)
        if not digest:
            continue
        while pending:
            url = pending.pop(0)
            mode = _playback(url)
            if not mode or url in seen:
                continue
            if reads >= 4:
                raise nv.VideoFetchError("playback_unavailable")
            seen.add(url)
            reads += 1
            try:
                data = await asyncio.wait_for(download(url, playback=mode), timeout=8)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (400, 403, 404, 408, 410, 500, 502, 503, 504):
                    raise nv.VideoFetchError("playback_http") from None
                continue
            except (httpx.RequestError, asyncio.TimeoutError, OSError):
                continue
            connected()
            if mode == "original":
                return await asyncio.to_thread(nv.verify_download, (size, digest), data)
            # Use only explicitly marked QQ t265 -> t264 playback, never an
            # unlabelled stream with a mismatching size. Require matching SHA-256
            # on two independent HTTPS connections for this revalidated message.
            value = await asyncio.to_thread(_fingerprint, data)
            if first_hash is None:
                first_hash = value
                confirmed_link = url
                del data
                continue
            if value != first_hash:
                raise nv.VideoFetchError("playback_mismatch")
            connected()
            log.info("QQ playback verified source=h264 original_bytes=%d bytes=%d", size, len(data))
            return data
    raise nv.VideoFetchError("playback_unavailable")
