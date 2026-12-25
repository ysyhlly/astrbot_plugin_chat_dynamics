"""Lightweight non-LLM bounded background I/O runner for Dynamics SDK v2."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass, field
from typing import Any

from .snapshot_turn import job_context

logger = logging.getLogger("chat_dynamics.sdk.io")


@dataclass(slots=True)
class _IOJob:
    owner: str
    name: str
    factory: Callable[[], Awaitable[Any]]
    timeout: float | None
    on_drop: Callable[[], None] | None = None
    dropped: bool = False
    context: Context = field(default_factory=job_context, repr=False)

    async def run(self, limit: float) -> Any:
        if self.dropped:
            return None
        try:
            work = self.factory()
        except Exception:
            self.fire_drop()
            raise
        return await asyncio.wait_for(work, timeout=limit)

    def fire_drop(self) -> None:
        if self.dropped:
            return
        self.dropped = True
        if callable(self.on_drop):
            try:
                self.context.copy().run(self.on_drop)
            except Exception as exc:
                logger.warning("IORunner on_drop callback failed for '%s': %s", self.name, exc)


class IORunner:
    """Dedicated bounded queue & worker pool for non-LLM HTTP/disk background jobs.

    Completely decoupled from ``LLMGateway`` and ``AgentBudgetScheduler`` so external
    HTTP refreshes (e.g. weather, POI, Steam polling) never contend with LLM slots.
    """

    def __init__(
        self,
        *,
        workers: int = 4,
        max_queue: int = 128,
        per_plugin_limit: int = 32,
        default_timeout: float = 30.0,
    ) -> None:
        self._workers = max(1, int(workers))
        self._max_queue = max(4, int(max_queue))
        self._per_plugin_limit = max(1, int(per_plugin_limit))
        self._default_timeout = max(1.0, float(default_timeout))
        self._q: asyncio.Queue[_IOJob] | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._owner_counts: dict[str, int] = {}
        self._inflight: dict[asyncio.Task[Any], _IOJob] = {}
        self._stats = {"queued": 0, "completed": 0, "dropped": 0, "errors": 0, "inflight": 0}

    def _dec_owner(self, owner: str) -> None:
        if not owner:
            return
        rem = self._owner_counts.get(owner, 0) - 1
        if rem <= 0:
            self._owner_counts.pop(owner, None)
        else:
            self._owner_counts[owner] = rem

    def _ensure_workers(self) -> None:
        loop = asyncio.get_running_loop()
        if self._q is None or self._loop is not loop or not any(not t.done() for t in self._tasks):
            self._q = asyncio.Queue(maxsize=self._max_queue)
            self._owner_counts.clear()
            self._inflight.clear()
            self._tasks = [
                Context().run(loop.create_task, self._drain(), name=f"dynamics-sdk-io-{i}")
                for i in range(self._workers)
            ]
            self._loop = loop

    def submit(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        name: str = "io",
        timeout: float | None = None,
        plugin_id: str = "",
        on_drop: Callable[[], None] | None = None,
    ) -> bool:
        """Enqueue a non-LLM background coroutine factory; returns False if dropped."""
        self._ensure_workers()
        assert self._q is not None
        owner = str(plugin_id or (name.split(":", 1)[0] if ":" in name else "")).strip()
        job = _IOJob(owner=owner, name=name, factory=coro_factory, timeout=timeout, on_drop=on_drop)
        if owner and self._owner_counts.get(owner, 0) >= self._per_plugin_limit:
            self._stats["dropped"] += 1
            logger.warning("IORunner per-plugin limit reached for '%s'; dropped '%s'.", owner, name)
            job.fire_drop()
            return False
        try:
            self._q.put_nowait(job)
            if owner:
                self._owner_counts[owner] = self._owner_counts.get(owner, 0) + 1
            self._stats["queued"] += 1
            return True
        except asyncio.QueueFull:
            self._stats["dropped"] += 1
            logger.warning("IORunner queue full; dropped '%s'.", name)
            job.fire_drop()
            return False

    def _drop_queued(self, owner_filter: str | None = None) -> int:
        if self._q is None:
            return 0
        kept: list[_IOJob] = []
        dropped: list[_IOJob] = []
        while not self._q.empty():
            job = self._q.get_nowait()
            if owner_filter is None or job.owner == owner_filter:
                dropped.append(job)
                self._dec_owner(job.owner)
                self._q.task_done()
            else:
                kept.append(job)
        for job in kept:
            self._q.put_nowait(job)
            self._q.task_done()  # Balance the original get without waking join() early.
        # A cleanup callback can enqueue more work. Restore the retained jobs
        # first so the callback cannot take their queue space or reorder them.
        for job in dropped:
            job.fire_drop()
        return len(dropped)

    def cancel_plugin(self, plugin_id: str) -> int:
        """Cancel queued and in-flight I/O jobs owned by ``plugin_id``."""
        if not (pid := str(plugin_id or "").strip()):
            return 0
        cancelled = self._drop_queued(pid)
        for task, job in list(self._inflight.items()):
            if job.owner == pid and not task.done():
                job.fire_drop()
                task.cancel()
                cancelled += 1
        return cancelled

    async def _drain(self) -> None:
        assert self._q is not None
        while True:
            job = await self._q.get()
            run_task: asyncio.Task[Any] | None = None
            try:
                if job.dropped:
                    continue
                limit = self._default_timeout if job.timeout is None else max(0.5, float(job.timeout))
                run_task = job.context.run(
                    asyncio.create_task, job.run(limit),
                    name=f"dynamics-io-run:{job.name}",
                )
                self._inflight[run_task] = job
                self._stats["inflight"] += 1
                await run_task
                self._stats["completed"] += 1
            except asyncio.CancelledError:
                if run_task is not None and not run_task.done():
                    run_task.cancel()
                    try:
                        await run_task
                    except (asyncio.CancelledError, Exception):
                        pass
                job.fire_drop()
                if (cur := asyncio.current_task()) is not None and cur.cancelling() > 0:
                    raise
            except Exception as exc:
                if run_task is None or isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                    job.fire_drop()
                self._stats["errors"] += 1
                logger.warning("IORunner task '%s' failed: %s: %s", job.name, type(exc).__name__, exc)
            finally:
                if run_task is not None:
                    self._inflight.pop(run_task, None)
                    self._stats["inflight"] = max(0, self._stats["inflight"] - 1)
                self._dec_owner(job.owner)
                self._q.task_done()

    def stats(self) -> dict[str, int]:
        return {
            **self._stats,
            "pending": self._q.qsize() if self._q else 0,
            "workers": self._workers,
            "max_queue": self._max_queue,
        }

    async def shutdown(self) -> None:
        self._drop_queued(None)
        for task in self._tasks:
            if not task.done():
                task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks, self._q, self._loop = [], None, None
        self._owner_counts.clear()
        self._inflight.clear()
