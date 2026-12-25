"""Rolling telemetrics tracker and Schmitt-trigger hysteresis vibe analyzer."""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass

from ..defaults import (
    CHILL_FADE_ENTER_MPM,
    CHILL_FADE_EXIT_MPM,
    DEFAULT_TELEMETRICS_MAX_HISTORY,
    DEFAULT_TELEMETRICS_WINDOW_SECONDS,
    FAST_BANTER_ENTER_MPM,
    FAST_BANTER_EXIT_MPM,
    SERIOUS_MIN_DENSITY,
)
from ..models import GroupChatMode, RoomTelemetrics

_UNICODE_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff]", re.UNICODE)
_MEDIA_MARKER_RE = re.compile(r"\[(?:表情|图片|sticker|image|face|media|语音)\]", re.IGNORECASE)


@dataclass(slots=True)
class _MetricRow:
    timestamp: float
    char_count: int
    has_emoji: bool
    has_formal_punc: bool
    user_id: str


class VibeAnalyzer:
    """Rolling telemetrics tracker + Schmitt-trigger hysteresis for GroupChatMode."""

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_TELEMETRICS_WINDOW_SECONDS,
        max_history: int = DEFAULT_TELEMETRICS_MAX_HISTORY,
        fast_banter_enter_mpm: float = FAST_BANTER_ENTER_MPM,
        fast_banter_exit_mpm: float = FAST_BANTER_EXIT_MPM,
        chill_fade_enter_mpm: float = CHILL_FADE_ENTER_MPM,
        chill_fade_exit_mpm: float = CHILL_FADE_EXIT_MPM,
    ) -> None:
        self.window_seconds = window_seconds
        self.max_history = max_history
        self.fast_banter_enter_mpm = fast_banter_enter_mpm
        self.fast_banter_exit_mpm = fast_banter_exit_mpm
        self.chill_fade_enter_mpm = chill_fade_enter_mpm
        self.chill_fade_exit_mpm = chill_fade_exit_mpm
        self._rows: dict[str, deque[_MetricRow]] = {}
        self._modes: dict[str, GroupChatMode] = {}

    def configure(
        self,
        *,
        window_seconds: float | None = None,
        fast_banter_enter_mpm: float | None = None,
        chill_fade_enter_mpm: float | None = None,
    ) -> None:
        if window_seconds is not None:
            self.window_seconds = max(10.0, min(600.0, float(window_seconds)))
        if fast_banter_enter_mpm is not None:
            self.fast_banter_enter_mpm = max(4.0, float(fast_banter_enter_mpm))
            self.fast_banter_exit_mpm = max(2.0, round(self.fast_banter_enter_mpm * 0.58, 2))
        if chill_fade_enter_mpm is not None:
            self.chill_fade_enter_mpm = max(0.5, float(chill_fade_enter_mpm))
            self.chill_fade_exit_mpm = max(self.chill_fade_enter_mpm + 1.0, round(self.chill_fade_enter_mpm * 1.65, 2))

    def record_message(self, umo: str, text: str, *, timestamp: float | None = None, user_id: str = "") -> None:
        ts = time.time() if timestamp is None else float(timestamp)
        clean = (text or "").strip()
        bucket = self._rows.setdefault(umo, deque(maxlen=self.max_history))
        has_emoji = bool(_UNICODE_EMOJI_RE.search(clean) or _MEDIA_MARKER_RE.search(clean))
        has_formal = bool(clean and (clean[-1] in "。？！.!?;；" or any(p in clean for p in "，。；:：")))
        bucket.append(_MetricRow(ts, len(clean), has_emoji, has_formal, str(user_id or "")))

    def get_telemetrics(self, umo: str, *, now: float | None = None) -> RoomTelemetrics:
        cur = time.time() if now is None else float(now)
        cutoff = cur - self.window_seconds
        bucket = self._rows.get(umo)
        if not bucket:
            return RoomTelemetrics(window_duration=self.window_seconds)
        items = [r for r in bucket if r.timestamp >= cutoff]
        count = len(items)
        if count == 0:
            return RoomTelemetrics(window_duration=self.window_seconds)
        mpm = round((count / self.window_seconds) * 60.0, 2)
        density = round(sum(r.char_count for r in items) / count, 2)
        emoji_ratio = round(sum(1 for r in items if r.has_emoji) / count, 3)
        formality = round(sum(1 for r in items if r.has_formal_punc) / count, 3)
        speakers = len({r.user_id for r in items if r.user_id})
        return RoomTelemetrics(mpm, density, emoji_ratio, formality, count, self.window_seconds, speakers)

    def get_mode(self, umo: str, *, now: float | None = None) -> GroupChatMode:
        tm = self.get_telemetrics(umo, now=now)
        cur = self._modes.get(umo, GroupChatMode.CHILL_FADE)
        nxt = cur
        if tm.sample_size == 0:
            nxt = GroupChatMode.CHILL_FADE
        elif tm.sample_size < 2:
            if cur != GroupChatMode.CHILL_FADE and tm.mpm < self.chill_fade_enter_mpm:
                nxt = GroupChatMode.CHILL_FADE
        elif cur == GroupChatMode.CHILL_FADE:
            if tm.mpm >= self.chill_fade_exit_mpm:
                if tm.token_density >= SERIOUS_MIN_DENSITY and tm.punctuation_formality >= 0.40:
                    nxt = GroupChatMode.SERIOUS_INQUIRY
                elif tm.mpm >= self.fast_banter_enter_mpm or tm.emoji_ratio >= 0.25:
                    nxt = GroupChatMode.FAST_BANTER
                elif tm.token_density >= 20.0:
                    nxt = GroupChatMode.SERIOUS_INQUIRY
        elif cur == GroupChatMode.FAST_BANTER:
            if tm.mpm < self.chill_fade_enter_mpm:
                nxt = GroupChatMode.CHILL_FADE
            elif tm.mpm < self.fast_banter_exit_mpm:
                nxt = GroupChatMode.SERIOUS_INQUIRY if tm.token_density >= 20.0 else GroupChatMode.CHILL_FADE
            elif tm.token_density >= SERIOUS_MIN_DENSITY and tm.punctuation_formality >= 0.50:
                nxt = GroupChatMode.SERIOUS_INQUIRY
        elif cur == GroupChatMode.SERIOUS_INQUIRY:
            if tm.mpm < self.chill_fade_enter_mpm:
                nxt = GroupChatMode.CHILL_FADE
            elif tm.mpm >= self.fast_banter_enter_mpm and tm.token_density < 20.0:
                nxt = GroupChatMode.FAST_BANTER
        self._modes[umo] = nxt
        return nxt

    def get_rate_series(self, umo: str, *, buckets: int = 12, now: float | None = None) -> list[int]:
        cur = time.time() if now is None else float(now)
        n = max(1, min(int(buckets), 60))
        series = [0] * n
        bucket = self._rows.get(umo)
        if not bucket:
            return series
        cutoff = cur - self.window_seconds
        step = self.window_seconds / n
        for row in bucket:
            if row.timestamp < cutoff:
                continue
            idx = min(n - 1, max(0, int((row.timestamp - cutoff) / step)))
            series[idx] += 1
        return series

    def reset_session(self, umo: str) -> None:
        self._rows.pop(umo, None)
        self._modes.pop(umo, None)
