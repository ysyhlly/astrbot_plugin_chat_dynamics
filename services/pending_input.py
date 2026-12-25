"""Per-speaker pending-input manager for semantic completion waits (`action=wait`)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..defaults import DEFAULT_PENDING_INPUT_SOFT_TIMEOUT, DEFAULT_PENDING_INPUT_TIMEOUT
from ..models import DebounceItem, DebounceResult

logger = logging.getLogger("chat_dynamics.pending")

SpawnFn = Callable[[Awaitable[Any]], asyncio.Task[Any]]
SoftTimeoutCallback = Callable[[DebounceResult], Awaitable[None]]


class IncompletenessDetector:
    """Zero-dependency bilingual incompleteness detector for turn-taking debounce."""

    RE_ZH_CONJ = re.compile(
        r"(?:因为|所以|但是|但|而且|并且|如果|要是|假如|虽然|虽说|不过|然后|还有|以及|或者|或是|另外|话说|就是说|也就是|比如|譬如|哪怕|万一|既然|不仅|况且|除非|免得|以防|只要|只有)"
        r"[，,、:：…\.。 \t~～]*$",
        re.IGNORECASE,
    )
    RE_ZH_CONJ_EXEMPT = re.compile(r"(?:然后呢|所以呢|不过如此|知其所以然|理所当然)[？?。！!\s]*$")
    RE_EN_CONJ = re.compile(
        r"\b(?:and|or|but|because|so|if|then|although|even\s+though|also|plus|yet|while|when|since|unless|until|otherwise|cuz|cos)\b"
        r"[\s.,:;~…—\-_]*$",
        re.IGNORECASE,
    )
    RE_EN_CONJ_EXEMPT = re.compile(
        r"\b(?:think|hope|guess|suppose|believe|told\s+you|see\s+you|okay|ok|alright)\s+(?:so|then)\b[\s.!?]*$",
        re.IGNORECASE,
    )
    RE_HANGING_PUNCT = re.compile(r"(?:\.{2,}|…+|。{2,}|——+|—+|--+|[,，、\\:：;；])\s*$")
    RE_SUSPENSION = re.compile(
        r"^\s*(?:等一下|等等|稍等|稍等一下|等我一下|等下|等会|等会儿|慢着|别急|先别|马上来|"
        r"wait|hold\s+on|one\s+sec|sec|gimme\s+a\s+sec|brb)[\s.,!~…—\-]*$",
        re.IGNORECASE,
    )
    RE_HANGING_HEAD = re.compile(
        r"^\s*(?:我刚才|刚才|刚刚|关于|至于|对于|按照|根据|如果说|我想说|实际上|其实|你看|还有)[^。！？!?]+$"
    )
    AUTONOMOUS_COMPLETE = frozenset(
        {
            "好", "好的", "行", "不行", "可以", "收到", "明白", "对", "对的", "是的", "不是",
            "没问题", "知道", "知道了", "不用", "谢谢", "没事", "算了", "6", "666", "确实",
            "赞", "早", "晚安", "拜拜", "再见", "哈哈", "哈哈哈", "草",
            "ok", "okay", "kk", "yes", "no", "yep", "nope", "sure", "fine", "thanks", "ty", "lol",
        }
    )
    BRACKET_PAIRS = (("(", ")"), ("[", "]"), ("{", "}"), ("（", "）"), ("【", "】"), ("《", "》"), ("「", "」"))

    def is_incomplete(self, text: str) -> bool:
        clean = (text or "").strip()
        if not clean or clean.lower() in self.AUTONOMOUS_COMPLETE:
            return False
        if self.RE_SUSPENSION.match(clean) or clean.count("```") % 2 != 0:
            return True
        if any(clean.count(o) > clean.count(c) for o, c in self.BRACKET_PAIRS):
            return True
        if self.RE_ZH_CONJ.search(clean) and not self.RE_ZH_CONJ_EXEMPT.search(clean):
            return True
        if self.RE_EN_CONJ.search(clean) and not self.RE_EN_CONJ_EXEMPT.search(clean):
            return True
        return bool(self.RE_HANGING_PUNCT.search(clean) or (len(clean) <= 18 and self.RE_HANGING_HEAD.match(clean)))


@dataclass(slots=True)
class PendingUtterance:
    """Retained fragments for a speaker while judging or waiting for completion."""

    umo: str
    user_id: str
    result: DebounceResult
    items: list[DebounceItem]
    started_at: float
    deadline: float
    awaiting_input: bool = False
    timer_task: asyncio.Task[None] | None = None
    epoch: int = 0
    coalesce_count: int = 0


class PendingInputManager:
    """Tracks in-flight judged turns and deferred incomplete utterances per `(umo, user_id)`."""

    def __init__(
        self,
        *,
        pending_input_timeout: float = DEFAULT_PENDING_INPUT_TIMEOUT,
        pending_input_soft_timeout: float = DEFAULT_PENDING_INPUT_SOFT_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pending_input_timeout = max(1.0, min(300.0, float(pending_input_timeout)))
        self.pending_input_soft_timeout = max(0.0, min(60.0, float(pending_input_soft_timeout)))
        self._clock = clock
        self._entries: dict[tuple[str, str], PendingUtterance] = {}
        self._epoch = 0

    def configure(
        self,
        *,
        pending_input_timeout: float | None = None,
        pending_input_soft_timeout: float | None = None,
    ) -> None:
        if pending_input_timeout is not None:
            self.pending_input_timeout = max(1.0, min(300.0, float(pending_input_timeout)))
        if pending_input_soft_timeout is not None:
            self.pending_input_soft_timeout = max(0.0, min(60.0, float(pending_input_soft_timeout)))

    @staticmethod
    def is_current(result: DebounceResult | None) -> bool:
        return result is not None and not bool(result.metadata.get("superseded"))

    def begin_judging(
        self,
        result: DebounceResult,
        *,
        user_id: str,
        items: list[DebounceItem],
        now: float | None = None,
    ) -> None:
        uid = (user_id or result.user_id or "").strip()
        if not uid or not items or not self.is_current(result):
            return
        cur = float(self._clock()) if now is None else float(now)
        key = (result.umo, uid)
        prev = self._entries.get(key)
        if prev is not None and prev.result is not result:
            self._cancel_entry(prev)
        started_at = float(result.metadata.get("pending_started_at", result.start_time or cur))
        raw_deadline = result.metadata.get("input_deadline")
        deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) and raw_deadline > 0 else (started_at + self.pending_input_timeout)
        self._epoch += 1
        coalesce_count = int(result.metadata.get("coalesce_count") or 0)
        self._entries[key] = PendingUtterance(
            umo=result.umo,
            user_id=uid,
            result=result,
            items=list(items),
            started_at=started_at,
            deadline=deadline,
            awaiting_input=False,
            epoch=self._epoch,
            coalesce_count=coalesce_count,
        )

    def finish_judging(self, result: DebounceResult | None) -> None:
        if result is None:
            return
        for key, entry in list(self._entries.items()):
            if entry.result is result and not entry.awaiting_input:
                self._entries.pop(key, None)

    def pending_for(self, umo: str, user_id: str, *, now: float) -> PendingUtterance | None:
        """Inspect ownership without cancelling a still-valid per-speaker wait."""
        entry = self._entries.get((umo, user_id.strip()))
        return entry if entry is not None and now < entry.deadline else None

    def claim_for_user(
        self, umo: str, user_id: str, *, now: float | None = None
    ) -> tuple[list[DebounceItem], float, float | None, int]:
        """Claim retained fragments when the same user sends a continuation; supersedes prior turn."""
        uid = (user_id or "").strip()
        if not uid:
            return [], 0.0, None, 0
        cur = float(self._clock()) if now is None else float(now)
        entry = self.pending_for(umo, uid, now=cur)
        if entry is None or not entry.items or not self.is_current(entry.result):
            return [], 0.0, None, 0
        self._entries.pop((umo, uid))
        self._cancel_entry(entry)
        return list(entry.items), entry.started_at, entry.deadline, entry.coalesce_count

    def defer_turn(
        self,
        result: DebounceResult,
        *,
        target_user_id: str,
        target_items: list[DebounceItem],
        use_soft_timeout: bool,
        on_soft_timeout: SoftTimeoutCallback | None,
        spawn_fn: SpawnFn,
        merge_fn: Callable[[list[DebounceItem]], str],
        now: float | None = None,
    ) -> bool:
        """Park judged fragments until continuation arrives or soft/hard timeout expires."""
        uid = (target_user_id or result.user_id or "").strip()
        if not uid or not target_items or not self.is_current(result):
            return False
        cur = float(self._clock()) if now is None else float(now)
        key = (result.umo, uid)
        existing = self._entries.get(key)
        started_at = (
            existing.started_at
            if existing is not None and existing.result is result
            else float(result.metadata.get("pending_started_at", result.start_time or cur))
        )
        raw_deadline = result.metadata.get("input_deadline")
        deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) and raw_deadline > 0 else (started_at + self.pending_input_timeout)
        remaining = deadline - cur
        if remaining <= 0.0:
            if existing is not None and existing.result is result:
                self._entries.pop(key, None)
            result.metadata["awaiting_input"] = False
            return False

        if existing is not None and existing.timer_task and not existing.timer_task.done():
            existing.timer_task.cancel()

        soft_val = self.pending_input_soft_timeout
        do_soft = bool(use_soft_timeout and on_soft_timeout is not None and soft_val > 0.0)
        delay = min(soft_val, remaining) if do_soft else remaining
        self._epoch += 1
        epoch = self._epoch
        entry = PendingUtterance(
            umo=result.umo,
            user_id=uid,
            result=result,
            items=list(target_items),
            started_at=started_at,
            deadline=deadline,
            awaiting_input=True,
            epoch=epoch,
            coalesce_count=int(result.metadata.get("coalesce_count") or 0),
        )
        result.metadata["awaiting_input"] = True
        result.metadata["input_deadline"] = deadline
        result.metadata["pending_started_at"] = started_at
        result.metadata["was_extended"] = True
        self._entries[key] = entry
        entry.timer_task = spawn_fn(
            self._wait_timer(key, epoch, delay, do_soft, on_soft_timeout, merge_fn)
        )
        return True

    async def _wait_timer(
        self,
        key: tuple[str, str],
        epoch: int,
        delay: float,
        soft: bool,
        on_soft_timeout: SoftTimeoutCallback | None,
        merge_fn: Callable[[list[DebounceItem]], str],
    ) -> None:
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            return
        entry = self._entries.get(key)
        if entry is None or entry.epoch != epoch or not self.is_current(entry.result):
            return
        entry.timer_task = None
        entry.result.metadata["awaiting_input"] = False
        if not soft or on_soft_timeout is None:
            self._entries.pop(key, None)
            self._cancel_entry(entry)
            return
        retry_meta = {
            **entry.result.metadata,
            # The original batch has released its queue registrations. This entry owns the retry.
            "_members": {},
            "awaiting_input": False,
            "superseded": False,
            "force_complete": True,
            "soft_timeout_fired": True,
            "end_time": float(self._clock()),
        }
        retry_turn = DebounceResult(
            umo=entry.umo,
            user_id=entry.user_id,
            consolidated_text=merge_fn(entry.items),
            items=list(entry.items),
            metadata=retry_meta,
        )
        # Keep an addressable entry through the turn-lock wait. Once judging starts the
        # scheduler installs its own entry, which this timer must never tear down.
        entry.result = retry_turn
        try:
            await on_soft_timeout(retry_turn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Pending input soft-timeout callback failed for %s/%s: %s", entry.umo, entry.user_id, exc)
        finally:
            if self._entries.get(key) is entry:
                self._entries.pop(key)

    @staticmethod
    def _cancel_entry(entry: PendingUtterance) -> None:
        if entry.timer_task and not entry.timer_task.done():
            entry.timer_task.cancel()
        entry.timer_task = None
        entry.awaiting_input = False
        entry.result.metadata["awaiting_input"] = False
        entry.result.metadata["superseded"] = True

    def clear_user(self, umo: str, user_id: str) -> bool:
        entry = self._entries.pop((umo, (user_id or "").strip()), None)
        if entry is None:
            return False
        self._cancel_entry(entry)
        return True

    def clear_session(self, umo: str) -> None:
        for key in [k for k in self._entries if k[0] == umo]:
            if (entry := self._entries.pop(key, None)) is not None:
                self._cancel_entry(entry)

    def close(self) -> None:
        for entry in list(self._entries.values()):
            self._cancel_entry(entry)
        self._entries.clear()

    def active_count(self, umo: str = "") -> int:
        if umo:
            return sum(1 for (s_umo, _), e in self._entries.items() if s_umo == umo and e.awaiting_input)
        return sum(1 for e in self._entries.values() if e.awaiting_input)
