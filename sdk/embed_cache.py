"""Short-TTL LRU + in-flight singleflight deduplication cache for SDK embeddings."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any


class _FlightCancelled(Exception):
    """Internal sentinel raised on shared futures when the leader coroutine is cancelled."""


def normalize_embed_text(text: str) -> str:
    """Collapse surrounding and repeated whitespace for stable embedding cache keys."""
    return " ".join(str(text or "").split())


def _consume_future_exc(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        with contextlib.suppress(Exception):
            fut.exception()


class EmbedCache:
    """Bounded short-TTL LRU embedding cache with per-key in-flight singleflight deduplication."""

    def __init__(self, *, ttl_seconds: float = 30.0, maxsize: int = 64) -> None:
        self._ttl = max(0.0, float(ttl_seconds))
        self._maxsize = max(1, int(maxsize))
        self._generation = 0
        self._routes: OrderedDict[str, tuple[Any, str]] = OrderedDict()
        self._serial = 0
        self._entries: OrderedDict[tuple[str, str], tuple[float, tuple[float, ...]]] = OrderedDict()
        self._inflight: dict[tuple[str, str], tuple[asyncio.AbstractEventLoop, asyncio.Future[tuple[float, ...]]]] = {}
        self._hits = 0
        self._misses = 0
        self._dedup = 0

    def invalidate_route(self, requested: str, namespace: str = "") -> None:
        if namespace and (requested not in self._routes or self._routes[requested][1] != namespace):
            return  # An earlier failed request must not retire its replacement.
        if previous := self._routes.pop(requested, None):
            for entries in (self._entries, self._inflight):
                for key in list(entries):
                    if key[0] == previous[1]:
                        del entries[key]

    def route_namespace(self, requested: str, route: Any) -> str:
        """Hold the adapter reference while cached to prevent Python ID reuse after a reload."""
        previous = self._routes.get(requested)
        if previous and previous[0].instance is route.instance and previous[0].signature == route.signature:
            self._routes.move_to_end(requested)
            return previous[1]
        self.invalidate_route(requested)
        if len(self._routes) >= self._maxsize:
            self.invalidate_route(next(iter(self._routes)))
        self._serial += 1
        namespace = f"host:{self._serial}"
        self._routes[requested] = (route, namespace)
        return namespace

    def check_route(self, requested: str, namespace: str) -> None:
        if requested not in self._routes or self._routes[requested][1] != namespace:
            raise RuntimeError("Embedding provider changed during request")

    def _get_cached(self, key: tuple[str, str], now: float) -> tuple[float, ...] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, vec = entry
        if expires_at <= now:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return vec

    def _put_cached(self, key: tuple[str, str], frozen: tuple[float, ...], now: float) -> None:
        if self._ttl > 0.0:
            self._entries[key] = (now + self._ttl, frozen)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    async def get_or_fetch(
        self,
        texts: list[str],
        *,
        provider_id: str = "",
        fetch: Callable[[list[str]], Awaitable[list[list[float]]]],
        timeout: float | None = None,
    ) -> list[list[float]]:
        """Resolve embeddings via LRU cache and in-flight singleflight dedup, fetching misses in one batch."""
        if not texts:
            return []
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        generation = self._generation
        norm_provider = str(provider_id or "").strip()
        keys = [(norm_provider, normalize_embed_text(t)) for t in texts]
        resolved: dict[tuple[str, str], tuple[float, ...]] = {}
        retry_needed = False

        while True:
            if generation != self._generation:
                # A cancelled leader cannot authorize its old followers to start
                # a new flight under the replacement model's generation.
                raise RuntimeError("Embedding cache invalidated while waiting for a retry.")
            now = time.monotonic()
            to_wait: dict[tuple[str, str], asyncio.Future[tuple[float, ...]]] = {}
            to_fetch: list[tuple[tuple[str, str], str, asyncio.Future[tuple[float, ...]]]] = []

            for idx, key in enumerate(keys):
                if key in resolved:
                    continue
                if (cached := self._get_cached(key, now)) is not None:
                    resolved[key] = cached
                    self._hits += 1
                    continue
                existing = self._inflight.get(key)
                if existing is not None:
                    existing_loop, existing_fut = existing
                    if existing_loop is loop and not existing_fut.done():
                        if key not in to_wait:
                            to_wait[key] = existing_fut
                            self._dedup += 1
                        continue
                    self._inflight.pop(key, None)
                fut: asyncio.Future[tuple[float, ...]] = loop.create_future()
                fut.add_done_callback(_consume_future_exc)
                self._inflight[key] = (loop, fut)
                to_fetch.append((key, texts[idx], fut))
                self._misses += 1

            if to_fetch:
                fetch_texts = [raw for _, raw, _ in to_fetch]
                try:
                    # If a waiter becomes a leader, it still has only the time
                    # remaining on its original deadline, including mixed batches.
                    if deadline is not None and (retry_needed or to_wait):
                        vectors = await asyncio.wait_for(fetch(fetch_texts), timeout=deadline - loop.time())
                    else:
                        vectors = await fetch(fetch_texts)
                    if len(vectors) != len(to_fetch):
                        raise RuntimeError(
                            f"Embedding backend returned {len(vectors)} vector(s) for {len(to_fetch)} text(s)."
                        )
                    done_now = time.monotonic()
                    for (key, _, fut), vec in zip(to_fetch, vectors, strict=True):
                        frozen = tuple(float(v) for v in vec)
                        current = self._inflight.get(key)
                        if generation == self._generation and current is not None and current[1] is fut:
                            self._put_cached(key, frozen, done_now)
                        resolved[key] = frozen
                        if not fut.done():
                            fut.set_result(frozen)
                except asyncio.CancelledError:
                    for _, _, fut in to_fetch:
                        if not fut.done():
                            fut.set_exception(_FlightCancelled())
                    raise
                except Exception as exc:
                    expired = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and (
                        deadline is not None and loop.time() >= deadline
                    )
                    for _, _, fut in to_fetch:
                        if not fut.done():
                            fut.set_exception(_FlightCancelled() if expired else exc)
                    raise
                finally:
                    for key, _, fut in to_fetch:
                        cur = self._inflight.get(key)
                        if cur is not None and cur[1] is fut:
                            self._inflight.pop(key, None)

            if not to_wait:
                break

            retry_needed = False
            for key, fut in to_wait.items():
                try:
                    remaining = None if deadline is None else deadline - loop.time()
                    # wait() never cancels its input on timeout or caller cancellation.
                    done, _ = await asyncio.wait((fut,), timeout=remaining)
                    if not done:
                        raise asyncio.TimeoutError
                    resolved[key] = fut.result()
                except _FlightCancelled:
                    retry_needed = True
            if not retry_needed:
                break

        return [list(resolved[k]) for k in keys]

    def clear(self) -> None:
        self._generation += 1
        self._routes.clear()
        self._entries.clear()
        self._inflight.clear()

    def stats(self) -> dict[str, int]:
        return {
            "embed_cache_hits": self._hits,
            "embed_cache_misses": self._misses,
            "embed_cache_dedup": self._dedup,
            "embed_cache_size": len(self._entries),
        }
