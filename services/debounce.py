"""Sliding-window burst debounce aggregation (碎发聚合) with incompleteness stretching."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..defaults import (
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
    DEFAULT_DIRECT_TAIL_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_MAX_FRAGMENTS,
    DEFAULT_MAX_TURN_CHARS,
    DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
    DEFAULT_PENDING_INPUT_TIMEOUT,
)
from ..models import DebounceItem, DebounceResult
from .debounce_queue import ReadyBatches
from .debounce_state import SpeakerWindow, _DebounceSlot
from .graph_identity import match_bot_call as match_bot_call
from .pending_input import IncompletenessDetector, PendingInputManager, SoftTimeoutCallback
from .turn_lifecycle import SessionStamp, TurnQueue

_TOPIC_SHIFT_RE = re.compile(r"^(?:换(?:一?个|下)?话题|另一个问题|另外问(?:个|一下)|说个别的|与此无关)")
_CORRECTION_RE = re.compile(
    r"^(?:(?:我|刚才|刚刚|刚|上(?:一)?条|前面){0,3}(?:说错|写错|打错|记错|弄错|搞错|口误|更正|纠正|改成|改为|改到)"
    r"|不对[，,。！! ]*(?:应该)?是|不是[^，,。！？\n]{1,24}[，, ]+(?:而|应该)?是)"
)
ROOM_SLOT_KEY = "__room__"
_BUSY_RESUME_SHORT_DELAY = 0.05
_SHORT_QUESTION_SECONDS = 0.60
_NAME_CALL_SECONDS = 0.75
_SHORT_QUESTION_RE = re.compile(
    r"(?:.[吗呢]|怎么(?:了|办|样|看|说)|为(?:什么|啥)|干(?:嘛|啥)|做什么|在哪(?:里|儿)?|"
    r"几(?:点|岁)(?:了)?|多少(?:钱)?|是(?:谁|什么|啥)|在不在|行不行|好不好|可不可以|有没有|了没)[呀啊哦~～]*$"
)
_NAME_SEPARATOR = " ，,：:、\t\n"


class DebounceBuffer:
    """Sliding-window debounce supporting per-user and room-level batching with busy-pause."""

    def __init__(
        self,
        *,
        base_cooldown: float = DEFAULT_DEBOUNCE_SECONDS,
        extended_cooldown: float = DEFAULT_EXTENDED_COOLDOWN,
        max_cap: float = DEFAULT_DEBOUNCE_MAX_CAP,
        max_fragments: int = DEFAULT_MAX_FRAGMENTS,
        max_turn_chars: int = DEFAULT_MAX_TURN_CHARS,
        room_batch_enabled: bool = True,
        direct_tail_seconds: float = DEFAULT_DIRECT_TAIL_SECONDS,
        direct_complete_tail_seconds: float = DEFAULT_DIRECT_COMPLETE_TAIL_SECONDS,
        pending_input_timeout: float = DEFAULT_PENDING_INPUT_TIMEOUT,
        pending_input_soft_timeout: float = DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        detector: IncompletenessDetector | None = None,
    ) -> None:
        self.base_cooldown = max(0.05, float(base_cooldown))
        self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown))
        self.max_cap = max(0.05, float(max_cap))
        self.max_fragments, self.max_turn_chars = max(1, min(64, int(max_fragments))), max(256, int(max_turn_chars))
        self.room_batch_enabled = bool(room_batch_enabled)
        self.direct_tail_seconds = max(0.0, min(10.0, float(direct_tail_seconds)))
        self.direct_complete_tail_seconds = max(0.0, min(10.0, float(direct_complete_tail_seconds)))
        self._clock = clock
        self.detector = detector or IncompletenessDetector()
        self.pending = PendingInputManager(
            pending_input_timeout=pending_input_timeout, pending_input_soft_timeout=pending_input_soft_timeout, clock=clock
        )
        self.queue = TurnQueue()
        self.ready = ReadyBatches(self)
        self._slots: dict[tuple[str, str], _DebounceSlot] = {}
        self._busy_umos: set[str] = set()
        self._master_lock = asyncio.Lock()
        self._session_generations: dict[str, int] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def configure(
        self,
        *,
        base_cooldown: float | None = None,
        extended_cooldown: float | None = None,
        max_cap: float | None = None,
        max_fragments: int | None = None,
        room_batch_enabled: bool | None = None,
        direct_tail_seconds: float | None = None,
        direct_complete_tail_seconds: float | None = None,
        pending_input_timeout: float | None = None,
        pending_input_soft_timeout: float | None = None,
    ) -> None:
        if base_cooldown is not None:
            self.base_cooldown = max(0.05, float(base_cooldown))
        if extended_cooldown is not None:
            self.extended_cooldown = max(self.base_cooldown, float(extended_cooldown))
        elif base_cooldown is not None:
            self.extended_cooldown = max(self.base_cooldown, self.base_cooldown + 2.0)
        if max_cap is not None:
            self.max_cap = max(0.05, float(max_cap))
        if max_fragments is not None:
            self.max_fragments = max(1, min(64, int(max_fragments)))
        if room_batch_enabled is not None:
            self.room_batch_enabled = bool(room_batch_enabled)
        if direct_tail_seconds is not None:
            self.direct_tail_seconds = max(0.0, min(10.0, float(direct_tail_seconds)))
        if direct_complete_tail_seconds is not None:
            self.direct_complete_tail_seconds = max(0.0, min(10.0, float(direct_complete_tail_seconds)))
        self.pending.configure(pending_input_timeout=pending_input_timeout, pending_input_soft_timeout=pending_input_soft_timeout)

    def _effective_direct_tail(self, text: str, *, name_only: bool = False, addressed_clause: str = "") -> float:
        clean = (text or "").strip()
        complete = min(self.direct_complete_tail_seconds, self.direct_tail_seconds)
        # A short vocative lead-in (e.g. “小安，快看！”) often precedes the actual question.
        fragment = addressed_clause.strip("。！？?!~～呀啊 ")
        if fragment and len(fragment) <= 3 and not _SHORT_QUESTION_RE.search(fragment):
            return self.direct_tail_seconds
        if clean and clean[-1] in "。！？?!":
            return complete
        if name_only:
            return min(self.direct_tail_seconds, max(complete, _NAME_CALL_SECONDS))
        if len(clean) >= 10:
            return complete
        if _SHORT_QUESTION_RE.search(clean):
            return min(self.direct_tail_seconds, max(complete, _SHORT_QUESTION_SECONDS))
        return self.direct_tail_seconds

    @staticmethod
    def addressed_clause(text: str, bot_call: str, mentioned: bool) -> str:
        if bot_call and text.casefold().startswith(bot_call.casefold()):
            text = text[len(bot_call):].lstrip(_NAME_SEPARATOR)
        return re.sub(r"^@[^，,：:\s]+[，,：:\s]+", "", text, count=1) if mentioned else text

    def planned_wait(self, text: str, *, direct: bool, incomplete: bool, bot_call: str = "",
                     clause: str = "", base_cooldown: float | None = None) -> float:
        """Plan the wait for a fresh window. A live window also has a remaining deadline."""
        base = max(0.05, base_cooldown) if base_cooldown is not None else self.base_cooldown
        extended = self.extended_cooldown if base <= self.base_cooldown else base + 1.5
        desired = max(base, extended) if incomplete else base
        if direct and not incomplete:
            name_only = bool(bot_call and text.casefold().startswith(bot_call.casefold()) and clause in ("", "啊", "呀", "~", "～"))
            tail = self._effective_direct_tail(text, name_only=name_only, addressed_clause=clause if bot_call else "")
            desired = min(tail, desired)
        return min(self.max_cap, desired)

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    @staticmethod
    def _merge_texts(texts: list[str], *, max_chars: int) -> str:
        joined = "\n".join(t.strip() for t in texts if t and t.strip())
        if len(joined) <= max_chars:
            return joined
        half = max(64, max_chars // 2 - 4)
        return f"{joined[:half]}\n...\n{joined[-half:]}"

    def bound_text(self, text: str) -> str:
        return self._merge_texts([text], max_chars=self.max_turn_chars)

    def _consolidate_items(self, items: list[DebounceItem]) -> str:
        speakers: list[str] = []
        for it in items:
            uid = (it.user_id or "").strip()
            if uid and uid not in speakers:
                speakers.append(uid)
        if len(speakers) > 1:
            lines = [
                f"[{it.sender_name or it.user_id}]: {it.text.strip()}"
                for it in items
                if it.text and it.text.strip()
            ]
            return self._merge_texts(lines, max_chars=self.max_turn_chars)
        return self._merge_texts([it.text for it in items], max_chars=self.max_turn_chars)

    def _seal_locked(self, slot: _DebounceSlot, now: float) -> None:
        """Detach an immutable window before admitting the next fragment, including while busy."""
        if not slot.items or slot.on_flush is None:
            return
        slot.epoch += 1
        if slot.timer_task and slot.timer_task is not asyncio.current_task():
            slot.timer_task.cancel()
        slot.timer_task = None
        items = list(slot.items)
        is_room = slot.user_id == ROOM_SLOT_KEY
        uid = (items[-1].user_id or slot.user_id) if is_room else slot.user_id
        if is_room and slot.direct_speakers:
            uid = next(it.user_id for it in reversed(items) if it.user_id in slot.direct_speakers)
        result = DebounceResult(slot.umo, uid, self._consolidate_items(items), items,
                                slot.metadata(now, uid, is_room, self.queue))
        self.ready.enqueue(result, slot.on_flush)
        slot.reset(self.max_cap)

    def _arm_cap(self, slot: _DebounceSlot, remaining: float) -> None:
        # Busy rooms only need the fixed cap. Do not create a sleeping task per incoming message.
        if slot.cap_timer is not None:
            return
        slot.epoch += 1
        epoch = slot.epoch
        if slot.timer_task and slot.timer_task is not asyncio.current_task():
            slot.timer_task.cancel()
        slot.timer_task = None
        slot.deferred_while_busy = True

        def expire() -> None:
            if not self._closed and slot.epoch == epoch:
                slot.cap_timer = None
                slot.timer_task = self._spawn(self._timer_worker(slot, epoch, 0))

        slot.cap_timer = asyncio.get_running_loop().call_later(remaining, expire)

    def _arm(self, slot: _DebounceSlot, delay: float) -> None:
        slot.cancel_cap()
        slot.epoch += 1
        if slot.timer_task and slot.timer_task is not asyncio.current_task():
            slot.timer_task.cancel()
        slot.timer_task = self._spawn(self._timer_worker(slot, slot.epoch, delay))

    async def set_umo_busy(self, umo: str, busy: bool) -> None:
        """Pause flushes while a UMO is generating/sending, then dispatch accumulated items on idle."""
        slots: list[_DebounceSlot] = []
        async with self._master_lock:
            if self._closed:
                return
            if busy:
                self._busy_umos.add(umo)
                return
            self._busy_umos.discard(umo)
            slots = [slot for (s_umo, _), slot in self._slots.items() if s_umo == umo]
            self.ready.start(umo)

        now = float(self._clock())
        for slot in slots:
            async with slot.lock:
                if self._closed or not slot.items or umo in self._busy_umos:
                    continue
                if now - slot.cap_started_at >= slot.eff_cap:
                    self._seal_locked(slot, now)
                    self.ready.start(umo)
                    continue
                remaining = slot.due_at - now
                if slot.deferred_while_busy or not slot.timer_task or slot.timer_task.done() or remaining <= _BUSY_RESUME_SHORT_DELAY:
                    slot.deferred_while_busy = False
                    delay = min(max(_BUSY_RESUME_SHORT_DELAY, remaining), slot.cap_started_at + slot.eff_cap - now)
                    slot.due_at = now + delay
                    self._arm(slot, delay)

    async def ingest(
        self,
        umo: str,
        user_id: str,
        text: str,
        event: Any,
        on_flush: Callable[[DebounceResult], Awaitable[None]],
        *,
        sender_name: str = "",
        msg_id: str = "",
        reply_to_id: str = "",
        mentioned_users: list[str] | None = None,
        image_attachments: list[dict[str, Any]] | None = None,
        immediate: bool = False,
        room_batch: bool = False,
        direct_tail: bool = False,
        bot_call: str = "",
        addressed_elsewhere: bool = False,
        base_cooldown: float | None = None,
        dispatch_async: bool = False,
        stamp: SessionStamp | None = None,
        observe_only: bool = False,
        on_claim: Callable[[DebounceResult], None] | None = None,
    ) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        now = float(self._clock())
        use_room_slot = bool(room_batch and self.room_batch_enabled)
        slot_user_id = ROOM_SLOT_KEY if use_room_slot else user_id
        key = (umo, slot_user_id)
        generation = stamp.generation if stamp is not None else self.generation(umo)
        sync_flush = False

        async with self._master_lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            if generation != self.generation(umo):
                return
            slot = self._slots.get(key)
            if slot is None:
                if len(self._slots) >= 512:
                    idle_keys = [k for k, s in self._slots.items() if not s.items and (s.timer_task is None or s.timer_task.done())]
                    for k in idle_keys[:128]:
                        self._slots.pop(k, None)
                slot = _DebounceSlot(umo=umo, user_id=slot_user_id)
                self._slots[key] = slot

        async with slot.lock:
            if self._closed:
                raise RuntimeError("DebounceBuffer is closed.")
            if generation != self.generation(umo) or self._slots.get(key) is not slot:
                return
            is_busy = umo in self._busy_umos
            bounded_text = self.bound_text(clean)
            item = DebounceItem(
                text=bounded_text, event=event, timestamp=now, msg_id=msg_id, reply_to_id=reply_to_id,
                mentioned_users=list(mentioned_users or ()), image_attachments=list(image_attachments or ()),
                user_id=user_id, sender_name=sender_name or user_id,
            )
            clause = self.addressed_clause(bounded_text, bot_call, bool(direct_tail and mentioned_users))
            topic_shift = bool(_TOPIC_SHIFT_RE.match(clause))
            # Shadow turns never claim a live request. An expired batch is closed before insertion.
            if slot.items and (slot.observe_only != observe_only or now - slot.cap_started_at >= slot.eff_cap):
                slot.observe_only |= observe_only
                self._seal_locked(slot, now)
                self.ready.start(umo)
            pending = None if observe_only else self.pending.pending_for(umo, user_id, now=now)
            if pending and addressed_elsewhere:
                return
            if not observe_only and not addressed_elsewhere and not topic_shift and _CORRECTION_RE.match(clause):
                # A full question and its correction need not occupy separate queue entries.
                if (stamp and user_id in slot.direct_speakers and len(slot.items) >= self.max_fragments
                        and self.ready.has_capacity(umo)):
                    self._seal_locked(slot, now)
                    self.ready.start(umo)
                if user_id not in slot.windows and self.ready.correct(umo, item):
                    return
            # A newer question is a barrier to pulling an older generation into this window.
            can_claim = bool(pending and not topic_shift and user_id not in slot.windows
                             and self.ready.has_capacity(umo) and not self.ready.has_waiting(umo, user_id)
                             and len(slot.items) + len(pending.items) < self.max_fragments)
            if can_claim and pending.result.metadata.get("has_direct_tail"):
                direct_tail = True
            if slot.direct_speakers and not direct_tail and (addressed_elsewhere or user_id not in slot.direct_speakers):
                # A bystander cannot split, evict or retime a direct request.
                if user_id not in slot.direct_speakers:
                    if len(slot.items) < self.max_fragments:
                        slot.items.append(item)
                        slot.windows.setdefault(user_id, SpeakerWindow(now))
                    else:
                        slot.dropped_fragments += 1
                return
            if slot.items and topic_shift:
                self._seal_locked(slot, now)
            while len(slot.items) >= self.max_fragments:
                victim = next((i for i, it in enumerate(slot.items) if it.user_id not in slot.direct_speakers), None)
                if victim is None or not (direct_tail or slot.direct_speakers):
                    self._seal_locked(slot, now)
                    break
                dropped = slot.items.pop(victim)
                slot.dropped_fragments += 1
                if not any(it.user_id == dropped.user_id for it in slot.items):
                    slot.windows.pop(dropped.user_id, None)
            slot.on_flush = on_flush
            slot.last_touch_time = now

            if not slot.items:
                slot.generation, slot.stamp, slot.observe_only = generation, stamp, observe_only
            if topic_shift and not addressed_elsewhere and pending and pending.awaiting_input:
                self.pending.clear_user(umo, user_id)
            if not can_claim:
                prior_items, prior_start, prior_deadline, prior_coalesces = [], 0.0, None, 0
            else:
                prior_items, prior_start, prior_deadline, prior_coalesces = self.pending.claim_for_user(umo, user_id, now=now)
            if prior_items:
                if slot.items:
                    slot.items[:] = sorted([*prior_items, *slot.items], key=lambda it: it.timestamp)
                else:
                    slot.items[:] = prior_items
                    slot.cap_started_at = slot.start_time = now
                slot.start_time = min(slot.start_time, prior_start)
                slot.windows[user_id] = SpeakerWindow(prior_start, prior_deadline, prior_coalesces + 1)

            if not slot.items:
                slot.start_time = slot.cap_started_at = now
            slot.windows.setdefault(user_id, SpeakerWindow(now))
            if direct_tail:
                slot.first_direct = slot.first_direct or user_id
                slot.direct_speakers.add(user_id)

            slot.items.append(item)
            if prior_items and on_claim is not None:
                on_claim(pending.result)

            same_speaker_texts = [it.text for it in slot.items if not it.user_id or it.user_id == user_id]
            candidate = self._merge_texts(same_speaker_texts or [bounded_text], max_chars=self.max_turn_chars)
            # Check the latest clause separately so a leading call or earlier sentence cannot hide “等一下”.
            incomplete = self.detector.is_incomplete(candidate) or (
                bool(slot.direct_speakers) and clause != candidate and self.detector.is_incomplete(clause)
            )
            if incomplete:
                slot.was_extended = True

            if not slot.due_at:
                slot.eff_cap = self.max_cap
            remaining_cap = slot.cap_started_at + slot.eff_cap - now
            desired = self.planned_wait(bounded_text, direct=bool(slot.direct_speakers), incomplete=incomplete,
                                        bot_call=bot_call, clause=clause, base_cooldown=base_cooldown)

            if immediate or remaining_cap <= 0:
                self._seal_locked(slot, now)
                sync_flush = not is_busy and not dispatch_async
            else:
                delay = min(desired, remaining_cap)
                if slot.first_direct and slot.first_direct != user_id and slot.due_at:
                    delay = min(delay, max(0.0, slot.due_at - now))
                slot.due_at = now + delay
                if is_busy:
                    self._arm_cap(slot, remaining_cap)
                else:
                    self._arm(slot, delay)

        if sync_flush:
            await self.ready.flush(umo)
        else:
            self.ready.start(umo)

    async def _timer_worker(self, slot: _DebounceSlot, epoch: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        async with slot.lock:
            if self._closed or slot.epoch != epoch or not slot.items:
                return
            now = float(self._clock())
            remaining = slot.cap_started_at + slot.eff_cap - now
            if slot.umo in self._busy_umos and remaining > 0:
                self._arm_cap(slot, remaining)
                return
            self._seal_locked(slot, now)
        # The timer already owns a background task. Drain its admitted window here
        # so closing or waiting for the timer also observes the actual dispatch.
        room = self.ready.rooms.get(slot.umo)
        if room and not room.running and slot.umo not in self._busy_umos:
            await self.ready.flush(slot.umo)

    def generation(self, umo: str) -> int:
        return self._session_generations.get(umo, 0)

    def begin_judging(self, result: DebounceResult, *, user_id: str = "", items: list[DebounceItem] | None = None) -> None:
        self.pending.begin_judging(result, user_id=user_id or result.user_id, items=items or result.items)

    def is_turn_current(self, result: DebounceResult | None) -> bool:
        if result is None or not self.pending.is_current(result):
            return False
        members = result.metadata.get("_members")
        return (result.metadata.get("session_generation", 0) == self.generation(result.umo)
                and (not members or any(not token.cancelled for token in members.values())))

    def finish_judging(self, result: DebounceResult | None) -> None:
        self.pending.finish_judging(result)

    def defer_pending_turn(
        self, result: DebounceResult, *, target_user_id: str, target_items: list[DebounceItem],
        use_soft_timeout: bool, on_soft_timeout: SoftTimeoutCallback | None,
    ) -> bool:
        if self._closed:
            return False
        return self.pending.defer_turn(
            result, target_user_id=target_user_id, target_items=target_items,
            use_soft_timeout=use_soft_timeout, on_soft_timeout=on_soft_timeout,
            spawn_fn=self._spawn, merge_fn=self._consolidate_items,
        )

    def evict_session(self, umo: str) -> None:
        """Synchronously evict slots and pending state for an LRU-evicted UMO."""
        self.ready.clear_session(umo)
        self.queue.clear_session(umo)
        self.pending.clear_session(umo)
        self._session_generations[umo] = self._session_generations.get(umo, 0) + 1
        self._busy_umos.discard(umo)
        for k in [k for k in self._slots if k[0] == umo]:
            slot = self._slots.pop(k)
            slot.cancel_cap()
            slot.epoch += 1
            if slot.timer_task and not slot.timer_task.done():
                slot.timer_task.cancel()

    async def reset_session(self, umo: str) -> None:
        self.ready.clear_session(umo)
        self.queue.clear_session(umo)
        self.pending.clear_session(umo)
        async with self._master_lock:
            self._session_generations[umo] = self._session_generations.get(umo, 0) + 1
            self._busy_umos.discard(umo)
            keys = [k for k in self._slots if k[0] == umo]
            slots = [self._slots.pop(k) for k in keys]
        for slot in slots:
            async with slot.lock:
                slot.epoch += 1
                slot.reset(self.max_cap)
                if slot.timer_task and not slot.timer_task.done():
                    slot.timer_task.cancel()

    def active_slot_count(self, umo: str = "") -> int:
        if umo:
            return sum(1 for (s_umo, _), s in self._slots.items() if s_umo == umo and s.items)
        return sum(1 for s in self._slots.values() if s.items)

    def pending_fragment_count(self, umo: str = "") -> int:
        return self.ready.pending_count(umo) + sum(
            len(s.items) for (key, _), s in self._slots.items() if not umo or key == umo
        )

    async def flush_session(self, umo: str, user_id: str = "") -> int:
        """Manually flush pending debounce slots for a UMO (or single user) out-of-lock."""
        now = float(self._clock())
        async with self._master_lock:
            slots = [
                slot
                for (s_umo, s_uid), slot in self._slots.items()
                if s_umo == umo and (not user_id or s_uid == user_id)
            ]
        count = 0
        for slot in slots:
            async with slot.lock:
                if slot.items and slot.on_flush:
                    self._seal_locked(slot, now)
                    count += 1
        await self.ready.flush(umo)
        return count

    def owns_fragment(self, umo: str, user_id: str, msg_id: str) -> bool:
        """A self-quote can continue this request only if it points into the current window."""
        if self.ready.owns_fragment(umo, user_id, msg_id):
            return True
        if pending := self.pending.pending_for(umo, user_id, now=float(self._clock())):
            if any(item.msg_id == msg_id for item in pending.items):
                return True
        return any(item.user_id == user_id and item.msg_id == msg_id
                   for key in (user_id, ROOM_SLOT_KEY) if (slot := self._slots.get((umo, key))) for item in slot.items)

    async def discard_user(self, umo: str, user_id: str, *, discarded: list[DebounceItem] | None = None) -> bool:
        """Cancel exactly the current generation. All slot mutations are synchronous on this loop."""
        if discarded is not None and (pending := self.pending.pending_for(umo, user_id, now=float(self._clock()))):
            discarded.extend(pending.items)
        had = self.queue.cancel(umo, user_id)
        self.ready.discard_user(umo, user_id)
        had = self.pending.clear_user(umo, user_id) or had
        # No await between invalidating member tokens and removing their open fragments.
        for key in (user_id, ROOM_SLOT_KEY):
            slot = self._slots.get((umo, key))
            if not slot or user_id not in slot.windows:
                continue
            had = True
            if discarded is not None:
                discarded.extend(it for it in slot.items if it.user_id == user_id)
            slot.items[:] = [it for it in slot.items if it.user_id != user_id]
            slot.direct_speakers.discard(user_id)
            slot.windows.pop(user_id)
            if slot.first_direct == user_id:
                slot.first_direct = next((it.user_id for it in slot.items if it.user_id in slot.direct_speakers), "")
            if slot.items:
                slot.start_time = slot.items[0].timestamp
            else:
                slot.epoch += 1
                slot.reset(self.max_cap)
                if slot.timer_task:
                    slot.timer_task.cancel()
        return had

    async def close(self) -> None:
        self._closed = True
        self.ready.clear()
        self.queue.clear()
        self.pending.close()
        async with self._master_lock:
            self._busy_umos.clear()
            slots = list(self._slots.values())
            self._slots.clear()
        for slot in slots:
            slot.cancel_cap()
            if slot.timer_task and not slot.timer_task.done():
                slot.timer_task.cancel()
        current = asyncio.current_task()
        pending = [t for t in list(self._background_tasks) if t is not current and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
