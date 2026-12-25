"""Bind a slow photo tool to the exact reply which requested it, never just a room."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass

from .turn_context import _ACTIVE_TURN, ActiveTurnStaging


@dataclass(slots=True)
class SnapshotTurn:
    turn: ActiveTurnStaging
    sender_id: str
    persona_id: str
    active: bool = True
    claimed: bool = False

    def claim(self, umo: str, sender_id: str, persona_id: str) -> bool:
        if (
            not self.active
            or self.turn.closed
            or not umo
            or self.turn.umo != umo
            or not self.sender_id
            or self.sender_id != sender_id
            or self.persona_id != persona_id
            or self.claimed
            or self.turn.attachments
        ):
            return False
        self.claimed = True
        return True

    def attach(self, path: str, job_id: str) -> bool:
        if not self.active or not self.claimed or self.turn.attachments or not path or not job_id:
            return False
        return self.turn.add_attachment({"type": "image", "file_path": path, "job_id": job_id})


_current: ContextVar[SnapshotTurn | None] = ContextVar("dynamics_snapshot_turn", default=None)


def current() -> SnapshotTurn | None:
    return _current.get()


def job_context() -> Context:
    """Carry the submitting turn, never another job's turn or a caller's budget permits."""
    ctx = Context()
    if (turn := _ACTIVE_TURN.get()) is not None:
        ctx.run(_ACTIVE_TURN.set, turn)
        if (binding := current()) is not None and binding.turn is turn:
            ctx.run(_current.set, binding)
    return ctx


@contextmanager
def bind(turn: ActiveTurnStaging, sender_id: str, persona_id: str):
    binding = SnapshotTurn(turn, sender_id, persona_id)
    token = _current.set(binding)
    try:
        yield binding
    finally:
        binding.active = False
        _current.reset(token)
