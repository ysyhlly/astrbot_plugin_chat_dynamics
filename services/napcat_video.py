"""Fetch one verified OneBot QQ video via NapCat's existing reverse WebSocket.

A Windows QQ path is metadata, never a path to open in the container. There
is no second listener, global monkey patch or privileged WebUI credential.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass
from pathlib import PureWindowsPath

from . import video_decode as decoder

_NAME = re.compile(r"([a-fA-F0-9]{32})\.(?:mp4|m4v|mov|webm|mkv|avi)", re.I)
_CHUNK = 256 * 1024
_ORIGINS = frozenset(("cache", "requested", "direct", "delayed", "original", "history", "h264", "h265", "visit", "model"))
log = logging.getLogger("chat_dynamics.napcat_video")


class VideoFetchError(ValueError):
    """Expose a stable reason code only. No QQ IDs, paths or API response bodies."""


@dataclass(frozen=True, repr=False)
class FileRef:
    name: str
    size: int


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[0-9]{1,12}", str(value)):
        raise VideoFetchError("invalid_size")
    return int(value)


def checked_ref(original, refreshed):
    """Require the exact filename from the original segment and a fresh, scope-checked get_msg."""
    name = refreshed.get("file")
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name != original.get("file"):
        raise VideoFetchError("unknown_file_id")
    for part in (original, refreshed):
        path = part.get("url")
        if path and not str(path).startswith(("https://", "http://")):
            if (not isinstance(path, str) or len(path) > 1024 or ".." in PureWindowsPath(path).parts
                    or PureWindowsPath(path).name.casefold() != name.casefold()):
                raise VideoFetchError("wrong_file_id")
    size = _number(refreshed.get("file_size"))
    if not size or (original.get("file_size") not in (None, "") and _number(original["file_size"]) != size):
        raise VideoFetchError("invalid_size")
    if size > decoder.MAX_BYTES:
        raise decoder.LimitExceeded("size")
    return FileRef(name, size)


def request_scope(event, clip, original, ref):
    """Bind the optional Windows reader to precisely one revalidated group video."""
    bot = str(event.get_self_id())
    seq = str(original.get("real_seq") or "")
    if (bot != "2238386132" or not re.fullmatch(r"[1-9][0-9]{0,19}", seq)
            or not all(re.fullmatch(r"[1-9][0-9]{0,19}", v) for v in (clip.scope[1], clip.author, clip.source))
            or int(clip.source) > 0x7fffffff
            or not ref.name.lower().endswith(".mp4")):
        return None
    return {"v": 1, "bot": bot, "message": clip.source, "group": clip.scope[1],
            "sender": clip.author, "sequence": seq, "size": ref.size}


def download_identity(*parts):
    """QQ links may omit one or both identity fields. Never lose known constraints on refresh."""
    sizes, digests, names = set(), set(), set()
    for part in parts:
        if part.get("file_size") not in (None, ""):
            size = _number(part["file_size"])
            if size > decoder.MAX_BYTES:
                raise decoder.LimitExceeded("size")
            if size <= 0:
                raise VideoFetchError("invalid_size")
            sizes.add(size)
        name = part.get("file")
        if isinstance(name, str) and (match := _NAME.fullmatch(name)):
            names.add(name)
            digests.add(match[1].lower())
        for field in ("file_md5", "md5"):
            value = part.get(field)
            if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{32}", value):
                digests.add(value.lower())
    if len(sizes) > 1 or len(digests) > 1 or len(names) > 1:
        raise VideoFetchError("wrong_file_id")
    return next(iter(sizes), None), next(iter(digests), None)


def verify_download(identity, raw):
    size, digest = identity
    # The QQ filename contains the spool's content MD5. This is a file identity
    # check in addition to bot/group/author/message selection, not authentication.
    if not raw or (size is not None and len(raw) != size):
        raise VideoFetchError("length_mismatch")
    if len(raw) > decoder.MAX_BYTES:
        raise decoder.LimitExceeded("size")
    if digest and hashlib.md5(raw, usedforsecurity=False).hexdigest() != digest:
        raise VideoFetchError("content_mismatch")
    return bytes(raw)


def verify(ref, raw):
    return verify_download((ref.size, ref.name[:32].lower()), raw)


def inline(ref, data):
    """Support installations that already return base64, without changing their settings."""
    if not isinstance(data, dict) or not data.get("base64"):
        return None
    if data.get("file_name", ref.name) != ref.name or _number(data.get("file_size", ref.size)) != ref.size:
        raise VideoFetchError("wrong_file_id")
    encoded = data["base64"]
    if not isinstance(encoded, str) or len(encoded) != 4 * ((ref.size + 2) // 3):
        raise VideoFetchError("bad_encoding")
    try:
        return verify(ref, base64.b64decode(encoded, validate=True))
    except binascii.Error:
        raise VideoFetchError("bad_encoding") from None


class _Receiver:
    """aiocqhttp 1.4.x ResultStore.add sends each matching response to set_result."""

    def __init__(self, ref, echo):
        self.ref = ref
        self.echo = echo
        self.result = asyncio.get_running_loop().create_future()
        self.buf = bytearray()
        self.index = 0
        self.started = False
        self.origin = "onebot"

    def set_result(self, packet):
        if self.result.done():
            return
        try:
            self._accept(packet)
        except VideoFetchError as exc:
            self.result.set_exception(exc)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.result.set_exception(VideoFetchError("bad_chunk"))

    def _accept(self, packet):
        if packet.get("echo") != self.echo:
            return
        if packet.get("status") != "ok" or packet.get("retcode") != 0:
            if packet.get("retcode") == 1404:
                raise VideoFetchError("stream_unsupported")
            raise VideoFetchError("napcat_download_failed")
        item = packet["data"]
        kind = item["data_type"]
        if kind == "file_info" and not self.started:
            if (item.get("file_name") != self.ref.name or _number(item["file_size"]) != self.ref.size
                    or _number(item["chunk_size"]) != _CHUNK):
                raise VideoFetchError("wrong_header")
            self.started = True
            if "anan_source" in item:
                if not isinstance(item["anan_source"], str) or item["anan_source"] not in _ORIGINS:
                    raise VideoFetchError("wrong_header")
                self.origin = item["anan_source"]
            return
        if not self.started:
            raise VideoFetchError("missing_header")
        if kind == "file_chunk":
            n = _number(item["size"])
            enc = item["data"]
            if (self.index != _number(item["index"]) or not 0 < n <= _CHUNK or not isinstance(enc, str)
                    or n != min(_CHUNK, self.ref.size - len(self.buf))
                    or len(enc) != 4 * ((n + 2) // 3) or len(self.buf) + n > self.ref.size
                    or self.index >= (self.ref.size + _CHUNK - 1) // _CHUNK):
                raise VideoFetchError("bad_chunk")
            block = base64.b64decode(enc, validate=True)
            if len(block) != n:
                raise VideoFetchError("bad_chunk")
            self.buf.extend(block)
            self.index += 1
            return
        if (kind != "file_complete" or _number(item["total_chunks"]) != self.index
                or _number(item["total_bytes"]) != self.ref.size or len(self.buf) != self.ref.size):
            raise VideoFetchError("incomplete_stream")
        self.result.set_result(self.buf)


async def read_stream(event, ref, *, scope=None):
    """Use a private, unguessable echo for this transfer and release it on every exit.

    CQHttp.call_action returns only the first response, while NapCat sends a header,
    many chunks, then a completion record. Don't replace the app's receive loop.
    """
    try:
        from aiocqhttp.api_impl import ResultStore
    except ImportError:
        raise VideoFetchError("stream_unavailable") from None

    bot_id = str(event.get_self_id())
    ws = getattr(event.bot, "_wsr_api_clients", {}).get(bot_id)
    futures = getattr(ResultStore, "_futures", None)
    if (not isinstance(futures, dict) or ws is None or str(getattr(ws, "headers", {}).get("X-Self-ID")) != bot_id
            or not _NAME.fullmatch(ref.name) or not 0 < ref.size <= decoder.MAX_BYTES):
        raise VideoFetchError("stream_unavailable")
    # Keep well outside the client's positive counter and inside JS safe integers.
    seq = -secrets.randbelow(2**51) - 1
    if seq in futures:
        raise VideoFetchError("stream_busy")
    echo = {"seq": seq, "video": secrets.token_hex(12)}
    receiver = _Receiver(ref, echo)
    futures[seq] = receiver
    try:
        params = {"file": ref.name, "chunk_size": _CHUNK}
        if scope:
            params["anan_video"] = scope
        await ws.send(json.dumps({"action": "download_file_stream", "params": params, "echo": echo}))
        buf = await asyncio.wait_for(receiver.result, timeout=24 if scope else 12)
        if str(event.get_self_id()) != bot_id or event.bot._wsr_api_clients.get(bot_id) is not ws:
            raise VideoFetchError("connection_changed")
        data = await asyncio.to_thread(verify, ref, buf)
        log.info("napcat_video source=%s verified_bytes=%d chunks=%d", receiver.origin, len(data), receiver.index)
        return data
    finally:
        if futures.get(seq) is receiver:
            futures.pop(seq)
        if not receiver.result.done():
            receiver.result.cancel()
        elif not receiver.result.cancelled():
            receiver.result.exception()
