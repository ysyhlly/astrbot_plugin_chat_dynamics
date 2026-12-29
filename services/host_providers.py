"""AstrBot host provider resolution and introspection helpers."""

from __future__ import annotations

import contextlib
import inspect
import logging
import time
import weakref
from typing import Any
from urllib.parse import urlparse

from ..sdk import model_profiles as profiles

logger = logging.getLogger("chat_dynamics.host")

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "host.docker.internal"})
_DEFAULT_PROVIDER_ALIASES = frozenset({"", "default", "host_default"})
_LOCALITY_TTL_SECONDS = 30.0
_LOCALITY_CACHE_MAX = 256
# (id(context), provider_id) -> (expires_mono, weakref_or_none, (is_local, resource_group))
_LOCALITY_CACHE: dict[tuple[int, str], tuple[float, Any, tuple[bool, str]]] = {}

__all__ = [
    "collect_host_providers",
    "read_host_fallback_provider_ids",
    "resolve_chat_provider_chain",
    "resolve_chat_provider_id",
    "resolve_embedding_provider",
    "resolve_provider_locality",
]


async def _maybe_await(val: Any) -> Any:
    return await val if inspect.isawaitable(val) else val


async def resolve_chat_provider_id(context: Any, umo: str, configured_provider_id: str = "") -> str:
    """Resolve explicit provider ID or fall back to AstrBot's active UMO provider."""
    if configured_provider_id and configured_provider_id.strip():
        return configured_provider_id.strip()
    if callable(getter := getattr(context, "get_current_chat_provider_id", None)):
        try:
            if pid := await _maybe_await(getter(umo)):
                return str(pid).strip()
        except Exception as exc:
            logger.debug("get_current_chat_provider_id(%s) failed: %s", umo, exc)
    if callable(get_using := getattr(context, "get_using_provider", None)):
        with contextlib.suppress(Exception):
            prov = await _maybe_await(get_using(umo))
            if callable(meta_fn := getattr(prov, "meta", None)) and getattr(meta := meta_fn(), "id", ""):
                return str(meta.id)
    return ""


# AstrBot Agent Runner fallback model config locations, newest format first.
_FALLBACK_CONFIG_PATHS: tuple[tuple[str, ...], ...] = (
    ("agent", "config", "model", "fallback_provider_ids"),
    ("agent_runner", "config", "model", "fallback_provider_ids"),
    ("provider_settings", "fallback_chat_models"),
)


def _mapping_get(cfg: Any, path: tuple[str, ...]) -> Any:
    value: Any = cfg
    for key in path:
        if value is None:
            return None
        getter = getattr(value, "get", None)
        if not callable(getter):
            return None
        try:
            value = getter(key)
        except Exception:
            return None
    return value


def read_host_fallback_provider_ids(context: Any, umo: str = "") -> list[str]:
    """Read AstrBot Agent Runner's ordered fallback chat provider IDs (fail-open).

    Tries the UMO-effective config first, then the default profile config.
    Returns de-duplicated provider IDs exactly as configured, including IDs
    whose providers are not loaded.
    """
    sources: list[Any] = []
    if callable(getter := getattr(context, "get_config", None)):
        try:
            sources.append(getter(umo=umo) if umo else getter())
        except Exception as exc:
            logger.debug("get_config(%r) failed: %s", umo, exc)
    for attr in ("_config", "config"):
        if (cfg := getattr(context, attr, None)) is not None:
            sources.append(cfg)
    for cfg in sources:
        configured = False
        for path in _FALLBACK_CONFIG_PATHS:
            raw = _mapping_get(cfg, path)
            if not isinstance(raw, (list, tuple)):
                continue
            configured = True
            ids = [str(item).strip() for item in raw if isinstance(item, str) and str(item).strip()]
            if ids:
                return list(dict.fromkeys(ids))
        if configured:
            # An explicit empty list in this session overrides global fallbacks.
            return []
    return []


async def resolve_chat_provider_chain(context: Any, umo: str, configured_provider_id: str = "") -> list[str]:
    """Resolved primary chat provider ID followed by host-configured fallback IDs.

    Primary comes from ``resolve_chat_provider_id``; fallbacks come from AstrBot
    Agent Runner config and are de-duplicated. Fail-open: returns at least the
    resolved primary (possibly empty when nothing resolves).
    """
    primary = await resolve_chat_provider_id(context, umo, configured_provider_id)
    return _chat_chain(context, umo, primary)


def _chat_chain(context: Any, umo: str, primary: str) -> list[str]:
    chain = [primary] if primary else []
    getter = getattr(context, "get_provider_by_id", None)
    for fpid in read_host_fallback_provider_ids(context, umo):
        if fpid in chain:
            continue
        if callable(getter):
            try:
                provider = getter(fpid)
                cfg = getattr(provider, "provider_config", None)
                if provider is None or (isinstance(cfg, dict) and cfg.get("enable") is False):
                    continue
            except Exception:
                continue
        chain.append(fpid)
    return chain


def available_reply_fallback(context: Any, budget: Any, primary: str, umo: str) -> str:
    """Only the effective host chain may supply a substitute for a blocked text reply."""
    if not primary or profiles.profile(primary):
        return ""
    for candidate in _chat_chain(context, umo, primary)[1:]:
        if budget.can_attempt(candidate):
            return candidate
        if not budget.may_skip_circuit(candidate):
            break
    return ""


def text_reply_fallback(budget: Any, ctx: Any, primary: str) -> str:
    """Check again after preparation since tools and media can change the route."""
    choose = getattr(budget, "reply_fallback", None)
    extra = ctx.extra
    if (not callable(choose) or extra.get("_tool_profile", extra.get("tool_profile")) != "lean"
            or (extra.get("_image_context") or {}).get("has_inspectable")):
        return ""
    if any(extra.get(k) for k in ("_core_local_text", "_models_local_text", "_vision_bound", "_group_video",
                                  "_untrusted_media", "image_attachments", "reply_image_attachments", "_outfit_request")):
        return ""
    from .host_knowledge import restricted
    return "" if restricted(ctx) else choose(primary, ctx.umo)


def prepare_text_reply(llm: Any, ctx: Any, primary: str, options: dict[str, Any]) -> str:
    if not options and (backup := text_reply_fallback(getattr(llm, "_budget", None), ctx, primary)):
        options["_reply_primary"] = primary
        return backup
    return primary


def record_reply_provider(ctx: Any, actual: str, trace: dict[str, Any]) -> None:
    rollout = ctx.extra["_rl_rollout"]
    if trace.get("sampling"):
        rollout["sampling"] = trace["sampling"]
    if actual != rollout["provider_id"]:
        rollout.update(provider_id=actual, model_name="")


def resolve_embedding_provider(context: Any, provider_id: str = "") -> Any:
    """Only an empty configuration may inherit the default embedding provider."""
    if pid := (provider_id or "").strip():
        getter = getattr(context, "get_provider_by_id", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                prov = getter(pid)
                cfg = getattr(prov, "provider_config", None) or {}
                if prov is not None and (_provider_id_of(prov) or pid) == pid and cfg.get("enable") is not False:
                    return prov
        return None
    if callable(get_all := getattr(context, "get_all_embedding_providers", None)):
        with contextlib.suppress(Exception):
            if provs := list(get_all() or ()):
                return provs[0]
    if (prov_mgr := getattr(context, "provider_manager", None)) is not None:
        if (curr := getattr(prov_mgr, "curr_embedding_prov", None)) is not None:
            return curr
        if isinstance(provs := getattr(prov_mgr, "embedding_providers", None), list) and provs:
            return provs[0]
    return None


def _extract_provider_entry(prov: Any, pool_type: str) -> dict[str, str] | None:
    if prov is None:
        return None
    cfg = getattr(prov, "provider_config", None)
    if isinstance(cfg, dict) and cfg.get("enable") is False:
        return None
    meta_fn = getattr(prov, "meta", None)
    meta = meta_fn() if callable(meta_fn) else None
    pid = str(getattr(meta, "id", "") or getattr(prov, "id", "") or (cfg.get("id", "") if isinstance(cfg, dict) else "") or "").strip()
    if not pid:
        return None
    model = next((c.strip() for c in (getattr(prov, "model_name", None), getattr(prov, "model", None), getattr(meta, "model", None)) if isinstance(c, str) and c.strip()), "")
    if not model and callable(getattr(prov, "get_model", None)):
        with contextlib.suppress(Exception):
            gm = prov.get_model()
            model = gm.strip() if isinstance(gm, str) and gm.strip() else ""
    if not model and isinstance(cfg, dict):
        mc = cfg.get("model_config")
        raw_m = cfg.get("model") or (mc.get("model") if isinstance(mc, dict) else "")
        model = raw_m.strip() if isinstance(raw_m, str) and raw_m.strip() else ""
    resolved = model or pid
    return {"id": pid, "model": resolved, "type": pool_type, "label": f"{pid} · {resolved}" if resolved != pid else pid}


def _collect_pool(context: Any, pool_type: str, ctx_getters: tuple[str, ...], mgr_attrs: tuple[str, ...]) -> list[dict[str, str]]:
    if context is None:
        return []
    raw_items: list[Any] = []
    for name in ctx_getters:
        if callable(fn := getattr(context, name, None)):
            with contextlib.suppress(Exception):
                raw_items.extend(list(fn() or ()))
    if (prov_mgr := getattr(context, "provider_manager", None)) is not None:
        for attr in mgr_attrs:
            val = getattr(prov_mgr, attr, None)
            if isinstance(val, (list, tuple, set)):
                raw_items.extend(val)
            elif val is not None:
                raw_items.append(val)
    by_id: dict[str, dict[str, str]] = {}
    for prov in raw_items:
        try:
            entry = _extract_provider_entry(prov, pool_type)
        except Exception:
            logger.debug("Ignoring provider with unreadable metadata in %s", pool_type)
            continue
        if entry is None:
            continue
        prev = by_id.get(entry["id"])
        if prev is None or (prev["model"] == prev["id"] and entry["model"] != entry["id"]):
            by_id[entry["id"]] = entry
    return list(by_id.values())


def collect_host_providers(context: Any) -> dict[str, list[dict[str, str]]]:
    """Introspect AstrBot Context & ProviderManager across chat/decision/rerank/embedding/stt pools."""
    pools: dict[str, list[dict[str, str]]] = {
        "chat": _collect_pool(context, "chat", ("get_all_providers",), ("provider_insts", "curr_provider_inst")),
        "decision": _collect_pool(context, "decision", ("get_all_decision_providers",), ("decision_provider_insts", "curr_decision_provider_inst")),
        "rerank": _collect_pool(context, "rerank", ("get_all_rerank_providers",), ("rerank_provider_insts", "curr_rerank_prov", "curr_rerank_provider_inst")),
        "embedding": _collect_pool(context, "embedding", ("get_all_embedding_providers",), ("embedding_provider_insts", "embedding_providers", "curr_embedding_prov", "curr_embedding_provider_inst")),
        "stt": _collect_pool(context, "stt", ("get_all_stt_providers",), ("stt_provider_insts", "curr_stt_provider_inst")),
    }
    seen_all: set[str] = set()
    pools["all"] = [item for key in ("chat", "decision", "rerank", "embedding", "stt") for item in pools[key] if item["id"] not in seen_all and not seen_all.add(item["id"])]
    return pools


def _provider_id_of(prov: Any) -> str:
    if prov is None:
        return ""
    meta_fn = getattr(prov, "meta", None)
    meta = None
    if callable(meta_fn):
        with contextlib.suppress(Exception):
            meta = meta_fn()
    cfg = getattr(prov, "provider_config", None)
    pid = getattr(meta, "id", "") or getattr(prov, "id", "") or (cfg.get("id", "") if isinstance(cfg, dict) else "")
    return str(pid or "").strip()


def _find_provider_instance(context: Any, provider_id: str) -> Any:
    if context is None:
        return None
    pid = provider_id.strip()
    prov_mgr = getattr(context, "provider_manager", None)
    if not pid:
        return getattr(prov_mgr, "curr_provider_inst", None) if prov_mgr is not None else None
    if callable(getter := getattr(context, "get_provider_by_id", None)):
        with contextlib.suppress(Exception):
            if (prov := getter(pid)) is not None:
                return prov

    candidates: list[Any] = []
    if prov_mgr is not None:
        for attr in (
            "provider_insts", "curr_provider_inst",
            "decision_provider_insts", "curr_decision_provider_inst",
            "rerank_provider_insts", "curr_rerank_prov", "curr_rerank_provider_inst",
            "embedding_provider_insts", "embedding_providers", "curr_embedding_prov", "curr_embedding_provider_inst",
        ):
            val = getattr(prov_mgr, attr, None)
            if isinstance(val, (list, tuple, set)):
                candidates.extend(val)
            elif val is not None:
                candidates.append(val)
    for fn_name in ("get_all_providers", "get_all_decision_providers", "get_all_rerank_providers", "get_all_embedding_providers"):
        if callable(fn := getattr(context, fn_name, None)):
            with contextlib.suppress(Exception):
                candidates.extend(list(fn() or ()))
    for item in candidates:
        if _provider_id_of(item) == pid:
            return item
    if pid.lower() in _DEFAULT_PROVIDER_ALIASES and prov_mgr is not None:
        return getattr(prov_mgr, "curr_provider_inst", None)
    return None


def _extract_provider_base_url(prov: Any) -> str:
    if prov is None:
        return ""
    for attr in ("api_base", "base_url", "endpoint", "api_url"):
        val = getattr(prov, attr, None)
        if val is not None and str(val).strip():
            return str(val).strip()
    cfg = getattr(prov, "provider_config", None)
    if isinstance(cfg, dict):
        for key in ("api_base", "base_url", "endpoint", "api_url", "url"):
            val = cfg.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        mc = cfg.get("model_config")
        if isinstance(mc, dict):
            for key in ("api_base", "base_url", "endpoint", "api_url", "url"):
                val = mc.get(key)
                if val is not None and str(val).strip():
                    return str(val).strip()
    client = getattr(prov, "client", None)
    if client is not None:
        for attr in ("base_url", "_base_url"):
            val = getattr(client, attr, None)
            if val is not None and str(val).strip():
                return str(val).strip()
    meta_fn = getattr(prov, "meta", None)
    if callable(meta_fn):
        with contextlib.suppress(Exception):
            meta = meta_fn()
            for attr in ("api_base", "base_url"):
                val = getattr(meta, attr, None)
                if val is not None and str(val).strip():
                    return str(val).strip()
    return ""


def _classify_endpoint_url(raw_url: str, fallback_id: str) -> tuple[bool, str]:
    url = str(raw_url or "").strip()
    if url:
        candidate = url if "://" in url else f"http://{url}"
        try:
            parsed = urlparse(candidate)
            host = (parsed.hostname or "").strip().lower()
            if host:
                if host in _LOCAL_HOSTS:
                    try:
                        port = parsed.port
                    except ValueError:
                        port = None
                    if port is None:
                        port = 443 if parsed.scheme.lower() == "https" else 80
                    return True, f"local:{host}:{port}"
                return False, f"remote:{host}"
        except Exception:
            pass
    return False, f"remote:{fallback_id or 'default'}"


def resolve_provider_locality(context: Any, provider_id: str) -> tuple[bool, str]:
    """Return ``(is_local, resource_group)`` for ``provider_id`` with short-TTL caching (fail-open)."""
    pid = str(provider_id or "").strip()
    if context is None:
        return False, f"remote:{pid or 'default'}"

    now = time.monotonic()
    cache_key = (id(context), pid)
    cached = _LOCALITY_CACHE.get(cache_key)
    if cached is not None:
        expires_at, ctx_ref, result = cached
        if expires_at > now and (ctx_ref is None or ctx_ref() is context):
            return result
        _LOCALITY_CACHE.pop(cache_key, None)

    result = (False, f"remote:{pid or 'default'}")
    with contextlib.suppress(Exception):
        prov = _find_provider_instance(context, pid)
        raw_url = _extract_provider_base_url(prov)
        result = _classify_endpoint_url(raw_url, pid or _provider_id_of(prov))

    if len(_LOCALITY_CACHE) >= _LOCALITY_CACHE_MAX:
        expired = [k for k, (exp, _, _) in _LOCALITY_CACHE.items() if exp <= now]
        for k in expired:
            _LOCALITY_CACHE.pop(k, None)
        if len(_LOCALITY_CACHE) >= _LOCALITY_CACHE_MAX:
            _LOCALITY_CACHE.clear()

    ctx_ref: Any = None
    with contextlib.suppress(TypeError):
        ctx_ref = weakref.ref(context)
    _LOCALITY_CACHE[cache_key] = (now + _LOCALITY_TTL_SECONDS, ctx_ref, result)
    return result
