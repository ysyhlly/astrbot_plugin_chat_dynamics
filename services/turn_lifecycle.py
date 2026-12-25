"""Identity and cancellation checks for work that crosses scheduler awaits."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class SessionStamp:
    """Hold the original objects as well as the generation. Switching back to a name is a new session."""

    sess: Any
    dag: Any
    generation: int
    persona_id: str
    bot_id: str
    group_id: str
    is_private: bool

    @classmethod
    def capture(cls, scheduler, sess) -> SessionStamp:
        return cls(sess, sess.dag, scheduler.debounce.generation(sess.umo), sess.persona_id,
                   sess.bot_id, sess.group_id, sess.is_private)

    def current(self, scheduler) -> bool:
        sess = self.sess
        return (
            scheduler._sessions.get(sess.umo) is sess
            and scheduler.debounce.generation(sess.umo) == self.generation
            and sess.dag is self.dag
            and sess.persona_id == self.persona_id and sess.bot_id == self.bot_id
            and sess.group_id == self.group_id and sess.is_private == self.is_private
        )


def same_session(scheduler, sess, turn) -> bool:
    """Receipt commits ignore a member stop after dispatch, but never survive a session change."""
    stamp = turn.metadata.get("_session_stamp")
    if stamp is not None:
        return stamp.sess is sess and stamp.current(scheduler)
    return (scheduler._sessions.get(turn.umo) is sess
            and turn.metadata.get("session_generation", 0) == scheduler.debounce.generation(turn.umo))


def current_turn(scheduler, sess, turn) -> bool:
    return same_session(scheduler, sess, turn) and scheduler.debounce.is_turn_current(turn)


async def emit_if_current(scheduler, stamp: SessionStamp, name: str, event, **kwargs) -> None:
    """An asynchronously scheduled callback may not start until after a reset."""
    if stamp.current(scheduler):
        await scheduler.hub.bus.emit(name, event, **kwargs)


@dataclass(slots=True, eq=False)
class MemberGeneration:
    """Every outstanding operation on this member holds the generation it joined."""

    users: int = 0
    cancelled: bool = False


class TurnQueue:
    """Bridge the gaps before a slot exists and between dequeue and the active delivery.

    All methods run without an await on the scheduler loop. A stop removes the current generation
    immediately. A new request can therefore start even while an older task is unwinding.
    """

    def __init__(self):
        self._active: dict[tuple[str, str], MemberGeneration] = {}

    def reserve(self, umo: str, uid: str) -> MemberGeneration:
        token = self._active.setdefault((umo, uid), MemberGeneration())
        token.users += 1
        return token

    def release(self, umo: str, uid: str, token: MemberGeneration) -> None:
        token.users -= 1
        if not token.users and self._active.get((umo, uid)) is token:
            del self._active[umo, uid]

    def finish_members(self, turn, speakers: set[str] | None = None) -> None:
        """Release completed speakers even when another plan in the same flush is still running."""
        members = turn.metadata.get("_members", {})
        for uid in list(members):
            if speakers is None or uid in speakers:
                self.release(turn.umo, uid, members.pop(uid))

    def cancel(self, umo: str, uid: str) -> bool:
        token = self._active.pop((umo, uid), None)
        if token is None:
            return False
        token.cancelled = True
        return True

    def clear_session(self, umo: str) -> None:
        for room, uid in list(self._active):
            if room == umo:
                self.cancel(umo, uid)

    def clear(self) -> None:
        for token in self._active.values():
            token.cancelled = True
        self._active.clear()
