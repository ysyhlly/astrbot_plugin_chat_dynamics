"""FIFO admission for a single event loop, including live changes to gateway capacity."""

from __future__ import annotations

import asyncio
from collections import deque


class GatewayCapacity:
    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self.waiters: deque[asyncio.Future[None]] = deque()

    def resize(self, limit: int) -> None:
        self.limit = limit
        self._wake()

    def _wake(self) -> None:
        while self.waiters and self.active < self.limit:
            future = self.waiters.popleft()
            if not future.done():
                self.active += 1
                future.set_result(None)

    async def acquire(self) -> None:
        if self.active < self.limit and not self.waiters:
            self.active += 1
            return
        ready = asyncio.get_running_loop().create_future()
        self.waiters.append(ready)
        try:
            await ready
        except asyncio.CancelledError:
            if not ready.cancelled():
                # A permit was reserved just before cancellation reached the caller.
                self.release()
            elif ready in self.waiters:
                self.waiters.remove(ready)
            raise

    def release(self) -> None:
        self.active -= 1
        self._wake()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()
