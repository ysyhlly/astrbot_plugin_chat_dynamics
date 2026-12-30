"""Resolve the same live embedding service for cache lookup, dispatch and completion."""
from __future__ import annotations

import hashlib
import math

from ..sdk.embedding import EmbeddingRoute
from . import host_providers as hp
from .service_identity import endpoint_identity


def resolve(context, provider_id):
    provider_id = str(provider_id or "").strip()
    prov = hp.resolve_embedding_provider(context, provider_id)
    if prov is None:
        raise RuntimeError("Configured embedding provider unavailable" if provider_id else "No embedding service available")
    cfg = getattr(prov, "provider_config", None) or {}
    if not isinstance(cfg, dict) or cfg.get("enable") is False:
        raise RuntimeError("Embedding provider disabled")
    if not any(callable(getattr(prov, key, None)) for key in ("get_embeddings", "embed")):
        raise RuntimeError("Resolved provider does not support embeddings")
    pid = hp._provider_id_of(prov)
    if provider_id and pid != provider_id:
        raise RuntimeError("Configured embedding service identity changed")
    entry = hp._extract_provider_entry(prov, "embedding") or {}
    model = str(cfg.get("embedding_model") or entry.get("model") or cfg.get("model") or getattr(prov, "model", "") or "")
    mc = cfg.get("model_config") if isinstance(cfg.get("model_config"), dict) else {}
    dimensions = int(getattr(prov, "dimensions", None) or cfg.get("dimensions") or cfg.get("embedding_dim")
                     or (cfg.get("embedding_dimensions") if cfg.get("embedding_dimensions_mode") == "always" else 0)
                     or cfg.get("dimension") or mc.get("dimensions") or 0)
    version = (endpoint_identity(hp._extract_provider_base_url(prov)),
               endpoint_identity(getattr(getattr(prov, "client", None), "base_url", "")),
               cfg.get("provider_source_id"), cfg.get("type"), cfg.get("model"), cfg.get("model_version"),
               cfg.get("version"), cfg.get("revision"), mc.get("model"), mc.get("version"), mc.get("revision"),
               getattr(prov, "model_version", None),
               getattr(prov, "revision", None), getattr(prov, "version", None))
    revision = hashlib.sha256(repr(version).encode()).hexdigest()
    return EmbeddingRoute(pid, model, revision, dimensions, prov)


def recheck(context, provider_id, expected):
    current = resolve(context, provider_id)
    if current.signature != expected.signature or (expected.provider_id and current.instance is not expected.instance):
        raise RuntimeError("Embedding provider changed during request")
    return current.instance


def validate(rows, count, expected):
    dimensions = expected.dimensions or (len(rows[0]) if rows else 0)
    if (not dimensions or len(rows) != count
            or any(len(v) != dimensions or not all(math.isfinite(float(x)) for x in v) for v in rows)):
        raise RuntimeError("Invalid embedding dimensions or values")
