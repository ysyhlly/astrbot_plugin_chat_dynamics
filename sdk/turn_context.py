"""Active Core reply-turn media staging context for LLM tools running inside ``tool_loop_agent``."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

MAX_STAGED_ATTACHMENTS_PER_TURN = 6


@dataclass(slots=True)
class ActiveTurnStaging:
    """Mutable attachment staging container bound to a single in-flight Core reply turn."""

    umo: str
    ctx_extra: dict[str, Any] | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    staged_sticker_ids: list[str] = field(default_factory=list)
    closed: bool = field(default=False, init=False)

    def add_attachment(self, attachment: dict[str, Any]) -> bool:
        if self.closed or not isinstance(attachment, dict) or len(self.attachments) >= MAX_STAGED_ATTACHMENTS_PER_TURN:
            return False
        att = dict(attachment)
        if not any(str(att.get(k) or "").strip() for k in ("file_path", "url", "base64")):
            return False
        self.attachments.append(att)
        if sid := str(att.get("sticker_id") or "").strip():
            if sid not in self.staged_sticker_ids:
                self.staged_sticker_ids.append(sid)
        if isinstance(self.ctx_extra, dict):
            self.ctx_extra["_staged_attachments"] = list(self.attachments)
            if self.staged_sticker_ids:
                existing = [str(x).strip() for x in (self.ctx_extra.get("staged_sticker_ids") or ()) if str(x).strip()]
                for sid in self.staged_sticker_ids:
                    if sid not in existing:
                        existing.append(sid)
                self.ctx_extra["staged_sticker_ids"] = existing
        return True


_ACTIVE_TURN: ContextVar[ActiveTurnStaging | None] = ContextVar("_dynamics_active_turn_staging", default=None)


class TurnStagingRegistry:
    """Combines async ``ContextVar`` scoping with a UMO fallback stack for tool attachment staging."""

    def __init__(self) -> None:
        self._by_umo: dict[str, list[ActiveTurnStaging]] = {}

    @contextmanager
    def open(self, umo: str, ctx_extra: dict[str, Any] | None = None) -> Iterator[ActiveTurnStaging]:
        key = str(umo or "").strip()
        state = ActiveTurnStaging(umo=key, ctx_extra=ctx_extra)
        tok = _ACTIVE_TURN.set(state)
        stack = self._by_umo.setdefault(key, [])
        stack.append(state)
        try:
            yield state
        finally:
            state.closed = True
            _ACTIVE_TURN.reset(tok)
            if stack and stack[-1] is state:
                stack.pop()
            else:
                # Concurrent turns can finish in any order, including after clear().
                stack[:] = [entry for entry in stack if entry is not state]
            if not stack and self._by_umo.get(key) is stack:
                self._by_umo.pop(key)

    def resolve(self, umo: str = "") -> ActiveTurnStaging | None:
        key = str(umo or "").strip()
        cur = _ACTIVE_TURN.get()
        if cur is not None:
            # An inherited binding must never fall through to a different reply,
            # even when a new turn for the exact same room has started.
            if cur.closed or (key and cur.umo != key):
                return None
            if not any(entry is cur for entry in self._by_umo.get(cur.umo, ())):
                return None
            return cur
        if key and (stack := self._by_umo.get(key)):
            return stack[-1]
        return None

    def has_active_turn(self, umo: str = "") -> bool:
        return self.resolve(umo) is not None

    def status(self, umo: str = "") -> str:
        """Only 'inactive' means there was no Core turn binding at all."""
        if self.has_active_turn(umo):
            return "active"
        return "expired" if _ACTIVE_TURN.get() is not None else "inactive"

    def stage_attachment(self, umo: str, attachment: dict[str, Any]) -> bool:
        target = self.resolve(umo)
        if target is None:
            return False
        return target.add_attachment(attachment)

    def clear(self) -> None:
        for stack in self._by_umo.values():
            for state in stack:
                state.closed = True
        self._by_umo.clear()
