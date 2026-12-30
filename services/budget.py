"""Main Agent concurrency budget scheduler with reply reserve and circuit breaker."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

from ..defaults import (
    DEFAULT_AGENT_CONCURRENCY,
    DEFAULT_AGENT_MAX_QUEUE,
    DEFAULT_AGENT_REPLY_RESERVE,
    DEFAULT_CIRCUIT_BASE_COOLDOWN,
    DEFAULT_CIRCUIT_MAX_COOLDOWN,
    DEFAULT_CIRCUIT_THRESHOLD,
)
from ..sdk.gateway import sanitize_error_text
from .provider_failure import auth_failure

logger = logging.getLogger("chat_dynamics.budget")
T = TypeVar("T")

_PRIORITY_PURPOSES = frozenset({"reply", "routing", "decision"})
_LOCAL_ERROR_NAMES = frozenset({"ValueError", "KeyError", "TypeError", "AttributeError", "LookupError", "ExtensionDisposedError", "StaleRoute"})


@dataclass(slots=True)
class _BgTaskSlot:
    preempted: bool = False
    provider_id: str = ""
    is_local: bool = False
    resource_group: str = ""


@dataclass(slots=True)
class _Admission:
    owner: AgentBudgetScheduler
    background: _BgTaskSlot | None
    active: bool = True


_ADMISSION: ContextVar[_Admission | None] = ContextVar("_dynamics_admission", default=None)


@dataclass(slots=True)
class _ProviderCall:
    """One model attempt, independent of the surrounding concurrency slot."""

    owner: AgentBudgetScheduler
    gateway: bool = False
    provider_id: str = ""
    probe: tuple[int, float, str] | None = None
    closed: bool = False

    def release(self) -> None:
        if self.probe is not None:
            self.owner._probes.discard(self.provider_id)
        self.provider_id, self.probe = "", None


_PROVIDER_CALL: ContextVar[_ProviderCall | None] = ContextVar("_dynamics_provider_call", default=None)


def _norm_local_group(group: str) -> str:
    return str(group or "").strip().lower().removeprefix("local:")


def _matches_local_origin(fg_group: str, slot: _BgTaskSlot) -> bool:
    fg_key = _norm_local_group(fg_group)
    if not fg_key:
        return False
    slot_local = slot.is_local or slot.resource_group.strip().lower().startswith("local:")
    if not slot_local:
        return False
    slot_key = _norm_local_group(slot.resource_group)
    return bool(slot_key) and slot_key == fg_key


class BudgetBusyError(RuntimeError):
    """A rejected admission, with a stable reason independent of the display message."""

    def __init__(self, *args: object, reason: str = "budget_busy", retry_after: float = 0.0) -> None:
        super().__init__(*args)
        self.reason = reason
        self.retry_after = retry_after


class BackgroundPreemptedError(BudgetBusyError):
    """Raised when an in-flight background task is preempted by a foreground request."""


class AgentBudgetScheduler:
    """Out-of-lock concurrency admission controller protecting 2G RAM hosts & interactive replies."""

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_AGENT_CONCURRENCY,
        reply_reserve: int = DEFAULT_AGENT_REPLY_RESERVE,
        max_queue: int = DEFAULT_AGENT_MAX_QUEUE,
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        circuit_base_cooldown: float = DEFAULT_CIRCUIT_BASE_COOLDOWN,
        circuit_max_cooldown: float = DEFAULT_CIRCUIT_MAX_COOLDOWN,
        bg_idle_grace_seconds: float = 0.0,
        preempt_local_same_origin: bool = True,
    ) -> None:
        self.capacity = max(1, int(capacity))
        self._configured_reply_reserve = max(0, int(reply_reserve))
        self.reply_reserve = min(self._configured_reply_reserve, max(0, self.capacity - 1))
        self.max_queue = max(1, int(max_queue))
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.circuit_base_cooldown = max(1.0, float(circuit_base_cooldown))
        self.circuit_max_cooldown = max(self.circuit_base_cooldown, float(circuit_max_cooldown))
        self.bg_idle_grace_seconds = max(0.0, float(bg_idle_grace_seconds))
        self.preempt_local_same_origin = bool(preempt_local_same_origin)

        self._active_total = 0
        self._active_bg = 0
        self._last_foreground_mono = 0.0
        self._last_topic_rank_mono = 0.0
        self._grace_turn_used = False
        # Wake in registration order when several aged workers compete for one quiet-period waiver.
        self._background_waiters: dict[asyncio.Future[None], None] = {}
        self._active_fg_groups: dict[str, int] = {}
        self._locality_resolver: Callable[[str], tuple[bool, str]] | None = None
        self._active_bg_tasks: dict[asyncio.Task[Any], _BgTaskSlot] = {}
        self._waiters: list[tuple[int, float, asyncio.Future[bool]]] = []
        # provider_id -> (consecutive_failures, open_until_mono, last_error)
        self._circuits: dict[str, tuple[int, float, str]] = {}
        self._probes: set[str] = set()
        self._auth_rejections: set[str] = set()
        self._reply_fallback: Callable[[str, str], str] | None = None
        self._stats = {
            "completed": 0, "rejected": 0, "circuit_skips": 0, "errors": 0, "preempted": 0,
            "bg_grace_turns": 0, "topic_rank_short_grace": 0,
        }

    def configure(
        self,
        *,
        capacity: int | None = None,
        bg_idle_grace_seconds: float | None = None,
        preempt_local_same_origin: bool | None = None,
    ) -> None:
        if capacity is not None:
            self.capacity = max(1, int(capacity))
            self.reply_reserve = min(self._configured_reply_reserve, max(0, self.capacity - 1))
        if bg_idle_grace_seconds is not None:
            self.bg_idle_grace_seconds = max(0.0, float(bg_idle_grace_seconds))
        if preempt_local_same_origin is not None:
            self.preempt_local_same_origin = bool(preempt_local_same_origin)
        self._wake_waiters()

    def bind_locality_resolver(self, fn: Callable[[str], tuple[bool, str]] | None) -> None:
        """Bind a fail-open resolver ``(provider_id) -> (is_local, resource_group)``."""
        self._locality_resolver = fn

    def _resolve_locality(self, provider_id: str) -> tuple[bool, str]:
        if self._locality_resolver is None or provider_id == "proactive":  # platform delivery, no inference
            return False, ""
        try:
            is_local, group = self._locality_resolver(str(provider_id or "").strip())
            return bool(is_local), str(group or "").strip()
        except Exception:
            return False, ""

    def register_bg_provider(self, provider_id: str) -> None:
        """Record the active background task's provider locality for same-origin preemption."""
        admission = _ADMISSION.get()
        slot = admission.background if admission and admission.active and admission.owner is self else None
        if slot is None:
            return
        pid = str(provider_id or "").strip()
        if not pid and slot.resource_group:
            return
        is_local, group = self._resolve_locality(pid)
        if pid:
            slot.provider_id = pid
        if group or is_local:
            slot.is_local = is_local
            slot.resource_group = group
        # The job may have been preparing inputs when a reply arrived. Interrupt at
        # provider selection, before a local request or a provider fallback can start.
        if self.preempt_local_same_origin and any(_matches_local_origin(key, slot) for key in self._active_fg_groups):
            if not slot.preempted:
                slot.preempted = True
                self._stats["preempted"] += 1
            raise asyncio.CancelledError

    def _notify_background(self) -> None:
        for waiter in self._background_waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._background_waiters.clear()

    def mark_foreground_activity(self) -> None:
        self._last_foreground_mono = time.monotonic()
        self._grace_turn_used = False
        self._notify_background()

    @staticmethod
    def is_in_foreground() -> bool:
        grant = _ADMISSION.get()
        return bool(grant and grant.active and grant.background is None)

    def holds_admission(self) -> bool:
        grant = _ADMISSION.get()
        return bool(grant and grant.active and grant.owner is self)

    @contextmanager
    def _admitted(self, slot: _BgTaskSlot | None = None) -> Iterator[None]:
        grant = _Admission(self, slot)
        token = _ADMISSION.set(grant)
        try:
            yield
        finally:
            # A child can retain the copied context after the parent returns.
            grant.active = False
            _ADMISSION.reset(token)

    def foreground_busy(self) -> bool:
        return self._active_total > self._active_bg or any(p == 0 and not f.done() for p, _, f in self._waiters)

    def foreground_idle_remaining(self) -> float:
        if self.foreground_busy():
            return max(self.bg_idle_grace_seconds, 0.5)
        # A successful sidecar ranking only needs to cover the next participation
        # decision. Never overwrite a real interaction's longer quiet period.
        grace = self.bg_idle_grace_seconds
        regular = self._last_foreground_mono + grace if self._last_foreground_mono else 0.0
        topic = self._last_topic_rank_mono + min(grace, 3.0) if self._last_topic_rank_mono else 0.0
        return max(0.0, max(regular, topic) - time.monotonic())

    async def wait_for_background_turn(self, *, aged_at: float, deadline: float) -> bool:
        """Wait outside the admission queue. Age can waive one quiet period, never an active reply."""
        while (now := time.monotonic()) < deadline:
            delay = deadline - now
            if self._can_admit("background"):
                grace = self.foreground_idle_remaining()
                if grace <= 0:
                    return True
                delay = min(delay, grace)
                if not self._grace_turn_used and not self._active_bg:
                    if now >= aged_at:
                        self._grace_turn_used = True
                        self._stats["bg_grace_turns"] += 1
                        return True
                    delay = min(delay, aged_at - now)
            waiter = asyncio.get_running_loop().create_future()
            self._background_waiters[waiter] = None
            try:
                await asyncio.wait_for(waiter, timeout=delay)
            except asyncio.TimeoutError:
                pass  # Re-evaluate grace, age and capacity against the monotonic clock.
            finally:
                self._background_waiters.pop(waiter, None)
        return False

    def _preempt_local_same_origin(self, fg_group: str) -> int:
        count = 0
        for task, slot in list(self._active_bg_tasks.items()):
            if not task.done() and not slot.preempted and _matches_local_origin(fg_group, slot):
                slot.preempted = True
                task.cancel()
                self._stats["preempted"] += 1
                count += 1
        return count

    def _preempt_one_background(self, preferred_local_group: str = "") -> bool:
        if preferred_local_group and self._preempt_local_same_origin(preferred_local_group) > 0:
            return True
        for task, slot in list(self._active_bg_tasks.items()):
            if not task.done() and not slot.preempted:
                slot.preempted = True
                task.cancel()
                self._stats["preempted"] += 1
                return True
        return False

    @property
    def background_capacity(self) -> int:
        return max(1, self.capacity - self.reply_reserve)

    def _can_admit(self, purpose: str) -> bool:
        if self._active_total >= self.capacity:
            return False
        if purpose not in _PRIORITY_PURPOSES and (self._active_bg >= self.background_capacity or self.foreground_busy()):
            return False
        return True

    def _wake_waiters(self) -> None:
        self._notify_background()
        if not self._waiters:
            return
        # Priority ascending (0 = reply/routing, 1 = background), then FIFO timestamp.
        self._waiters.sort(key=lambda item: (item[0], item[1]))
        remaining: list[tuple[int, float, asyncio.Future[bool]]] = []
        for prio, ts, fut in self._waiters:
            if fut.done():
                continue
            purpose = "reply" if prio == 0 else "background"
            if self._can_admit(purpose):
                self._active_total += 1
                if prio != 0:
                    self._active_bg += 1
                fut.set_result(True)
            else:
                remaining.append((prio, ts, fut))
        self._waiters = remaining

    def is_circuit_open(self, provider_id: str) -> bool:
        entry = self._circuits.get(provider_id)
        return bool(entry and entry[1] > time.monotonic())

    def circuit_retry_after(self, provider_id: str) -> float:
        """Read cooldown without reserving a probe or recording a rejection."""
        pid = str(provider_id or "").strip()
        entry = self._circuits.get(pid)
        if not entry or entry[0] < self.circuit_threshold:
            return 0.0
        remaining = entry[1] - time.monotonic()
        if remaining > 0:
            return remaining
        return 1.0 if pid in self._probes else 0.0

    def bind_reply_fallback(self, resolve: Callable[[str, str], str]) -> None:
        self._reply_fallback = resolve

    def can_attempt(self, provider_id: str) -> bool:
        """The owner of a half-open probe can finish the attempt it already reserved."""
        if not self.circuit_retry_after(provider_id):
            return True
        call = _PROVIDER_CALL.get()
        return bool(call and call.owner is self and not call.closed and call.provider_id == provider_id
                    and call.probe is self._circuits[provider_id])

    def may_skip_circuit(self, provider_id: str) -> bool:
        """Authentication failure must never authorize moving a prompt to another service."""
        return provider_id not in self._auth_rejections and not self.can_attempt(provider_id)

    def reply_fallback(self, provider_id: str, umo: str) -> str:
        if self._reply_fallback and self.may_skip_circuit(provider_id):
            return self._reply_fallback(provider_id, umo)
        return ""

    def _check_circuit(self, provider_id: str, *, owns_probe: bool = False) -> bool:
        """Check without reserving a half-open probe while still queued."""
        entry = self._circuits.get(provider_id)
        if not entry or entry[0] < self.circuit_threshold:
            return False
        remaining = entry[1] - time.monotonic()
        if remaining > 0:
            self._stats["circuit_skips"] += 1
            raise BudgetBusyError(f"Circuit open for provider '{provider_id}'.",
                                  reason="circuit_open", retry_after=remaining)
        if provider_id in self._probes and not owns_probe:
            self._stats["circuit_skips"] += 1
            raise BudgetBusyError(f"Half-open probe already running for '{provider_id}'.",
                                  reason="probe_busy", retry_after=1.0)
        return True

    def select_provider(self, provider_id: str, previous_error: BaseException | None = None) -> None:
        """Resolve a host default or move a running gateway call to the next fallback."""
        call = _PROVIDER_CALL.get()
        if call is None or call.owner is not self or call.closed:
            return
        pid = str(provider_id or "").strip()
        if call.provider_id != pid:
            if previous_error is not None:
                self._record_failure(call.provider_id, previous_error)
            call.release()
        owns_probe = call.probe is not None and self._circuits.get(pid) is call.probe
        if self._check_circuit(pid, owns_probe=owns_probe):
            self._probes.add(pid)
            call.probe = self._circuits[pid]
        call.provider_id = pid

    @contextmanager
    def provider_circuit(self, provider_id: str, *, nested: bool = False) -> Iterator[None]:
        """Protect a model call without acquiring a second concurrency slot."""
        pid = str(provider_id or "").strip()
        outer = _PROVIDER_CALL.get()
        if nested and outer is not None and outer.owner is self and not outer.closed and not outer.gateway:
            # Transfer accounting from run() to the gateway at the semaphore.
            # The host may still be resolving an empty ID. Retain the original
            # provider's probe until resolution, but never charge a placeholder
            # a second time for the same exception escaping the reply.
            if not pid and outer.provider_id not in {"default", "host_default"}:
                pid = outer.provider_id
            outer.release()
        call = _ProviderCall(self, gateway=nested)
        token = _PROVIDER_CALL.set(call)
        try:
            self.select_provider(pid)
            yield
        except Exception as exc:
            self._record_failure(call.provider_id, exc)
            raise
        else:
            entry = self._circuits.get(call.provider_id)
            # A probe can recover only the exact opening it observed. Another
            # in-flight failure may already have started a fresh cooldown.
            if entry is call.probe or not entry or entry[0] < self.circuit_threshold:
                self._record_success(call.provider_id)
        finally:
            call.closed = True
            call.release()
            _PROVIDER_CALL.reset(token)

    def _record_success(self, provider_id: str) -> None:
        if provider_id:
            self._auth_rejections.discard(provider_id)
            self._circuits.pop(provider_id, None)
            self._probes.discard(provider_id)

    def _record_failure(self, provider_id: str, exc: BaseException) -> None:
        if not provider_id or isinstance(exc, (asyncio.CancelledError, BudgetBusyError)):
            return
        if type(exc).__name__ in _LOCAL_ERROR_NAMES:
            return
        if auth_failure(exc):
            self._auth_rejections.add(provider_id)
        prev_count, _, _ = self._circuits.get(provider_id, (0, 0.0, ""))
        count = prev_count + 1
        open_until = 0.0
        if count >= self.circuit_threshold:
            exponent = min(count - self.circuit_threshold, 5)
            cooldown = min(self.circuit_max_cooldown, self.circuit_base_cooldown * (2**exponent))
            open_until = time.monotonic() + cooldown
        detail = sanitize_error_text(f"{type(exc).__name__}: {exc}", max_len=160)
        self._circuits[provider_id] = (count, open_until, detail)

    async def run_topic_rerank(
        self, fn: Callable[[], Awaitable[T]], *, provider_id: str, acquire_timeout: float,
        confirmed: Callable[[], bool],
    ) -> T:
        """Keep foreground admission and preemption while deferring the quiet-period decision."""
        return await self.run("routing", fn, provider_id=provider_id, acquire_timeout=acquire_timeout,
                              _topic_confirmed=confirmed)

    async def run(
        self,
        purpose: str,
        fn: Callable[[], Awaitable[T]],
        *,
        provider_id: str = "default",
        acquire_timeout: float = 15.0,
        _topic_confirmed: Callable[[], bool] | None = None,
    ) -> T:
        """Acquire concurrency budget outside session locks and run `fn` with circuit protection."""
        provider_id = str(provider_id or "").strip()
        self._check_circuit(provider_id)

        prio = 0 if purpose in _PRIORITY_PURPOSES else 1
        fg_local_group = ""
        topic = purpose == "routing" and _topic_confirmed is not None
        short_grace = False
        if prio == 0:
            if not topic:
                self.mark_foreground_activity()
            if self.preempt_local_same_origin and self._active_bg > 0:
                fg_is_local, fg_group = self._resolve_locality(provider_id)
                if fg_is_local and fg_group:
                    fg_local_group = fg_group
        acquired = False
        try:
            if self._can_admit(purpose):
                if fg_local_group:
                    self._preempt_local_same_origin(fg_local_group)
                self._active_total += 1
                if prio != 0:
                    self._active_bg += 1
                acquired = True
            else:
                # SDK jobs wait outside this queue. A direct background request
                # (e.g. autonomy) must also yield its queue position to a reply.
                if prio == 0 and len(self._waiters) >= self.max_queue:
                    for waiting in reversed(self._waiters):
                        if waiting[0] != 0 and not waiting[2].done():
                            self._waiters.remove(waiting)
                            waiting[2].set_exception(BackgroundPreemptedError("Foreground needs queue position."))
                            self._stats["preempted"] += 1
                            break
                if len(self._waiters) >= self.max_queue:
                    self._stats["rejected"] += 1
                    raise BudgetBusyError("Agent concurrency queue is full.", reason="queue_full")
                if prio == 0 and self._active_bg > 0:
                    self._preempt_one_background(preferred_local_group=fg_local_group)
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[bool] = loop.create_future()
                entry = (prio, time.monotonic(), fut)
                self._waiters.append(entry)
                try:
                    await asyncio.wait_for(fut, timeout=max(0.1, float(acquire_timeout)))
                    acquired = True
                except asyncio.TimeoutError as exc:
                    if fut.done() and not fut.cancelled() and fut.exception() is None:
                        acquired = True
                    elif entry in self._waiters:
                        self._waiters.remove(entry)
                    self._stats["rejected"] += 1
                    raise BudgetBusyError("Timed out waiting for agent concurrency budget.", reason="queue_timeout") from exc
                except asyncio.CancelledError:
                    if fut.done() and not fut.cancelled() and fut.exception() is None:
                        acquired = True
                    elif entry in self._waiters:
                        self._waiters.remove(entry)
                    raise

            if prio != 0:
                init_local, init_group = self._resolve_locality(provider_id) if provider_id else (False, "")
                slot = _BgTaskSlot(
                    preempted=False,
                    provider_id=str(provider_id or "").strip(),
                    is_local=init_local,
                    resource_group=init_group,
                )

                async def _run_bg() -> T:
                    # A foreground waiter can arrive after a slot is granted and before
                    # this child task gets its first event-loop turn.
                    if self.foreground_busy():
                        self._stats["preempted"] += 1
                        raise BackgroundPreemptedError("Foreground arrived before background start.")
                    with self._admitted(slot), self.provider_circuit(provider_id):
                        return await fn()

                bg_task = asyncio.create_task(_run_bg())
                self._active_bg_tasks[bg_task] = slot
                try:
                    result = await bg_task
                except asyncio.CancelledError as exc:
                    if not bg_task.done():
                        bg_task.cancel()
                    current = asyncio.current_task()
                    if slot.preempted and not getattr(current, "cancelling", lambda: 0)():
                        raise BackgroundPreemptedError("Background task preempted by foreground reply.") from exc
                    raise
                finally:
                    self._active_bg_tasks.pop(bg_task, None)
            else:
                if fg_local_group:
                    self._active_fg_groups[fg_local_group] = self._active_fg_groups.get(fg_local_group, 0) + 1
                try:
                    with self._admitted(), self.provider_circuit(provider_id):
                        result = await fn()
                finally:
                    if fg_local_group:
                        self._active_fg_groups[fg_local_group] -= 1
                        if not self._active_fg_groups[fg_local_group]:
                            del self._active_fg_groups[fg_local_group]
            if topic and _topic_confirmed is not None:
                short_grace = _topic_confirmed()
            self._stats["completed"] += 1
            return result
        except Exception as exc:
            if not isinstance(exc, BudgetBusyError):
                self._stats["errors"] += 1
            raise
        finally:
            if acquired:
                self._active_total = max(0, self._active_total - 1)
                if prio != 0:
                    self._active_bg = max(0, self._active_bg - 1)
                elif short_grace:
                    self._last_topic_rank_mono = time.monotonic()
                    self._stats["topic_rank_short_grace"] += 1
                else:
                    self.mark_foreground_activity()
                self._wake_waiters()
            elif topic:
                self.mark_foreground_activity()

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        open_circuits = {
            pid: {"failures": cnt, "remaining_seconds": round(max(0.0, until - now), 1), "last_error": err}
            for pid, (cnt, until, err) in self._circuits.items()
            if until > now
        }
        return {
            "capacity": self.capacity,
            "max_concurrency": self.capacity,  # Compatibility with previously shipped overview panels.
            "reply_reserve": self.reply_reserve,
            "bg_idle_grace_seconds": self.bg_idle_grace_seconds,
            "preempt_local_same_origin": self.preempt_local_same_origin,
            "active": self._active_total,
            "active_background": self._active_bg,
            "waiting_background": len(self._background_waiters),
            "queued": len(self._waiters),
            "open_circuits": open_circuits,
            **self._stats,
        }
