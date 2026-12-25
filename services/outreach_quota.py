"""Rolling outreach quota. No database transaction spans an await."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# Autonomy calls candidate_groups again before *every* bubble of the same send.
_rechecking: ContextVar[str] = ContextVar("outreach_rechecking", default="")


def _cap(scheduler: Any) -> int:
    return max(1, int(getattr(scheduler, "runtime_tuning", {}).get("proactive_quota_per_hour", 2)))


def _window(scheduler: Any, umo: str, now: float) -> tuple[dict[str, float], dict[str, float]]:
    get = getattr(getattr(scheduler, "store", None), "get_kv", None)
    row = get(f"outreach_hour:{umo}") if get else None
    if row is None:
        stamps = getattr(scheduler, "_outreach_timestamps", {}).get(umo, ())
        row = {"sent": {str(i): t for i, t in enumerate(stamps)}}

    def recent(field: str) -> dict[str, float]:
        return {k: float(t) for k, t in row.get(field, {}).items() if now - float(t) < 3600}

    return recent("sent"), recent("pending")


def hourly_quota_left(scheduler: Any, umo: str, now: float, *, recheck: bool = False) -> bool:
    if not getattr(scheduler, "runtime_tuning", {}).get("proactive_quota_enabled", True):
        return True
    sent, pending = _window(scheduler, umo, now)
    if recheck:
        own = _rechecking.get()
        sent.pop(own, None)
        pending.pop(own, None)
    return len(sent) + len(pending) < _cap(scheduler)


class OutreachReservation:
    """Reserve one slot, confirm on first receipt, release unused slots on all exits."""

    def __init__(self, scheduler: Any, umo: str) -> None:
        self.scheduler = scheduler
        self.umo = umo
        self.token = uuid.uuid4().hex
        self.pending = False

    @contextmanager
    def rechecking(self) -> Iterator[None]:
        token = _rechecking.set(self.token)
        try:
            yield
        finally:
            _rechecking.reset(token)

    def _update(self, *, reserve: bool, receipt: float | None = None) -> bool:
        store = self.scheduler.store
        with store.transaction() as conn:
            # SDK transactions are deferred. Serialize read/modify/write across connections.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            sent, pending = _window(self.scheduler, self.umo, now)
            if reserve:
                if len(sent) + len(pending) >= _cap(self.scheduler):
                    return False
                pending[self.token] = now
            else:
                pending.pop(self.token, None)
                if receipt is not None:
                    sent[self.token] = receipt
            store.set_kv(f"outreach_hour:{self.umo}", {"sent": sent, "pending": pending})
        self.scheduler._outreach_timestamps[self.umo] = list(sent.values())
        return True

    def acquire(self) -> bool:
        if not self.scheduler.runtime_tuning.get("proactive_quota_enabled", True):
            return True
        self.pending = self._update(reserve=True)
        return self.pending

    def abandon(self) -> None:
        """Leave an uncertain transport reservation pending until the rolling window ends."""
        self.pending = False

    def finish(self, receipt: float | None = None) -> None:
        if self.pending:
            # On a failed confirmation write, leave the lease intact until expiry.
            self.pending = False
            self._update(reserve=False, receipt=receipt)
