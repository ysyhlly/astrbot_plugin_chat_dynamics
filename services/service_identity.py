"""Compare live service aliases without disclosing endpoint configuration."""
from __future__ import annotations

import hashlib
from urllib.parse import urlsplit

from . import host_providers as hp


def endpoint_identity(raw):
    if not raw:
        return ""
    try:
        parsed = urlsplit(str(raw) if "://" in str(raw) else "https://" + str(raw))
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return ""
        if host in hp._LOCAL_HOSTS:
            host = "localhost"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path.rstrip("/").removesuffix("/v1")
        return hashlib.sha256(f"{host}:{port}{path}".encode()).hexdigest()
    except ValueError:
        return ""


def service(context, pid):
    if not pid:
        return frozenset()
    try:
        getter = getattr(context, "get_provider_by_id", None)
        prov = getter(pid) if callable(getter) else hp._find_provider_instance(context, pid)
        cfg = getattr(prov, "provider_config", None) or {}
        if prov is None or not isinstance(cfg, dict) or cfg.get("enable") is False:
            return frozenset()
        keys = {"id:" + pid, "object:" + str(id(prov))}
        if canonical := hp._provider_id_of(prov):
            keys.add("id:" + canonical)
        if source := str(cfg.get("provider_source_id") or getattr(prov, "provider_source_id", "") or "").strip():
            keys.add("source:" + source)
        for raw in (hp._extract_provider_base_url(prov), getattr(getattr(prov, "client", None), "base_url", None)):
            if endpoint := endpoint_identity(raw):
                keys.add("endpoint:" + endpoint)
        return frozenset(keys) if canonical or source or any(k.startswith("endpoint:") for k in keys) else frozenset()
    except Exception:
        return frozenset()


def review_paths(context, pools):
    """Only expose IDs already in the public catalog. Include alias/fallback changes in preview revisions."""
    known = {r["id"]: service(context, r["id"]) for r in pools["chat"]}
    aliases = {pid: sorted(other for other, keys in known.items() if keys & mine)
               for pid, mine in known.items() if mine}
    fallback = [pid for pid in hp.read_host_fallback_provider_ids(context) if pid in aliases]
    return {"review_aliases": aliases, "review_fallbacks": fallback}
