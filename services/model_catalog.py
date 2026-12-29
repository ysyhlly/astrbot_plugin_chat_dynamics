"""Metadata-only introspection. A loopback proxy alone does not establish model locality."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from ..sdk import model_profiles as profiles
from . import astra_vision, onboarding
from . import host_providers as hp
from .host_knowledge import local_provider
from .local_tasks import local_endpoint
from .vision_route import image_support

_POOLS = ("chat", "decision", "embedding", "rerank")
_PRIVATE = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://|[?&#]|(?:^|[/\s])(?:sk-[a-z0-9_-]{15,}|bearer\s)|(?:token|key|password)=)")


def public_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
            and value == value.strip() and not _PRIVATE.search(value))


def _known_local(provider, pid, cap):
    try:
        local_endpoint(provider, provider_id=pid, vision=cap == "vision", capability=cap)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _candidate(provider, pid, model):
    """Suggest a profile, never trust or activate it without explicit registration."""
    cfg = getattr(provider, "provider_config", None)
    if not isinstance(cfg, dict) or profiles.profile(pid) or cfg.get("type") not in ("openai_chat_completion", None):
        return None
    if not local_provider(provider) or getattr(provider, "proxy", None) or cfg.get("model") != model:
        return None
    url = hp._extract_provider_base_url(provider).rstrip("/")
    sid = cfg.get("provider_source_id") or "localhost"
    if not public_id(sid) or not public_id(model) or not profiles.local_url(url, urlsplit(url).port or 0):
        return None
    if str(getattr(getattr(provider, "client", None), "base_url", url)).rstrip("/") != url:
        return None
    return dict(provider_id=pid, model=model, provider_source_id=sid, port=urlsplit(url).port,
                capabilities=["text"], backend="llama.cpp")


def _inspect(pool, entry, provider):
    pid, model = entry["id"], entry["model"]
    if not public_id(pid) or provider is None or hp._provider_id_of(provider) != pid:
        return None
    cfg = getattr(provider, "provider_config", {}) or {}
    if not isinstance(cfg, dict) or cfg.get("enable") is False:
        return None
    if pool == "embedding" and not any(callable(getattr(provider, k, None)) for k in ("get_embeddings", "embed")):
        return None
    if pool == "rerank" and not callable(getattr(provider, "rerank", None)):
        return None
    modes = cfg.get("modalities")
    modes = list(modes) if isinstance(modes, (tuple, list, set)) else []
    if pool == "chat" and modes and "text" not in modes and not profiles.supports(pid, "vision"):
        return None
    item = dict(id=pid, model=model if public_id(model) else pid, local=bool(entry["local"]),
                registered=False, structured=None, tools=None, images=None, vision=False, candidate=None)
    if pool != "chat":
        return item
    if modes:
        item["tools"] = "tool_use" in modes or "tools" in modes
    item["images"] = image_support(provider)
    if profiles.profile(pid):
        text = (not modes or "text" in modes) and _known_local(provider, pid, "text")
        vision = _known_local(provider, pid, "vision")
        if not (text or vision):
            return None
        item.update(registered=True, text=text, structured=_known_local(provider, pid, "structured"),
                    vision=vision)
    else:
        if astra_vision.is_astra(pid, provider):
            try:
                astra_vision.validate(provider, pid)
            except ValueError:
                item["astra_vision"] = False
            else:
                item["astra_vision"] = True
        for flag in ("supports_json_schema", "supports_structured_output"):
            if type(cfg.get(flag)) is bool:
                item["structured"] = cfg[flag]
                break
        item["candidate"] = _candidate(provider, pid, model)
    return item


def discover(context):
    pools = {name: [] for name in _POOLS}
    for pool, entries in onboarding.inventory(context).items():
        if pool not in pools:
            continue
        for entry in entries:
            try:
                row = _inspect(pool, entry, hp._find_provider_instance(context, entry["id"]))
            except Exception:
                # One unloaded adapter must not prevent the remaining providers from being selected.
                continue
            if row is not None:
                pools[pool].append(row)
        pools[pool].sort(key=lambda r: r["id"])
    return pools


def by_id(pools, pid, kind="chat"):
    return next((r for r in pools[kind] if r["id"] == pid), None)


def preferred(pools, *, vision=False):
    valid = [r for r in pools["chat"] if r["registered"] and
             (r["vision"] if vision else r.get("text", True) and r["structured"])]
    if any(r["id"] == profiles.DEFAULT_ID for r in valid):
        return profiles.DEFAULT_ID
    return valid[0]["id"] if len(valid) == 1 else ""
