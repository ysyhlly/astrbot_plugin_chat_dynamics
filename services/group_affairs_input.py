"""Validate sender text against every available message chain."""

import re


def admin(event):
    check = getattr(event, "is_admin", None)
    if not callable(check):
        return False
    try:
        return check() is True
    except (AttributeError, PermissionError, TypeError):
        return False


def _quoted(event):
    obj = getattr(event, "message_obj", None)
    if any(
        _field(src, k)
        for src in (obj, event)
        for k in ("reply_to_id", "reply_to_message_id", "reply", "quote", "reply_sender_id")
        if not callable(_field(src, k))
    ):
        return True
    get = getattr(event, "get_messages", None)
    parts = get() if callable(get) else getattr(obj, "message", ())
    for part in parts or ():
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", "")
        if type(part).__name__.lower() in ("reply", "quote", "forward", "node") or str(kind).lower().split(".")[-1] in (
            "reply",
            "quote",
            "forward",
            "node",
        ):
            return True
    return False


def _field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def direct(event, text, command, names, label):
    if _quoted(event):
        return False
    obj = getattr(event, "message_obj", None)
    raw = _field(obj, "raw_message")
    for src in (event, obj, raw):
        if any(_field(src, k) for k in ("forward_id", "is_forwarded", "quoted_message", "reply_to", "quote_id", "reply_to_id")):
            return False
    # Never accept a command extracted from a mixed, forwarded or quoted chain.
    chains = [
        getattr(event, "get_messages", lambda: None)(),
        _field(obj, "message"),
        _field(raw, "message"),
        raw if isinstance(raw, (list, str)) else None,
    ]
    if command:
        chains.append(getattr(event, "message_str", None))
    for chain in chains:
        if isinstance(chain, str) and chain.strip():
            chain = [chain]
        if not isinstance(chain, (list, tuple)):
            continue
        fragments = []
        for part in chain:
            kind = str(_field(part, "type") or type(part).__name__).lower().split(".")[-1]
            if kind == "at" and str(_field(part, "qq") or _field(_field(part, "data"), "qq") or "") == str(
                getattr(event, "get_self_id", lambda: None)()
            ):
                continue
            if kind not in ("plain", "text", "str"):
                return False
            value = part if isinstance(part, str) else _field(part, "text") or _field(_field(part, "data"), "text")
            if value:
                if not isinstance(value, str):
                    return False
                fragments.append(value)
        if chain and not fragments:
            return False
        if fragments:
            original = "".join(fragments).strip()
            if command:
                original = re.sub(rf"^/?{label}(?:\s+|$)", "", original)
            elif any(
                name and original.casefold().startswith(name.casefold()) and original[len(name) :].lstrip("，,、:： ") == text
                for name in names or ()
            ):
                continue
            if original != text:
                return False
    return True
