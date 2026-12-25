"""Bounded execution for SDK hooks and strategy callbacks."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import BoundedSemaphore, Event
from typing import Any


def _discard_late_result(future: Future[Any]) -> None:
    # A synchronous factory can return a coroutine after its caller timed out.
    if not future.cancelled() and future.exception() is None:
        result = future.result()
        if inspect.iscoroutine(result):
            result.close()


class _SyncCalls:
    """Limit both running and queued callbacks, including ones which outlive their callers."""

    def __init__(self, workers: int) -> None:
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dynamics-sdk")
        self._permits = BoundedSemaphore(workers * 4)

    async def run(self, fn: Callable[[], Any], deadline: float) -> Any:
        ctx = copy_context()
        abandoned = Event()

        def execute() -> Any:
            if abandoned.is_set() or time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            return ctx.run(fn)

        if not self._permits.acquire(blocking=False):
            raise asyncio.TimeoutError("Synchronous extension queue is full.")
        try:
            future = self._pool.submit(execute)
        except BaseException:
            self._permits.release()
            raise
        future.add_done_callback(lambda _: self._permits.release())
        wrapped = asyncio.wrap_future(future)
        try:
            # Cancelling a queued executor future releases its permit immediately
            # but leaves a work item in the pool's queue. Keep it counted until
            # a worker drains it, and skip the abandoned callback in execute().
            done, _ = await asyncio.wait((wrapped,), timeout=deadline - time.monotonic())
            if not done:
                raise asyncio.TimeoutError
        except (asyncio.CancelledError, asyncio.TimeoutError):
            abandoned.set()
            future.add_done_callback(_discard_late_result)
            wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            raise
        return wrapped.result()


_EXTENSIONS = _SyncCalls(4)
_FALLBACK = _SyncCalls(1)  # A stalled extension pool must not starve the built-in strategy.


def is_async_callback(handler: Callable[..., Any]) -> bool:
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(type(handler).__call__)


async def call_with_timeout(
    handler: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], timeout: float, *, builtin: bool = False,
) -> Any:
    """Sync callbacks must be thread-safe. Use async def for event-loop-bound operations.

    Python cannot interrupt running sync code. Only commit a result returned before the deadline.
    A sync factory and the awaitable it returns share one timeout.
    """
    if timeout <= 0:
        raise asyncio.TimeoutError
    deadline = time.monotonic() + timeout
    if is_async_callback(handler):
        result = handler(*args, **kwargs)
    else:
        pool = _FALLBACK if builtin else _EXTENSIONS
        result = await pool.run(lambda: handler(*args, **kwargs), deadline)
    if inspect.isawaitable(result):
        result = await asyncio.wait_for(result, deadline - time.monotonic())
    # wait_for can return a result when a callback suppresses cancellation.
    if time.monotonic() >= deadline:
        raise asyncio.TimeoutError
    return result
