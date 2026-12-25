"""Per-room debounce timers with independent per-speaker input windows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..defaults import DEFAULT_DEBOUNCE_MAX_CAP
from ..models import DebounceItem, DebounceResult
from .turn_lifecycle import SessionStamp, TurnQueue


@dataclass(slots=True)
class SpeakerWindow:
    started_at: float
    deadline: float | None = None
    coalesces: int = 0

    def metadata(self) -> dict:
        return {"pending_started_at": self.started_at, "input_deadline": self.deadline, "coalesce_count": self.coalesces}


@dataclass(slots=True)
class _DebounceSlot:
    umo: str
    user_id: str
    items: list[DebounceItem] = field(default_factory=list)
    start_time: float = 0.0
    cap_started_at: float = 0.0
    last_touch_time: float = 0.0
    due_at: float = 0.0
    eff_cap: float = DEFAULT_DEBOUNCE_MAX_CAP
    was_extended: bool = False
    direct_speakers: set[str] = field(default_factory=set)
    first_direct: str = ""
    cap_timer: asyncio.TimerHandle | None = None
    deferred_while_busy: bool = False
    dropped_fragments: int = 0
    windows: dict[str, SpeakerWindow] = field(default_factory=dict)
    generation: int = 0
    stamp: SessionStamp | None = None
    observe_only: bool = False
    epoch: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer_task: asyncio.Task[None] | None = None
    on_flush: Callable[[DebounceResult], Awaitable[None]] | None = None

    def cancel_cap(self) -> None:
        if self.cap_timer is not None:
            self.cap_timer.cancel()
            self.cap_timer = None

    def reset(self, max_cap: float) -> None:
        self.cancel_cap()
        self.first_direct = ""
        self.items.clear()
        self.was_extended = False
        self.direct_speakers.clear()
        self.deferred_while_busy = False
        self.dropped_fragments = 0
        self.windows.clear()
        self.stamp = None
        self.start_time = self.cap_started_at = self.due_at = 0.0
        self.eff_cap = max_cap

    def metadata(self, now: float, user_id: str, room: bool, queue: TurnQueue) -> dict:
        speakers = {item.user_id for item in self.items if item.user_id}
        per_user = {uid: {**window.metadata(), "has_direct_tail": uid in self.direct_speakers}
                    for uid, window in self.windows.items() if uid in speakers}
        return {
            "start_time": self.start_time,
            "end_time": now,
            "duration": max(0.0, round(now - self.start_time, 3)),
            "was_extended": self.was_extended,
            "room_batch": room,
            "dropped_fragments": self.dropped_fragments,
            "session_generation": self.generation,
            "observe_only": self.observe_only,
            "_session_stamp": self.stamp,
            "_members": {uid: queue.reserve(self.umo, uid) for uid in speakers},
            "_windows": per_user,
            **per_user.get(user_id, SpeakerWindow(self.start_time).metadata()),
            "has_direct_tail": bool(self.direct_speakers),
        }


def member_metadata(turn: DebounceResult, uid: str) -> dict:
    """Do not propagate the primary speaker's completion budget to another plan."""
    meta = turn.metadata.copy()
    members = meta.pop("_members", {})
    if uid in members:
        meta["_members"] = {uid: members[uid]}
    window = meta.pop("_windows", {}).get(uid)
    if window:
        meta.update(window)
        meta["start_time"] = window["pending_started_at"]
        meta["duration"] = max(0.0, round(turn.end_time - meta["start_time"], 3))
    return meta
