"""Embedding cache and vector provenance for hosts with runtime provider resolution."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EmbeddingRoute:
    provider_id: str
    model: str
    revision: str
    dimensions: int
    instance: Any

    @property
    def signature(self):
        return (self.provider_id, self.model, self.revision, self.dimensions)


class EmbeddingVector(list):
    """A regular list for legacy SDK clients, with stable provenance for durable indexes."""

    def __init__(self, values, route):
        super().__init__(values)
        self.space = (route.provider_id, route.model, route.revision, len(self))


async def embed(gw, texts, *, provider_id, timeout, plugin_id, umo, model):
    if gw._backends.get("embed") is None:
        raise RuntimeError("LLMGateway 'embed' backend is not bound.")
    if not texts:
        return []
    resolver = gw._embedding_route
    route = None
    provider_id = str(provider_id or "").strip()
    namespace = repr((provider_id, model))
    if resolver:
        try:
            route = resolver(provider_id)
        except Exception:
            gw._embed_cache.invalidate_route(provider_id)
            raise
        namespace = gw._embed_cache.route_namespace(provider_id, route)
        model = route.model or model

    async def fetch(missing):
        kwargs = {"provider_id": provider_id}
        if route:
            gw._embed_cache.check_route(provider_id, namespace)
            kwargs.update(expected=route, check=lambda: gw._embed_cache.check_route(provider_id, namespace))
        try:
            rows = await gw._call_tracked(
                "embed", prompt_text="\n".join(missing), provider_id=provider_id, timeout=timeout,
                plugin_id=plugin_id, umo=umo, model=model, args=(missing,), kwargs=kwargs,
            )
        except Exception:
            if route:
                gw._embed_cache.invalidate_route(provider_id, namespace)
            raise
        if route:
            gw._embed_cache.check_route(provider_id, namespace)
        return rows

    vectors = await gw._embed_cache.get_or_fetch(
        texts, provider_id=namespace, fetch=fetch, timeout=gw._timeout if timeout is None else timeout,
    )
    if route:
        gw._embed_cache.check_route(provider_id, namespace)
    if route or provider_id or model:
        if len({len(v) for v in vectors}) != 1:
            gw._embed_cache.invalidate_route(provider_id, namespace)
            raise RuntimeError("Embedding dimensions changed")
        if not route:
            route = EmbeddingRoute(provider_id, model, "sdk", len(vectors[0]), None)
        return [EmbeddingVector(v, route) for v in vectors]
    return vectors
