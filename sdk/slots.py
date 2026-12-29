"""Swappable strategy slots with explicit opt-in and circuit-breaker fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import contextmanager
from typing import Any
from weakref import WeakKeyDictionary

from .callbacks import call_with_timeout as _call
from .callbacks import is_async_callback
from .types import BUILTIN_PROVIDER_ID, OFFICIAL_SLOTS, SlotCandidate, SlotHealth, SlotSpec

logger = logging.getLogger("chat_dynamics.sdk.slots")


class SlotRegistry:
    """Manages the six opt-in strategy slots.

    invoke() and invoke_all() run synchronous providers on bounded workers.
    Use async providers for event-loop-bound work. Running sync code cannot
    be forcibly interrupted, so it must not mutate shared inputs after timeout.
    """

    def __init__(self, *, max_failures: int = 3, cooldown_seconds: float = 60.0, default_timeout: float = 10.0) -> None:
        self._max_failures = max(1, max_failures)
        self._cooldown = max(0.0, cooldown_seconds)
        self._timeout = default_timeout
        self._specs: dict[str, SlotSpec] = dict(OFFICIAL_SLOTS)
        self._cands: dict[str, dict[str, SlotCandidate]] = {s: {} for s in self._specs}
        self._health: dict[tuple[str, str], SlotHealth] = {}
        # Legacy adapters look up candidates and later report by name in the
        # same task. Retain tokens only, so unloading can release the handlers.
        self._registrations: dict[tuple[str, str], object] = {}
        self._observed: WeakKeyDictionary[asyncio.Task[Any], dict[str, dict[str, object]]] = WeakKeyDictionary()
        self._single: dict[str, str] = {s: BUILTIN_PROVIDER_ID for s, sp in self._specs.items() if sp.mode == "single"}
        self._multi: dict[str, list[str]] = {s: [] for s, sp in self._specs.items() if sp.mode == "multi"}
        self._desired_single: dict[str, str] = {}
        self._desired_multi: dict[str, list[str]] = {}

    def _spec(self, slot_id: str) -> SlotSpec:
        if slot_id not in self._specs:
            raise KeyError(f"Unknown slot '{slot_id}'.")
        return self._specs[slot_id]

    @contextmanager
    def selection_change(self):
        """Restore selection and breaker state if a synchronous settings write fails."""
        # Setters replace the affected lists and health records, never mutate
        # the old ones. Keep the same objects for calls already in flight.
        mappings = (self._single, self._multi, self._desired_single, self._desired_multi, self._health)
        previous = [mapping.copy() for mapping in mappings]
        try:
            yield
        except Exception:
            for mapping, values in zip(mappings, previous, strict=True):
                mapping.clear()
                mapping.update(values)
            raise

    def register(
        self,
        slot_id: str,
        provider_id: str,
        plugin_id: str,
        handler: Any,
        *,
        label: str = "",
        description: str = "",
        priority: int = 100,
        is_builtin: bool | None = None,
    ) -> SlotCandidate:
        spec = self._spec(slot_id)
        if (existing := self._cands[slot_id].get(provider_id)) is not None and existing.plugin_id != plugin_id:
            raise ValueError(f"Provider '{provider_id}' for slot '{slot_id}' is already owned by '{existing.plugin_id}'.")
        builtin_prefix = provider_id == BUILTIN_PROVIDER_ID or provider_id.startswith(f"{BUILTIN_PROVIDER_ID}:")
        builtin = builtin_prefix if is_builtin is None else bool(is_builtin)
        if (builtin_prefix or builtin) and spec.owner and plugin_id != spec.owner:
            raise ValueError(f"Only slot owner '{spec.owner}' may register builtin providers for '{slot_id}'.")
        default_label = "内置默认" if provider_id == BUILTIN_PROVIDER_ID else provider_id
        cand = SlotCandidate(slot_id, provider_id, plugin_id, handler, label or default_label, description, priority, builtin)
        self._cands[slot_id][provider_id] = cand
        self._registrations[(slot_id, provider_id)] = object()
        self._health.setdefault((slot_id, provider_id), SlotHealth())
        if spec.mode == "single":
            if self._desired_single.get(slot_id) == provider_id:
                self._single[slot_id] = provider_id
                self._health[(slot_id, provider_id)] = SlotHealth()
        elif slot_id in self._desired_multi:
            desired = self._desired_multi[slot_id]
            self._multi[slot_id] = [p for p in desired if p in self._cands[slot_id]]
        elif builtin and provider_id not in self._multi[slot_id]:
            self._multi[slot_id].append(provider_id)
        return cand

    def set_desired_active(self, slot_id: str, active: str | list[str]) -> bool:
        """Persist a desired slot selection so providers loaded AFTER Core auto-activate on register()."""
        spec, cands = self._spec(slot_id), self._cands[slot_id]
        if spec.mode == "single":
            if not isinstance(active, str):
                raise ValueError(f"Single slot '{slot_id}' requires a provider_id string.")
            self._desired_single[slot_id] = active
            if active == BUILTIN_PROVIDER_ID or active in cands:
                self._single[slot_id] = active
                self._health[(slot_id, active)] = SlotHealth()
                return True
            # Import must behave like a cold start. Do not keep using the
            # previous provider while the newly chosen one is absent.
            self._single[slot_id] = BUILTIN_PROVIDER_ID
            return False
        if not isinstance(active, list) or not all(isinstance(p, str) for p in active):
            raise ValueError(f"Multi slot '{slot_id}' requires a list of provider_ids.")
        deduped = list(dict.fromkeys(active))
        self._desired_multi[slot_id] = deduped
        matched = [p for p in deduped if p in cands]
        self._multi[slot_id] = matched
        for p in matched:
            self._health[(slot_id, p)] = SlotHealth()
        return len(matched) == len(deduped)

    def set_active(self, slot_id: str, active: str | list[str]) -> dict[str, Any]:
        spec, cands = self._spec(slot_id), self._cands[slot_id]
        if spec.mode == "single":
            if not isinstance(active, str):
                raise ValueError(f"Single slot '{slot_id}' requires a provider_id string.")
            if active != BUILTIN_PROVIDER_ID and active not in cands:
                raise KeyError(f"Provider '{active}' not registered for slot '{slot_id}'.")
            self._single[slot_id] = active
            self._desired_single[slot_id] = active
            self._health[(slot_id, active)] = SlotHealth()
        else:
            if not isinstance(active, list) or not all(isinstance(p, str) for p in active):
                raise ValueError(f"Multi slot '{slot_id}' requires a list of provider_ids.")
            chosen = list(dict.fromkeys(active))
            for pid in chosen:
                if pid not in cands:
                    raise KeyError(f"Provider '{pid}' not registered for slot '{slot_id}'.")
            self._health.update({(slot_id, pid): SlotHealth() for pid in chosen})
            self._multi[slot_id] = chosen
            self._desired_multi[slot_id] = list(chosen)
        return self.slot_snapshot(slot_id)

    def get_active(self, slot_id: str) -> str | list[str]:
        return self._single[slot_id] if self._spec(slot_id).mode == "single" else list(self._multi[slot_id])

    def is_circuit_open(self, slot_id: str, provider_id: str) -> bool:
        h = self._health.get((slot_id, provider_id))
        return bool(h and h.circuit_open_until > time.time())

    @staticmethod
    def _task() -> asyncio.Task[Any] | None:
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    def _current(self, slot_id: str, provider_id: str, candidate: SlotCandidate | None) -> bool:
        current = self._cands.get(slot_id, {}).get(provider_id)
        if current is None or candidate is not None:
            return current is not None and current is candidate
        task = self._task()
        if task is None:
            return True
        observed = self._observed.get(task, {}).get(slot_id, {})
        return provider_id not in observed or observed[provider_id] is self._registrations[(slot_id, provider_id)]

    def record_success(self, slot_id: str, provider_id: str, *, candidate: SlotCandidate | None = None) -> None:
        if self._current(slot_id, provider_id, candidate):
            self._health[(slot_id, provider_id)] = SlotHealth()

    def record_failure(
        self, slot_id: str, provider_id: str, error: BaseException | str, *, candidate: SlotCandidate | None = None,
    ) -> SlotHealth:
        if not self._current(slot_id, provider_id, candidate):
            return SlotHealth()
        h = self._health.setdefault((slot_id, provider_id), SlotHealth())
        now = time.time()
        h.error_count += 1
        h.last_error = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
        h.last_error_at = now
        if h.error_count >= self._max_failures:
            h.circuit_open_until = now + self._cooldown
        return h

    def get_active_candidates(self, slot_id: str) -> list[SlotCandidate]:
        """Report from this task, or pass candidate= explicitly when delegating work."""
        spec, cands = self._spec(slot_id), self._cands[slot_id]
        if spec.mode == "single":
            pid = self._single[slot_id]
            if pid not in cands or self.is_circuit_open(slot_id, pid):
                pid = BUILTIN_PROVIDER_ID
            active = [cands[pid]] if pid in cands else []
        else:
            active = [cands[p] for p in self._multi[slot_id] if p in cands and not self.is_circuit_open(slot_id, p)]
        if (task := self._task()) is not None:
            self._observed.setdefault(task, {})[slot_id] = {
                c.provider_id: self._registrations[(slot_id, c.provider_id)] for c in active
            }
        return active

    async def _invoke_current(self, candidate, args, kwargs, limit, *, adapter=None, builtin=False):
        # Validate in the worker (or scheduled coroutine), after any waiting for capacity.
        def start():
            if not self._current(candidate.slot_id, candidate.provider_id, candidate):
                raise LookupError("Provider was unloaded.")
            if adapter is not None:
                return adapter(candidate.handler)
            return candidate.handler(*args, **kwargs)

        async def run_async():
            return await start()

        callback = run_async if is_async_callback(candidate.handler) else start
        return await _call(callback, (), {}, limit, builtin=builtin)

    async def invoke_selected(self, candidate: SlotCandidate, invoke: Any) -> Any:
        """Use the same timeout for custom decision and pacing adapters as direct calls."""
        return await self._invoke_current(candidate, (), {}, self._timeout, adapter=invoke)

    async def invoke(self, slot_id: str, *args: Any, timeout: float | None = None, **kwargs: Any) -> Any:
        if self._spec(slot_id).mode != "single":
            raise ValueError(f"Slot '{slot_id}' is multi-select; use invoke_all().")
        limit, cands, pid = (self._timeout if timeout is None else timeout), self._cands[slot_id], self._single[slot_id]
        if pid != BUILTIN_PROVIDER_ID and pid in cands and not self.is_circuit_open(slot_id, pid):
            cand = cands[pid]
            try:
                res = await self._invoke_current(cand, args, kwargs, limit)
                self.record_success(slot_id, pid, candidate=cand)
                return res
            except Exception as exc:
                self.record_failure(slot_id, pid, exc, candidate=cand)
                logger.warning("Slot '%s' provider '%s' failed (%s); falling back to builtin.", slot_id, pid, exc)
        if (builtin := cands.get(BUILTIN_PROVIDER_ID)) is None:
            raise LookupError(f"No '{BUILTIN_PROVIDER_ID}' provider registered for slot '{slot_id}'.")
        return await self._invoke_current(builtin, args, kwargs, limit, builtin=True)

    async def invoke_all(self, slot_id: str, *args: Any, timeout: float | None = None, **kwargs: Any) -> dict[str, Any]:
        if self._spec(slot_id).mode != "multi":
            raise ValueError(f"Slot '{slot_id}' is single-select; use invoke().")
        limit, out = (self._timeout if timeout is None else timeout), {}
        cands = self._cands[slot_id]
        for cand in self.get_active_candidates(slot_id):
            if cands.get(cand.provider_id) is not cand:
                continue
            try:
                out[cand.provider_id] = await self._invoke_current(cand, args, kwargs, limit)
                self.record_success(slot_id, cand.provider_id, candidate=cand)
            except Exception as exc:
                self.record_failure(slot_id, cand.provider_id, exc, candidate=cand)
                logger.warning("Multi-slot '%s' provider '%s' failed: %s", slot_id, cand.provider_id, exc)
        return out

    def remove_plugin(self, plugin_id: str) -> None:
        for sid, spec in self._specs.items():
            gone = [p for p, c in self._cands[sid].items() if c.plugin_id == plugin_id]
            for pid in gone:
                self._cands[sid].pop(pid, None)
                self._registrations.pop((sid, pid), None)
                self._health.pop((sid, pid), None)
            if spec.mode == "single" and self._single[sid] in gone:
                self._single[sid] = BUILTIN_PROVIDER_ID
            elif spec.mode == "multi":
                self._multi[sid] = [p for p in self._multi[sid] if p not in gone]

    def slot_snapshot(self, slot_id: str) -> dict[str, Any]:
        spec, now = self._spec(slot_id), time.time()
        cands = sorted(self._cands[slot_id].values(), key=lambda c: (not c.is_builtin, c.priority, c.provider_id))
        if spec.mode == "single":
            desired = self._desired_single.get(slot_id, self._single[slot_id])
            pending = [desired] if desired != self._single[slot_id] else []
        else:
            pending = [pid for pid in self._desired_multi.get(slot_id, ()) if pid not in self._multi[slot_id]]
        return {
            "slot_id": spec.slot_id, "title": spec.title, "description": spec.description,
            "owner": spec.owner, "mode": spec.mode, "active": self.get_active(slot_id),
            "pending": pending,
            "candidates": [
                {
                    "provider_id": c.provider_id, "plugin_id": c.plugin_id, "label": c.label,
                    "description": c.description, "is_builtin": c.is_builtin,
                    "healthy": (h := self._health.get((slot_id, c.provider_id), SlotHealth())).circuit_open_until <= now and h.error_count == 0,
                    "circuit_open": h.circuit_open_until > now, "error_count": h.error_count, "last_error": h.last_error,
                }
                for c in cands
            ],
        }

    def snapshot(self) -> dict[str, Any]:
        return {"slots": [self.slot_snapshot(sid) for sid in self._specs]}

    def slots_for_plugin(self, plugin_id: str) -> list[str]:
        return [f"{s}:{p}" for s, m in self._cands.items() for p, c in m.items() if c.plugin_id == plugin_id]
