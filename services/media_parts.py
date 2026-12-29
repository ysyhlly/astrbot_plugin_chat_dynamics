"""Read message fields without invoking any media conversion or download properties."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from typing import Any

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


_FORWARD_MAX_DEPTH = 8
_FORWARD_MAX_NODES = 2048
FORWARD_MAX_CHARS = 64000
_TRUNCATED = " [合并转发内容已截断]"


def _node_author(body):
    for row in (body, body.get("sender")):
        if isinstance(row, dict):
            for key in ("name", "nickname", "card", "user_name", "sender_name"):
                if name := clean(row.get(key), 120):
                    return name
    return ""


def _node_children(body):
    # NapCat uses message on each row. AstrBot's Node and Nodes expose content and nodes.
    children = body.get("nodes") or body.get("content") or body.get("messages") or body.get("message")
    if isinstance(children, (dict, str)):
        return [children]
    return children if isinstance(children, (list, tuple)) else ()


def reply_forwards(message_parts, depth=0):
    """Only follow actual Reply components, never IDs in a quote's plain text."""
    result = []
    for kind, body in message_parts:
        if kind != "reply" or depth >= _FORWARD_MAX_DEPTH:
            continue
        for child in items(body.get("chain"), 64):
            segment = parts(child)
            if segment[0] in {"forward", "node", "nodes"}:
                result.append(segment)
            elif segment[0] == "reply":
                result.extend(reply_forwards([segment], depth + 1))
    return result


def placeholder_reply(message_parts):
    replies = [body for kind, body in message_parts if kind == "reply"]
    if len(replies) != 1:
        return None
    body = replies[0]
    chain = body.get("chain") or ()
    if len(chain) == 1:
        kind, part = parts(chain[0])
        if kind != "plain":
            return None
        marker = part.get("text")
    elif not chain:
        marker = body.get("message_str") or body.get("text")
    else:
        return None
    if str(marker or "").strip() in {"[合并转发]", "[聊天记录]", "[转发消息]", "[合并转发消息]"}:
        return body
    return None


async def recover_forward(event, reply, fields, scope):
    """Resolve a typed quote only, with the same account, peer, message and author."""
    from .astra_vision import matches_session

    umo, group, sender = scope
    account = str(getattr(event, "get_self_id", lambda: "")() or "")
    source = str(reply.get("id") or reply.get("message_id") or "")
    author = str(reply.get("sender_id") or reply.get("qq") or "")
    bot = getattr(event, "bot", None)
    call = getattr(bot, "call_action", None) or getattr(getattr(bot, "api", None), "call_action", None)
    if (not account or not author or not callable(call) or not re.fullmatch(r"-?\d{1,20}", source)
            or not matches_session(umo, group, sender, event) or (not group and author != sender)
            or getattr(event, "get_platform_name", lambda: "")() not in ("aiocqhttp", "onebot")
            or source != str(fields.get("reply_to_id")) or author != str(fields.get("reply_sender_id"))):
        return None
    result = await call(action="get_msg", self_id=account, message_id=int(source))
    if not isinstance(result, dict) or result.get("status", "ok") != "ok" or result.get("retcode", 0) != 0:
        return None
    data = result.get("data", result)
    if (not isinstance(data, dict) or not matches_session(umo, group, sender, event)
            or str(event.get_self_id()) != account or str(data.get("self_id", account)) != account
            or str(data.get("message_id")) != source or str(data.get("group_id") or "") != group
            or data.get("message_type") != ("group" if group else "private")
            or str(attr(data.get("sender"), "user_id")) != author or str(data.get("user_id", author)) != author):
        return None
    nodes = data.get("message")
    if not isinstance(nodes, (list, tuple)) or len(nodes) > 64:
        return None
    matches = [seg for node in nodes if (seg := parts(node))[0] in {"forward", "node", "nodes"}]
    return matches[0] if len(matches) == 1 else None


def _segment_text(kind, body):
    if kind in {"share", "link", "json"}:
        return share(body)
    if kind in {"image", "record", "video", "file", "face"}:
        label = {"image": "图片", "face": "表情"}.get(kind, LABEL.get(kind))
        return clean(body.get("summary") or body.get("text"), 4096) or f"[{label}]"
    if kind == "forward" and not body.get("text"):
        return "[合并转发]"
    return clean(body.get("text"), FORWARD_MAX_CHARS + 1)


def forward(part: Any) -> str:
    """Render inline and fetched nodes in the same order with one shared text budget."""
    pending = [(part, 0, "")]
    lines = []
    used = 0
    for _ in range(_FORWARD_MAX_NODES):
        if not pending:
            break
        item, depth, author = pending.pop()
        kind, body = parts(item)
        children = _node_children(body) if kind not in {"share", "link", "json", "plain"} else ()
        if children and depth < _FORWARD_MAX_DEPTH:
            author = _node_author(body) or author
            pending.extend((child, depth + 1, author) for child in reversed(children[:_FORWARD_MAX_NODES]))
            continue
        if children:
            text = "[合并转发嵌套层级已截断]"
        elif isinstance(item, str):
            text = clean(item, FORWARD_MAX_CHARS + 1)
        else:
            text = _segment_text(kind, body)
        if text:
            line = f"{author}: {text}" if author else text
            used += len(line) + (3 if lines else 0)
            lines.append(line)
            if used >= FORWARD_MAX_CHARS:
                break
    rendered = " ｜ ".join(lines)
    if pending or used > FORWARD_MAX_CHARS:
        return rendered[:FORWARD_MAX_CHARS].rstrip() + _TRUNCATED
    return rendered


async def _fetch_forward(event, message_id):
    bot = getattr(event, "bot", None)
    call = getattr(bot, "call_action", None) or getattr(getattr(bot, "api", None), "call_action", None)
    if not callable(call):
        return ""
    account = str(getattr(event, "get_self_id", lambda: "")() or "")
    routing = {"self_id": account} if account else {}
    # AstrBot and OneBot implementations accept different names for the same resource ID.
    for key in ("message_id", "id"):
        try:
            reply = await call(action="get_forward_msg", **routing, **{key: message_id})
        except asyncio.TimeoutError:
            raise
        except Exception:
            continue
        if not isinstance(reply, dict) or reply.get("retcode", 0) != 0 or reply.get("status", "ok") != "ok":
            continue
        data = reply.get("data", reply)
        if isinstance(data, dict):
            if account and str(data.get("self_id", account)) != account:
                return ""
            data = _node_children(data)
        if isinstance(data, (list, tuple)) and data:
            return forward({"nodes": data})
    return ""


async def forward_text(event: Any, part: Any, *, cache: dict[str, str] | None = None, timeout=8.0) -> str:
    """Fetch only a missing Forward. A Node ID identifies a different kind of resource."""
    kind, body = parts(part)
    resource = body.get("id") or body.get("message_id")
    if kind not in {"forward", "dict"} or not resource or _node_children(body):
        return forward(part)
    message_id = str(resource).strip()
    if cache is None:
        cache = {}
    if message_id not in cache:
        cache[message_id] = ""
        if message_id and timeout > 0:
            with contextlib.suppress(Exception):
                cache[message_id] = await asyncio.wait_for(_fetch_forward(event, message_id), timeout)
    return cache[message_id] or forward(part) or "[合并转发]"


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
