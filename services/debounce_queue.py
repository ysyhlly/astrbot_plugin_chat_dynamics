"""Bounded per-session FIFO between aggregation and the scheduler's turn lock."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..models import DebounceItem, DebounceResult

if TYPE_CHECKING:
    from .debounce import DebounceBuffer

logger = logging.getLogger("chat_dynamics.debounce")
MAX_READY_BATCHES = 32
# Hooks may submit a follow-up and await ingress. Never wait for the callback we are inside.
_dispatching: ContextVar[object | None] = ContextVar("debounce_dispatching", default=None)


@dataclass(slots=True, eq=False)
class _Batch:
    turn: DebounceResult
    callback: Callable[[DebounceResult], Awaitable[None]]
    done: asyncio.Event = field(default_factory=asyncio.Event)
    started: set[str] = field(default_factory=set)
    closed: set[str] = field(default_factory=set)
    corrections: dict[str, list[DebounceItem]] = field(default_factory=dict)

    def waiting(self, uid: str) -> bool:
        meta = self.turn.metadata
        member = meta["_members"].get(uid)
        return bool(member and not member.cancelled and uid not in self.started
                    and not meta["observe_only"] and meta["_windows"][uid]["has_direct_tail"])


@dataclass(slots=True)
class _Room:
    waiting: deque[_Batch] = field(default_factory=deque)
    current: _Batch | None = None
    running: bool = False
    marker: object = field(default_factory=object)
    dropped: int = 0


class ReadyBatches:
    """Only one drain per UMO. No model wait, timers or unbounded tasks on admission."""

    def __init__(self, buffer: DebounceBuffer):
        self.buffer = buffer
        self.rooms: dict[str, _Room] = {}
        self.dropped_batches = 0
        self.dropped_fragments = 0

    def has_capacity(self, umo: str) -> bool:
        room = self.rooms.get(umo)
        return room is None or len(room.waiting) < MAX_READY_BATCHES

    @staticmethod
    def _make_room(room: _Room, incoming: _Batch) -> _Batch | None:
        """Protect first requests when a single speaker has queued many separate questions."""
        seen: set[str] = set()
        repeat = None
        for batch in room.waiting:
            speakers = {uid for uid in batch.turn.metadata["_members"] if batch.waiting(uid)}
            if not speakers:
                return batch
            if speakers <= seen and not batch.corrections:
                repeat = batch
            seen.update(speakers)
        if any(incoming.waiting(uid) and uid not in seen for uid in incoming.turn.metadata["_members"]):
            return repeat
        return None

    def _release(self, batch: _Batch) -> None:
        self.buffer.queue.finish_members(batch.turn)
        batch.done.set()

    def enqueue(self, turn: DebounceResult, callback: Callable[[DebounceResult], Awaitable[None]]) -> None:
        room = self.rooms.setdefault(turn.umo, _Room())
        batch = _Batch(turn, callback)
        if len(room.waiting) >= MAX_READY_BATCHES:
            victim = next((b for b in room.waiting if not self.buffer.is_turn_current(b.turn)), None)
            if victim is None and turn.metadata["has_direct_tail"] and not turn.metadata["observe_only"]:
                victim = self._make_room(room, batch)
            dropped = victim or batch
            if self.buffer.is_turn_current(dropped.turn):
                self.dropped_batches += 1
                self.dropped_fragments += len(dropped.turn.items) + sum(map(len, dropped.corrections.values()))
                room.dropped += 1
                if room.dropped == 1 or room.dropped % MAX_READY_BATCHES == 0:
                    logger.warning("Debounce queue full: dropped_batches=%d direct=%s",
                                   room.dropped, dropped.turn.metadata["has_direct_tail"])
            # Reject edits to an older question if a newer one could not be retained.
            for uid in dropped.turn.metadata["_members"]:
                if not dropped.waiting(uid):
                    continue
                for prior in room.waiting:
                    if prior is dropped:
                        break
                    if prior.waiting(uid):
                        prior.closed.add(uid)
                if room.current and room.current.waiting(uid):
                    room.current.closed.add(uid)
            self._release(dropped)
            if victim is None:
                return
            room.waiting.remove(victim)
        room.waiting.append(batch)

    def discard_user(self, umo: str, uid: str) -> None:
        """Release cancelled batches promptly, even when bystanders still hold member tokens."""
        room = self.rooms.get(umo)
        if not room:
            return
        for batch in list(room.waiting):
            meta = batch.turn.metadata
            if uid not in meta["_members"]:
                continue
            batch.corrections.pop(uid, None)
            if not any(not token.cancelled and (not meta["has_direct_tail"] or meta["_windows"][user]["has_direct_tail"])
                       for user, token in meta["_members"].items()):
                room.waiting.remove(batch)
                self._release(batch)
        if not room.running and not room.waiting:
            del self.rooms[umo]

    def pending_count(self, umo: str) -> int:
        return sum(len(batch.turn.items) + sum(map(len, batch.corrections.values()))
                   for key, room in self.rooms.items() if not umo or key == umo for batch in room.waiting)

    def _latest(self, umo: str, uid: str) -> _Batch | None:
        room = self.rooms.get(umo)
        if room is None:
            return None
        for batch in reversed(room.waiting):
            if batch.waiting(uid):
                return batch
        if room.current and room.current.waiting(uid):
            return room.current
        return None

    def has_waiting(self, umo: str, uid: str) -> bool:
        return self._latest(umo, uid) is not None

    def owns_fragment(self, umo: str, uid: str, mid: str) -> bool:
        batch = self._latest(umo, uid)
        return bool(batch and (any(it.user_id == uid and it.msg_id == mid for it in batch.turn.items)
                               or any(it.msg_id == mid for it in batch.corrections.get(uid, ()))))

    def correct(self, umo: str, item: DebounceItem) -> bool:
        """Amend only the latest unstarted question, without taking a running sender's pending input."""
        uid = item.user_id
        batch = self._latest(umo, uid)
        if not batch or uid in batch.closed:
            return False
        stamp = batch.turn.metadata["_session_stamp"]
        if not stamp or any(target != stamp.bot_id for target in item.mentioned_users):
            return False
        if item.reply_to_id and not self.owns_fragment(umo, uid, item.reply_to_id):
            if not any(it.user_id == uid and it.reply_to_id == item.reply_to_id for it in batch.turn.items):
                return False
        changes = batch.corrections.setdefault(uid, [])
        # Bound edits separately so even a full original batch can retain a correction.
        if len(changes) >= min(self.buffer.max_fragments, 4):
            changes.pop(0)
            batch.turn.metadata["dropped_fragments"] += 1
        changes.append(item)
        return True

    def take(self, turn: DebounceResult, uid: str) -> list[DebounceItem]:
        room = self.rooms.get(turn.umo)
        batch = room.current if room else None
        if not batch or batch.turn is not turn:
            return []
        batch.started.add(uid)
        return batch.corrections.pop(uid, [])

    def start(self, umo: str) -> None:
        room = self.rooms.get(umo)
        if room and room.waiting and not room.running and umo not in self.buffer._busy_umos:
            room.running = True
            self.buffer._spawn(self._drain(umo, room))

    async def flush(self, umo: str) -> None:
        """Wait only through work already admitted. Later arrivals cannot starve this caller."""
        room = self.rooms.get(umo)
        if not room or _dispatching.get() is room.marker:
            return
        last = room.waiting[-1] if room.waiting else room.current
        if last is None:
            return
        if not room.running:
            if umo in self.buffer._busy_umos:
                return
            room.running = True
            await self._drain(umo, room, through=last)
        else:
            await last.done.wait()

    async def _drain(self, umo: str, room: _Room, through: _Batch | None = None) -> None:
        try:
            while self.rooms.get(umo) is room and room.waiting and umo not in self.buffer._busy_umos:
                batch = room.current = room.waiting.popleft()
                active = _dispatching.set(room.marker)
                try:
                    if self.buffer.is_turn_current(batch.turn):
                        await batch.callback(batch.turn)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Debounce flush callback failed for %s: %s", umo, exc)
                finally:
                    _dispatching.reset(active)
                    self._release(batch)
                    room.current = None
                if through and through.done.is_set():
                    break
        finally:
            room.running = False
            if self.rooms.get(umo) is room:
                if room.waiting:
                    self.start(umo)
                else:
                    del self.rooms[umo]

    def clear_session(self, umo: str) -> None:
        room = self.rooms.pop(umo, None)
        if room:
            while room.waiting:
                self._release(room.waiting.popleft())

    def clear(self) -> None:
        for umo in list(self.rooms):
            self.clear_session(umo)
