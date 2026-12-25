"""Bounded decoding of event-owned bytes. Never pass an incoming path to a decoder."""
from __future__ import annotations

import base64
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import time
import wave
from pathlib import Path

MIB = 1024 * 1024
LIMIT = {"file": 3 * MIB, "record": 6 * MIB, "video": 16 * MIB}
SECONDS = 45


def host_bytes(part, owned, limit):
    # Component fields alone cannot authorize a path, even inside AstrBot temp.
    if not owned:
        return b""
    from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

    return _read_owned(part, owned, limit, Path(get_astrbot_temp_path()).resolve(strict=True))


def _read_owned(part, owned, limit, root):
    for key in ("file_", "file", "path"):
        raw = part.get(key)
        if not isinstance(raw, str) or len(raw) > 1024 or raw.startswith(("//", "\\\\")):
            continue
        if raw not in owned:
            continue
        path = Path(raw)
        if not path.is_absolute() or path.parent != root or ":" in path.name or ".." in path.parts:
            continue
        if os.name == "nt" and (os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved()):
            continue
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or abs(time.time() - info.st_mtime) > 300):
            continue
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            if os.path.samestat(info, os.fstat(fd)):
                return stream.read(limit + 1)
    return b""


def payload(part, owned, kind, *, max_bytes=None):
    limit = LIMIT[kind] if max_bytes is None else max_bytes
    for key in ("data", "file_", "file", "bytes"):
        raw = part.get(key)
        if isinstance(raw, bytes):
            return raw if len(raw) <= limit else b""
        if isinstance(raw, str) and raw.startswith("base64://"):
            if len(raw) > 9 + 4 * ((limit + 2) // 3):
                return b""
            data = base64.b64decode(raw[9:], validate=True)
            return data if len(data) <= limit else b""
    data = host_bytes(part, owned, limit)
    return data if len(data) <= limit else b""


def _pipe(args, data, timeout=4):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.stdout


_PDF = """
import io, sys
if sys.platform.startswith("linux"):
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (256*1024**2, 256*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (2, 3))
sys.path.insert(0, sys.argv[1])
from pypdf import PdfReader
reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()), strict=True)
if not reader.is_encrypted:
    for n in range(min(4, len(reader.pages))):
        sys.stdout.buffer.write((reader.pages[n].extract_text()[:1400] + "\\n").encode("utf-8"))
"""


def document(data, name):
    if data.startswith(b"%PDF-"):
        spec = importlib.util.find_spec("pypdf")
        if not spec or not spec.origin:
            return ""
        root = str(Path(spec.origin).resolve().parent.parent)
        return _pipe([sys.executable, "-I", "-B", "-c", _PDF, root], data, 3).decode("utf-8")[:1800]
    if len(data) > 256 * 1024 or b"\0" in data or not isinstance(name, str):
        return ""
    if name[-12:].lower().endswith((".txt", ".md", ".csv", ".tsv", ".log", ".json", ".rst", ".srt")):
        return data.decode("utf-8-sig")[:1800]
    return ""


def _ffmpeg(data, *options):
    exe = shutil.which("ffmpeg")
    if not exe:
        from imageio_ffmpeg import get_ffmpeg_exe
        exe = get_ffmpeg_exe()
    return _pipe([exe, "-nostdin", "-v", "error", "-max_alloc", "33554432", "-threads", "1",
                  "-filter_threads", "1", "-protocol_whitelist", "pipe", "-format_whitelist",
                  "mov,matroska,webm,wav,ogg,mp3,aac,amr,flac,avi,mov,mp4,m4a,3gp,3g2,mj2",
                  "-probesize", "1048576", "-analyzeduration", "2000000", "-i", "pipe:0",
                  "-sn", "-dn", "-map_metadata", "-1", *options, "pipe:1"], data)


def audio(data):
    """Normalize only the first 45 seconds. Never send the container to STT."""
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        with wave.open(io.BytesIO(data)) as src:
            rate, channels, width = src.getframerate(), src.getnchannels(), src.getsampwidth()
            if not 8000 <= rate <= 48000 or channels > 2 or width > 2:
                return b"", ""
            pcm = src.readframes(rate * SECONDS)
    else:
        rate, channels, width = 16000, 1, 2
        pcm = _ffmpeg(data, "-vn", "-t", str(SECONDS), "-ac", "1", "-ar", "16000", "-f", "s16le")
    if not pcm:
        return b"", ""
    dest = io.BytesIO()
    with wave.open(dest, "wb") as out:
        out.setparams((channels, width, rate, 0, "NONE", ""))
        out.writeframes(pcm)
    duration = len(pcm) / (channels * width * rate)
    return dest.getvalue(), f"已读取音轨 {duration:.1f} 秒"


def frames(data):
    """Three fixed-size RGB samples. Report coarse local observations even without a VLM."""
    from PIL import Image, ImageStat
    raw = _ffmpeg(data, "-an", "-t", "12", "-vf",
                  "fps=1/4:start_time=0:round=up,scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
                  "-frames:v", "3", "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo")
    size = 320 * 180 * 3
    refs, levels = [], []
    for offset in range(0, min(len(raw), 3 * size) - size + 1, size):
        frame = Image.frombytes("RGB", (320, 180), raw[offset:offset + size])
        mean = ImageStat.Stat(frame.convert("L")).mean[0]
        levels.append("偏暗" if mean < 70 else "偏亮" if mean > 170 else "中等")
        buf = io.BytesIO()
        frame.save(buf, "JPEG", quality=82)
        refs.append("base64://" + base64.b64encode(buf.getvalue()).decode("ascii"))
    return refs, ("抽帧亮度依次为" + "、".join(levels)) if levels else ""
