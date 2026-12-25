"""Per-registration model handles and lifecycle checks for queued work."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .snapshot_turn import job_context
from .usage import TokenUsageRecord

if TYPE_CHECKING:
    from .gateway import LLMGateway
    from .hub import ExtensionHandle

logger = logging.getLogger("chat_dynamics.sdk.gateway")
_CALLER: ContextVar[_ScopedLLMGateway | None] = ContextVar("_dynamics_sdk_caller", default=None)


class ExtensionDisposedError(RuntimeError):
    """The caller no longer owns this extension registration."""


class _ScopedLLMGateway:
    """Bind calls to a particular handle, including across same-name reloads."""

    def __init__(self, gateway: LLMGateway, plugin_id: str, handle: ExtensionHandle | None = None) -> None:
        self._gw, self._plugin_id, self._handle = gateway, plugin_id, handle

    def owns_registration(self) -> bool:
        return self._handle is None or self._handle.hub._extensions.get(self._plugin_id) is self._handle

    def active(self) -> bool:
        return self.owns_registration() and (self._handle is None or not self._handle.disposed)

    def require_active(self) -> None:
        if not self.active():
            raise ExtensionDisposedError(f"ExtensionHandle '{self._plugin_id}' is disposed.")

    @contextmanager
    def _calling(self) -> Iterator[None]:
        self.require_active()
        token = _CALLER.set(self)
        try:
            yield
        finally:
            _CALLER.reset(token)

    async def chat(
        self, prompt: str, *, system: str = "", provider_id: str = "", timeout: float | None = None,
        plugin_id: str = "", umo: str = "", model: str = "", call_type: str = "chat", **kwargs: Any,
    ) -> str:
        with self._calling():
            return await self._gw.chat(
                prompt, system=system, provider_id=provider_id, timeout=timeout, plugin_id=plugin_id or self._plugin_id,
                umo=umo, model=model, call_type=call_type, **kwargs,
            )

    async def rerank(
        self, query: str, documents: list[str], *, top_n: int | None = None, provider_id: str = "",
        timeout: float | None = None, plugin_id: str = "", umo: str = "", model: str = "",
    ) -> list[dict[str, Any]]:
        with self._calling():
            return await self._gw.rerank(
                query, documents, top_n=top_n, provider_id=provider_id, timeout=timeout,
                plugin_id=plugin_id or self._plugin_id, umo=umo, model=model,
            )

    async def embed(
        self, texts: list[str], *, provider_id: str = "", timeout: float | None = None,
        plugin_id: str = "", umo: str = "", model: str = "",
    ) -> list[list[float]]:
        with self._calling():
            return await self._gw.embed(
                texts, provider_id=provider_id, timeout=timeout, plugin_id=plugin_id or self._plugin_id, umo=umo, model=model,
            )

    def submit_background(
        self, coro_factory: Callable[[], Awaitable[Any]], *, name: str = "bg", timeout: float | None = None,
        plugin_id: str = "", on_drop: Callable[[], None] | None = None, deferrable_umo: str | None = None,
    ) -> bool:
        if not self.active():
            return False
        with self._calling():
            return self._gw.submit_background(
                coro_factory, name=name, timeout=timeout, plugin_id=plugin_id or self._plugin_id,
                on_drop=on_drop, deferrable_umo=deferrable_umo,
            )

    def cancel_plugin(self, plugin_id: str = "") -> int:
        return self._gw.cancel_plugin(plugin_id or self._plugin_id) if self.active() else 0

    def record_usage(self, **kwargs: Any) -> TokenUsageRecord:
        self.require_active()
        kwargs.setdefault("plugin_id", self._plugin_id)
        return self._gw.record_usage(**kwargs)

    def __getattr__(self, name: str) -> Any:
        self.require_active()
        return getattr(self._gw, name)


@dataclass(slots=True)
class _BgJob:
    """Queued background job entry with idempotent fail-open ``on_drop`` callback."""

    owner: str
    name: str
    factory: Callable[[], Awaitable[Any]]
    timeout: float | None
    submitted_at: float
    on_drop: Callable[[], None] | None = None
    deferrable_umo: str | None = None
    dropped: bool = False
    scope: _ScopedLLMGateway | None = None
    released: bool = False
    context: Context = field(default_factory=job_context, repr=False)

    def active(self) -> bool:
        return not self.dropped and (self.scope is None or self.scope.active())

    async def invoke(self) -> Any:
        if not self.active():
            self.fire_drop()
            return None
        token = _CALLER.set(self.scope)
        try:
            return await self.factory()
        finally:
            _CALLER.reset(token)

    def fire_drop(self) -> None:
        if self.dropped:
            return
        self.dropped = True
        # dispose() synchronously releases accepted jobs while the old handle
        # is still registered. Never call back into it after replacement.
        if callable(self.on_drop) and (self.scope is None or self.scope.owns_registration()):
            try:
                self.context.copy().run(self.on_drop)
            except Exception as exc:
                logger.warning("Background task '%s' on_drop callback failed: %s", self.name, exc)
