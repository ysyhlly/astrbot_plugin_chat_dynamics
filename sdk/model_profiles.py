"""Explicit local identities. Registration never selects a provider or supplies a destination."""
from __future__ import annotations

import copy
import logging
import threading
from urllib.parse import urlsplit

from .hub import get_hub

DEFAULT_ID = "localhost/gemma-4-12b-it-qat"
MODEL = "qwen4-35b-a3b-unbound-v1.4-rco-iq3-xxs"
GEMMA_MODEL = "gemma-4-12b-it-qat"
LOCAL_MODELS = (MODEL, GEMMA_MODEL)
DEFAULT_PORT = 8085
LEGACY_CLOSURE_PORT = 8081
JEV_CLOSURE_MODEL = "local-jev-bge-closure"
JEV_MODEL = "local-jev-bge-base-zh"
HOSTS = {"127.0.0.1", "localhost", "::1", "host.docker.internal"}
CAPABILITIES = ("text", "structured", "vision", "closure", "jev")
_KEY = "model_profiles"
_LOCK = threading.RLock()


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 200 or not value.isprintable()
            or value != value.strip() or "://" in value):
        raise ValueError("Invalid profile identifier")
    return value


def _validate(rows):
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("Expected a list of up to 128 profiles")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {
            "provider_id", "model", "port", "provider_source_id", "capabilities", "backend"
        }:
            raise ValueError("Invalid profile fields")
        pid = _name(row.get("provider_id"))
        if pid in result or pid == DEFAULT_ID or pid.lower() in {"default", "host_default"}:
            raise ValueError("Duplicate or reserved provider_id")
        port = row.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid local port")
        caps = row.get("capabilities")
        if (not isinstance(caps, list) or not caps or any(c not in CAPABILITIES for c in caps)
                or len(set(caps)) != len(caps)):
            raise ValueError("Invalid local capabilities")
        backend = row.get("backend", "llama.cpp")
        if backend not in ("llama.cpp", "strata"):
            raise ValueError("Invalid backend")
        result[pid] = dict(provider_id=pid, model=_name(row.get("model")), port=port,
                           provider_source_id=_name(row.get("provider_source_id", "localhost")),
                           capabilities=list(caps), backend=backend)
    return result


def bind_profiles(handle, store):
    with _LOCK:
        try:
            profiles = _validate(store.get_kv(_KEY, []))
        except ValueError:
            logging.getLogger(__name__).warning("Ignoring invalid stored local model profiles")
            profiles = {}
        handle.hub._model_profiles = (handle, store, profiles)


def _binding():
    binding = getattr(get_hub(), "_model_profiles", None)
    if binding and not binding[0].disposed:
        return binding
    return None, None, {}


def get_profiles():
    return copy.deepcopy(list(_binding()[2].values()))


def set_profiles(profiles):
    rows = _validate(profiles)
    with _LOCK:
        handle, store, _ = _binding()
        if handle is None:
            raise RuntimeError("Local model profiles not bound")
        store.set_kv(_KEY, copy.deepcopy(list(rows.values())))
        handle.hub._model_profiles = (handle, store, rows)
        return get_profiles()


def profile(pid):
    if pid == DEFAULT_ID:
        return dict(provider_id=pid, port=DEFAULT_PORT, provider_source_id="localhost",
                    capabilities=CAPABILITIES[:-1], model=GEMMA_MODEL, backend="llama.cpp")
    if isinstance(pid, str):
        return copy.deepcopy(_binding()[2].get(pid))


def supports(pid, capability):
    row = profile(pid)
    return bool(row and capability in row["capabilities"])


def backend(pid, model, capability):
    row = profile(pid)
    if row and capability in row["capabilities"]:
        if pid == DEFAULT_ID and model == MODEL:
            return "strata"
        if model == row["model"]:
            return row["backend"]
    return None


def local_url(url, port, paths=("/v1",), schemes=("http",)):
    if not isinstance(url, str) or any(c.isspace() or c in "?#" for c in url):
        return False
    try:
        dest = urlsplit(url)
        return (dest.scheme in schemes and dest.hostname in HOSTS and dest.port == port
                and dest.path in paths and dest.username is None and dest.password is None)
    except ValueError:
        return False


def jev_enabled(pid, model, provider):
    row = profile(pid)
    if not row and model != JEV_MODEL:
        return False
    cfg = getattr(provider, "provider_config", {}) or {}
    if (not isinstance(cfg, dict) or cfg.get("proxy") or cfg.get("enable") is False
            or cfg.get("id", pid) != pid or cfg.get("model", model) != model):
        return False
    if row and (not backend(pid, model, "jev")
                or cfg.get("provider_source_id", "localhost") != row["provider_source_id"]):
        return False
    url = (getattr(provider, "base_url", None) or cfg.get("api_base")
           or getattr(getattr(provider, "client", None), "base_url", None))
    if not url:
        return not row and model == JEV_MODEL
    try:
        port = row["port"] if row else urlsplit(str(url)).port
        return bool(port and all(local_url(str(dest).rstrip("/"), port, ("", "/v1", "/v1/decisions", "/decisions"))
                                 for dest in (url, cfg.get("api_base"), getattr(getattr(provider, "client", None), "base_url", None))
                                 if dest))
    except ValueError:
        return False
