"""Group configuration resolution. Never rewrite transport or cooldown UMOs."""
from __future__ import annotations

import re
from typing import Any

_GROUP = re.compile(r"([^:]+):(GroupMessage|group):([^:]+)", re.I)
_PRIVATE = re.compile(r"(?:^|:)(?:private|privatemessage|friendmessage|friend|directmessage):", re.I)
_FIELDS = ("presence_knob", "debounce_seconds", "shadow_mode")


def private_key(key: str) -> bool:
    return bool(_PRIVATE.search(key))


def memory_access_lists(config: dict) -> tuple[set[str], set[str] | None]:
    """Read Memory's session/member lists, including older text configurations."""
    def ids(raw):
        values = raw if isinstance(raw, list) else re.split("[,，;；\n]", str(raw or ""))
        return {str(v).strip() for v in values if str(v).strip()}

    denied = ids(config.get("access_control_disabled_ids"))
    allowed = ids(config.get("access_control_allowed_ids")) if config.get("access_control_whitelist_enabled") else None
    return denied, allowed


def actual_group(key: str) -> str:
    if match := _GROUP.fullmatch(key):
        raw = match[3]
        tail = raw.rsplit("_", 1)[-1]
        return tail if tail.isdigit() else raw
    return key.removeprefix("group:") if key.count(":") == 1 and key.startswith("group:") else ""


def scope_keys(group_id: str, umo: str = "") -> tuple[str, ...]:
    """Most specific first. A host session may be sender_group."""
    gid, umo = str(group_id or "").strip(), str(umo or "").strip()
    if not umo and actual_group(gid) == "*":
        return (gid,)
    if not umo and actual_group(gid):
        umo, gid = gid, actual_group(gid)
    if not gid or private_key(umo) or private_key(gid) or (umo and gid == "*"):
        return ()
    if match := _GROUP.fullmatch(umo):
        if gid != actual_group(umo):
            return ()
        return tuple(dict.fromkeys((umo, f"{match[1]}:GroupMessage:{gid}", gid, f"{match[1]}:GroupMessage:*")))
    if umo.startswith("group:") and umo != f"group:{gid}":
        return ()
    return (umo, gid) if umo and umo != gid else (gid,)


def matches(values, gid: str, umo: str) -> bool:
    return any(k in values for k in scope_keys(gid, umo))


def takeover(cfg, gid: str, private: bool, umo: str) -> tuple[bool, str]:
    if not cfg.enable:
        return False, "enable"
    if private:
        return bool(cfg.private_chat_enabled and not actual_group(umo)), "private_chat_enabled"
    keys = scope_keys(gid, umo)
    if not keys:
        return False, "invalid_scope"
    for key in keys:
        if key in cfg.exclude_groups:
            return False, "exclude_groups / " + key
    if cfg.takeover_all:
        return True, "takeover_all"
    for key in keys:
        if key in cfg.takeover_groups:
            return True, "takeover_groups / " + key
    return False, "takeover_groups"


def profile(profiles, gid: str, umo: str) -> tuple[dict, dict]:
    values, sources = {}, dict.fromkeys(_FIELDS, "全局")
    for key in reversed(scope_keys(gid, umo)):
        layer = profiles.get(key)
        if isinstance(layer, dict):
            for field in _FIELDS:
                if layer.get(field) is not None:
                    values[field], sources[field] = layer[field], key
    return values, sources


def describe(scheduler, gid: str, umo: str, private: bool) -> dict[str, Any]:
    profiles, cfg = scheduler.get_group_profiles(), scheduler.config
    keys = () if private else scope_keys(gid, umo)
    values, sources = profile(profiles, "" if private else gid, umo)
    enabled, sources["takeover"] = takeover(cfg, gid, private, umo)
    return {
        "scope_key": keys[0] if keys else "",
        "scope_chain": list(keys), "sources": sources, "takeover_enabled": enabled,
        "profile_override": profiles.get(keys[0]) if keys else None,
        **{field: values.get(field, getattr(cfg, field)) for field in _FIELDS},
    }


def write_key(scheduler, gid: str, umo: str = "") -> str:
    gid, umo = str(gid or "").strip(), str(umo or "").strip()
    key = umo or gid
    if not key or private_key(key):
        raise ValueError("私聊或空标识不支持按群操作。")
    sess = scheduler._sessions.get(key)
    row = scheduler.store.get_session(key) if sess is None else None
    bound = sess.group_id if sess else (row or {}).get("group_id")
    if (sess and sess.is_private) or (row and not bound):
        raise ValueError("私聊会话不支持按群操作。")
    actual = actual_group(key)
    if (actual and bound and actual != bound) or (umo and gid and gid not in {key, bound or actual}):
        raise ValueError("UMO 与群号不匹配。")
    if umo and actual == "*":
        raise ValueError("会话 UMO 不能包含通配符。")
    if umo and not actual and not bound:
        raise ValueError("无法确认群会话。")
    return key


def reset_key(scheduler, gid, umo):
    # Legacy hosts without an instance identifier historically edited the bare rule.
    rules = [*scheduler.get_group_profiles(), *scheduler.config.takeover_groups, *scheduler.config.exclude_groups]
    if umo == f"group:{gid}" and not any(":" in k and k != umo for k in rules) and umo not in scheduler.get_group_profiles():
        if not any(s.group_id == gid and s.umo != umo for s in scheduler._sessions.values()):
            if not scheduler.store.fetchone("SELECT 1 FROM sessions WHERE group_id=? AND umo<>?", (gid, umo)):
                return ""
    return umo


def can_participate(host, gid: str, umo: str) -> bool:
    """Older extension adapters may only implement the original one-argument interface."""
    if not scope_keys(gid, umo):
        return False
    try:
        return host.config.is_scope_enabled(gid, umo=umo, is_private=False) and not host.is_shadow_mode_for(gid, umo=umo)
    except TypeError as exc:
        if "unexpected keyword argument 'umo'" not in str(exc):
            raise
        return host.config.is_scope_enabled(gid, is_private=False) and not host.is_shadow_mode_for(gid)
