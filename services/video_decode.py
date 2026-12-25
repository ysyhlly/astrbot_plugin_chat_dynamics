"""Bounded, seekable QQ video decoding. Neither the file name nor a network URL reaches FFmpeg."""

from __future__ import annotations

import base64
import io
import json
import math
import shutil
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass

from PIL import Image

MAX_BYTES = 32 * 1024 * 1024
MAX_SECONDS = 120
MAX_FRAMES = 12
_MAX_PIXELS = 4096 * 2160
_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi"
_RATE = 16000


class LimitExceeded(ValueError):
    """Attachment is too large or too long for a single group reply."""


@dataclass(frozen=True, repr=False)
class Sample:
    frames: tuple[str, ...]
    audio: str
    seconds: float
    has_sound: bool


def _invoke(file, tool, *args, seconds):
    # A regular file as stdin allows seeking to a trailing MP4 moov box. Only
    # the inherited descriptor is readable. Disable file/network demuxer URLs.
    exe = shutil.which(tool)
    if not exe or not sys.platform.startswith("linux"):
        raise RuntimeError("Video decoder unavailable")
    command = [exe, "-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "fd",
               "-format_whitelist", _FORMATS, "-probesize", "4194304", "-analyzeduration", "3000000"]
    if tool == "ffmpeg":
        command.extend(["-nostdin", "-threads", "2", "-filter_threads", "1", "-max_pixels", str(_MAX_PIXELS)])
    if prefix := shutil.which("prlimit"):
        command = [prefix, "--as=1073741824", "--cpu=12", "--", *command]
    file.seek(0)
    return subprocess.run([*command, "-i", "fd:", *args], stdin=file, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=seconds, check=True, env={"LANG": "C", "OPENBLAS_NUM_THREADS": "1"}).stdout


def _frames(file, seconds, width, height):
    # Sample the whole clip, including the end. Portrait video keeps its aspect ratio.
    count = min(MAX_FRAMES, max(3, math.ceil(seconds / 2.5)))
    w, h = (672, 384) if width >= height else (384, 672)
    rate = count / seconds
    filt = (f"fps=fps={rate:.8f}:start_time=0:round=near,scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    raw = _invoke(file, "ffmpeg", "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1",
                  "-vf", filt, "-frames:v", str(count), "-threads", "1", "-pix_fmt", "rgb24",
                  "-f", "rawvideo", "pipe:1", seconds=12)
    size = w * h * 3
    if not raw or len(raw) % size or len(raw) > size * count:
        raise ValueError("No usable video samples")
    frames = []
    for pos in range(0, len(raw), size):
        with Image.frombytes("RGB", (w, h), raw[pos:pos + size]) as img:
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=86)
            frames.append("data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"))
    return tuple(frames)


def _audio(file, seconds):
    pcm = _invoke(file, "ffmpeg", "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1",
                  "-t", str(min(seconds, MAX_SECONDS)), "-ac", "1", "-ar", str(_RATE), "-f", "s16le",
                  "pipe:1", seconds=6)
    if not pcm or len(pcm) > _RATE * 2 * MAX_SECONDS:
        return ""
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setparams((1, 2, _RATE, 0, "NONE", ""))
        f.writeframes(pcm)
    return "data:audio/wav;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def decode(data, *, sound):
    if not data:
        raise ValueError("Empty video")
    if len(data) > MAX_BYTES:
        raise LimitExceeded("size")
    with tempfile.TemporaryFile() as file:
        file.write(data)
        file.flush()
        meta = json.loads(_invoke(file, "ffprobe", "-show_entries",
                                  "format=duration:stream=codec_type,width,height,duration:stream_disposition=attached_pic",
                                  "-of", "json", seconds=4))
        streams = meta.get("streams", ())
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        w, h = video.get("width", 0), video.get("height", 0)
        if (not 0 < w <= 4096 or not 0 < h <= 4096 or w * h > _MAX_PIXELS
                or video.get("disposition", {}).get("attached_pic")):
            raise ValueError("Invalid video stream")
        seconds = float(meta.get("format", {}).get("duration") or video.get("duration") or 0)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Invalid duration")
        if seconds > MAX_SECONDS:
            raise LimitExceeded("duration")
        frames = _frames(file, seconds, w, h)
        has_sound = any(s.get("codec_type") == "audio" for s in streams)
        audio = ""
        if sound and has_sound:
            try:
                audio = _audio(file, seconds)
            except (OSError, subprocess.SubprocessError, ValueError):
                pass  # An undecodable soundtrack must be reported as unavailable to the reader.
        return Sample(frames, audio, seconds, has_sound)
