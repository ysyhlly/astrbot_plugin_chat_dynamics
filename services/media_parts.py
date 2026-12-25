"""Read message fields without invoking any media conversion or download properties."""
from __future__ import annotations

import contextlib
import json
import re

LABEL = {"file": "附件", "record": "语音", "video": "视频", "node": "合并转发", "nodes": "合并转发",
         "forward": "合并转发", "share": "链接", "json": "链接", "link": "链接"}


def clean(value, limit=800):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", " ", value[:limit])
    value = re.sub(r"(?i)(?:https?://|file:|www\.)\S+", "（链接已省略）", value)
    return " ".join(value.translate(str.maketrans("[]<>@\x60", "［］＜＞＠｀")).split())


def attr(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def parts(obj):
    fields = obj if isinstance(obj, dict) else getattr(obj, "__dict__", {})
    name = fields.get("type", type(obj).__name__)
    kind = str(getattr(name, "value", name)).lower()
    if isinstance(obj, dict) and isinstance(fields.get("data"), dict) and kind != "json":
        fields = fields["data"]
    return {"text": "plain", "audio": "record", "voice": "record"}.get(kind, kind), fields


def items(value, limit=32):
    return value[:limit] if isinstance(value, (list, tuple)) else ()


def share(part):
    data = part.get("data", part)
    if isinstance(data, str) and len(data) <= 8192:
        with contextlib.suppress(ValueError, RecursionError):
            data = json.loads(data)
    if not isinstance(data, dict):
        return ""
    meta = data.get("meta")
    if isinstance(meta, dict):
        data = next((meta[k] for k in ("news", "detail_1", "music", "detail") if isinstance(meta.get(k), dict)), data)
    return " · ".join(dict.fromkeys(v for k in ("title", "summary", "desc", "content", "description")
                                    if (v := clean(data.get(k), 280))))[:640]


def forward(part):
    todo = [(part, 0)]
    lines = []
    for _ in range(40):
        if not todo or len(lines) >= 10:
            break
        item, depth = todo.pop()
        kind, body = parts(item)
        if kind == "plain" or isinstance(item, str):
            if text := clean(item if isinstance(item, str) else body.get("text"), 160):
                lines.append(text)
        elif kind in {"share", "json", "link"}:
            lines.append(share(body)[:160])
        elif depth < 4 and (not depth or kind in {"node", "nodes", "forward"}):
            children = body.get("nodes") or body.get("content") or body.get("messages")
            if isinstance(children, str):
                children = [children]
            todo.extend((child, depth + 1) for child in reversed(items(children, 12)))
    return " ｜ ".join(lines)


def original_voice(event):
    """AstrBot can replace Record with Plain and append the transcript to message_str."""
    raw = attr(getattr(event, "message_obj", None), "raw_message")
    msg = attr(raw, "message")
    return (any(parts(x)[0] == "record" for x in items(msg, 64))
            or any(attr(msg, key) is not None for key in ("voice", "audio"))
            or any(attr(x, "voice_item") is not None for x in items(attr(raw, "item_list")))
            or str(attr(raw, "MsgType", "")).lower() == "voice"
            or any(str(attr(a, "content_type", "")).lower().startswith(("audio", "voice"))
                   for a in items(attr(raw, "attachments"))))
