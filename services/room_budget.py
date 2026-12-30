"""Per-session pacing for ordinary participation, shared with historical replay."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import scope
from ..defaults import CHILL_FADE_ENTER_MPM, DEFAULT_AMBIENT_COOLDOWN_SECONDS, FAST_BANTER_ENTER_MPM
from ..models import RoomTelemetrics

_WORLD_SUPPRESS_CUES = ("sleep", "asleep", "dnd", "do_not_disturb", "熟睡", "入睡", "睡觉", "睡眠", "勿扰")
_WORLD_BOOL_SUPPRESS_KEYS = frozenset({"sleeping", "is_sleeping", "dnd", "do_not_disturb"})
_MAX_TRACKED_ROOMS = 512
_RECENT_REPLY_TIGHTEN_WINDOW = 45.0
_RECENT_REPLY_JOIN_DELTA = 0.08
_RECENT_REPLY_CONF_DELTA = 0.04
_MAX_SILENCE_JOIN_RELAX = -0.12
_MAX_SILENCE_CONF_RELAX = -0.08
_FEEDBACK_WINDOW_SECONDS = 1800.0
_OPPORTUNITY_WINDOW_SECONDS = 6 * 3600.0
_MAX_FEEDBACK_JOIN_DELTA = 0.18
_MAX_TOTAL_JOIN_DELTA = 0.20
_MAX_TOTAL_CONF_DELTA = 0.10


def _resting(world_state: Any) -> bool:
    """Prefer structured availability over incidental words in a topic or activity."""
    if isinstance(world_state, str):
        low = world_state.lower()
        return any(cue in low for cue in _WORLD_SUPPRESS_CUES)
    if isinstance(world_state, dict):
        if any(world_state.get(key) is True for key in _WORLD_BOOL_SUPPRESS_KEYS):
            return True
        if state := world_state.get("state"):
            return _resting(state)
        return any(_resting(world_state.get(key)) for key in ("activity_code", "activity", "busy_hint"))
    if isinstance(world_state, (list, tuple, set)):
        return any(_resting(elem) for elem in world_state)
    return False


def _feedback_delta(feedback: Any) -> float:
    """Shrink small samples and decay the latest verified observation over seven days."""
    if not isinstance(feedback, dict):
        return 0.0
    samples, misses, engaged = (feedback.get(k) for k in ("samples", "misses", "engaged"))
    age = feedback.get("age_seconds")
    if not all(type(v) is int and 0 <= v <= 20 for v in (samples, misses, engaged)):
        return 0.0
    if samples < 3 or misses + engaged > samples or type(age) not in (int, float) or not 0 <= age < 7 * 86400:
        return 0.0
    weight = samples / (samples + 4) * 0.5 ** (age / (36 * 3600))
    if misses >= 2:
        return weight * min(0.14, max(0.0, misses / samples - 0.10) * 0.25)
    if not misses and engaged >= 3:
        return -weight * min(0.05, max(0.0, engaged / samples - 0.30) * 0.10)
    return 0.0


@dataclass(slots=True)
class _AmbientWindow:
    """Only the public delivery limit is shared by sender_group sessions."""
    key: tuple[str, str, str, str] | None = None
    last_sent: float | None = None
    sent: list[float] = field(default_factory=list)
    pending: int = 0


@dataclass(slots=True)
class _RoomRhythmState:
    last_bot_reply_at: float | None = None
    ambient: _AmbientWindow = field(default_factory=_AmbientWindow)
    ambient_skip_times: list[float] = field(default_factory=list)
    barge_in_times: list[float] = field(default_factory=list)
    # Twice the largest configurable turn count is enough to saturate relaxation.
    opportunities: deque[float] = field(default_factory=lambda: deque(maxlen=400))

    @property
    def last_activity(self) -> float:
        return max(self.last_bot_reply_at or 0.0, self.opportunities[-1] if self.opportunities else 0.0)


def ambient_block_reason(*, presence_knob: str, elapsed: float | None, recent_count: int,
                         cooldown: float, budget: int, pending: int = 0) -> str:
    """Evaluate a single room's ambient limits from a live or recorded observation."""
    if presence_knob == "ghost":
        return "ghost_mode"
    if cooldown > 0.0 and (pending or (elapsed is not None and elapsed < cooldown)):
        return "ambient_cooldown"
    if recent_count + pending >= budget:
        return "ambient_rate_limit"
    return ""


class RoomBudgetTracker:
    """Per-UMO ambient cooldown, per-minute ambient budget, and homeostatic pacing."""

    def __init__(
        self,
        *,
        ambient_cooldown_seconds: float = DEFAULT_AMBIENT_COOLDOWN_SECONDS,
        budget_sensible: int = 2,
        budget_lively: int = 4,
        homeostatic_enabled: bool = True,
        silence_relax_seconds: float = 360.0,
        silence_relax_turns: int = 12,
    ) -> None:
        self.ambient_cooldown_seconds = max(0.0, float(ambient_cooldown_seconds))
        self.budget_sensible = max(0, int(budget_sensible))
        self.budget_lively = max(0, int(budget_lively))
        self.homeostatic_enabled = bool(homeostatic_enabled)
        self.silence_relax_seconds = max(30.0, float(silence_relax_seconds))
        self.silence_relax_turns = max(1, int(silence_relax_turns))
        self._states: dict[str, _RoomRhythmState] = {}

    def configure(
        self,
        *,
        ambient_cooldown_seconds: float | None = None,
        budget_sensible: int | None = None,
        budget_lively: int | None = None,
        homeostatic_enabled: bool | None = None,
        silence_relax_seconds: float | None = None,
        silence_relax_turns: int | None = None,
    ) -> None:
        if ambient_cooldown_seconds is not None:
            self.ambient_cooldown_seconds = max(0.0, min(600.0, float(ambient_cooldown_seconds)))
        if budget_sensible is not None:
            self.budget_sensible = max(0, min(60, int(budget_sensible)))
        if budget_lively is not None:
            self.budget_lively = max(0, min(60, int(budget_lively)))
        if homeostatic_enabled is not None:
            self.homeostatic_enabled = bool(homeostatic_enabled)
        if silence_relax_seconds is not None:
            self.silence_relax_seconds = max(30.0, min(7200.0, float(silence_relax_seconds)))
        if silence_relax_turns is not None:
            self.silence_relax_turns = max(1, min(200, int(silence_relax_turns)))

    def _get_or_create(self, umo: str) -> _RoomRhythmState:
        st = self._states.get(umo)
        if st is None:
            if len(self._states) >= _MAX_TRACKED_ROOMS:
                oldest = min(self._states, key=lambda k: self._states[k].last_activity)
                self._states.pop(oldest, None)
            st = _RoomRhythmState()
            self._states[umo] = st
        return st

    def bind_split_session(self, umo: str, *, group_id: str, bot_id: str, persona_id: str) -> None:
        """Share delivery counters only when the host confirms a numeric sender_group origin."""
        if not (bot_id and group_id and umo.count(":") == 2 and umo.endswith("_" + group_id)
                and scope.actual_group(umo) == group_id):
            return
        platform, _, session = umo.split(":", 2)
        if not group_id.isdecimal() or not session.rsplit("_", 1)[0]:
            return
        key = (platform, group_id, bot_id, persona_id)
        st = self._get_or_create(umo)
        if st.ambient.key != key:
            st.ambient = next((s.ambient for s in self._states.values() if s.ambient.key == key), _AmbientWindow(key))

    def reserve_ambient(self, umo: str) -> Callable[[], None]:
        """Reserve synchronously after admission. Only confirmed delivery creates a timestamp."""
        window = self._get_or_create(umo).ambient
        window.pending += 1
        held = True

        def release() -> None:
            nonlocal held
            if held:
                window.pending -= 1
                held = False

        return release

    @staticmethod
    def _prune_ambient(st: _RoomRhythmState, now: float) -> None:
        cutoff = now - 60.0
        st.ambient.sent = [ts for ts in st.ambient.sent if ts > cutoff]
        while st.opportunities and st.opportunities[0] < now - _OPPORTUNITY_WINDOW_SECONDS:
            st.opportunities.popleft()
        fb_cutoff = now - _FEEDBACK_WINDOW_SECONDS
        st.ambient_skip_times = [ts for ts in st.ambient_skip_times if ts > fb_cutoff]
        st.barge_in_times = [ts for ts in st.barge_in_times if ts > fb_cutoff]

    def record_ambient_skip(self, umo: str, *, now: float | None = None) -> None:
        cur = time.time() if now is None else float(now)
        st = self._get_or_create(umo)
        self._prune_ambient(st, cur)
        st.ambient_skip_times.append(cur)

    def record_barge_in(self, umo: str, *, now: float | None = None) -> None:
        cur = time.time() if now is None else float(now)
        st = self._get_or_create(umo)
        self._prune_ambient(st, cur)
        st.barge_in_times.append(cur)

    def record_human_turn(self, umo: str, *, now: float | None = None, count: int = 1) -> None:
        cur = time.time() if now is None else float(now)
        st = self._get_or_create(umo)
        st.opportunities.extend([cur] * min(400, max(1, int(count))))

    def record_bot_reply(self, umo: str, *, now: float | None = None, is_ambient: bool = True) -> None:
        cur = time.time() if now is None else float(now)
        st = self._get_or_create(umo)
        st.last_bot_reply_at = cur
        st.opportunities.clear()
        if is_ambient:
            st.ambient.last_sent = cur
            self._prune_ambient(st, cur)
            st.ambient.sent.append(cur)

    def check_ambient_allowed(
        self,
        umo: str,
        *,
        presence_knob: str = "sensible",
        is_direct: bool = False,
        is_ongoing: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str]:
        if is_direct or is_ongoing:
            return True, ""
        knob = (presence_knob or "sensible").strip().lower()
        cur = time.time() if now is None else float(now)
        st = self._states.get(umo)
        if st is not None:
            self._prune_ambient(st, cur)
        reason = ambient_block_reason(
            presence_knob=knob, elapsed=cur - st.ambient.last_sent if st and st.ambient.last_sent is not None else None,
            recent_count=len(st.ambient.sent) if st else 0, pending=st.ambient.pending if st else 0,
            cooldown=self.ambient_cooldown_seconds,
            budget=self.budget_lively if knob == "lively" else self.budget_sensible,
        )
        return not reason, reason

    def compute_homeostatic_adjustment(
        self,
        umo: str,
        *,
        presence_knob: str = "sensible",
        is_direct: bool = False,
        is_ongoing: bool = False,
        world_state: Any = None,
        timing_miss_rate: float | None = None,
        ambient_feedback: Any = None,
        telemetrics: RoomTelemetrics | None = None,
        invitation: bool = False,
        eligible: bool = True,
        now: float | None = None,
    ) -> tuple[float, float, dict[str, Any]]:
        cur = time.time() if now is None else float(now)
        st = self._states.get(umo)
        if st is not None:
            self._prune_ambient(st, cur)
            has_replied = st.last_bot_reply_at is not None
            if st.last_bot_reply_at is not None:
                seconds_since = max(0.0, cur - st.last_bot_reply_at)
            elif st.opportunities:
                seconds_since = max(0.0, cur - st.opportunities[0])
            else:
                seconds_since = 0.0
            turns_since = len(st.opportunities)
            ambient_last_min = len(st.ambient.sent)
            skips_recent = len(st.ambient_skip_times)
            barge_ins_recent = len(st.barge_in_times)
        else:
            has_replied, seconds_since, turns_since, ambient_last_min = False, 0.0, 0, 0
            skips_recent, barge_ins_recent = 0, 0

        eff_tmr: float | None = None
        if ambient_feedback is None and timing_miss_rate is not None:
            try:
                val = float(timing_miss_rate)
                if 0.0 <= val <= 1.0:
                    eff_tmr = val
            except (TypeError, ValueError, OverflowError):
                eff_tmr = None

        rhythm_ctx: dict[str, Any] = {
            "seconds_since_bot_reply": round(seconds_since, 1),
            "turns_since_bot_reply": turns_since,
            "ambient_replies_last_min": ambient_last_min,
            "ambient_skips_recent": skips_recent,
            "barge_ins_recent": barge_ins_recent,
            "join_delta": 0.0,
            "conf_delta": 0.0,
        }
        if st and st.ambient.last_sent is not None:
            rhythm_ctx["seconds_since_ambient_reply"] = max(0.0, cur - st.ambient.last_sent)
        if st and st.ambient.pending:
            rhythm_ctx["ambient_pending"] = st.ambient.pending
        if eff_tmr is not None:
            rhythm_ctx["timing_miss_rate"] = round(eff_tmr, 3)

        knob = (presence_knob or "sensible").strip().lower()
        if not eligible or not self.homeostatic_enabled or is_direct or is_ongoing or knob == "ghost":
            return 0.0, 0.0, rhythm_ctx

        resting = _resting(world_state)
        crowded = bool(telemetrics and telemetrics.mpm >= FAST_BANTER_ENTER_MPM
                       and telemetrics.sample_size >= 6 and telemetrics.unique_speakers >= 3)
        observed_delta = _feedback_delta(ambient_feedback)
        fb_join = observed_delta
        if resting or crowded or not invitation:
            fb_join = max(0.0, fb_join)
        if eff_tmr is not None and eff_tmr >= 0.20:
            # Decay stale timing_miss_rate linearly from 1.0 at 15 min silence down to 0.0 at 30 min.
            tmr_scale = max(0.0, 1.0 - (seconds_since - 900.0) / 900.0) if seconds_since > 900.0 else 1.0
            if tmr_scale > 0.0:
                fb_join += min(0.14, (eff_tmr - 0.15) * 0.25) * tmr_scale
        if skips_recent > 0:
            fb_join += min(0.09, skips_recent * 0.03)
        if barge_ins_recent >= 2:
            fb_join += min(0.05, (barge_ins_recent - 1) * 0.025)
        fb_join = round(min(_MAX_FEEDBACK_JOIN_DELTA, fb_join), 4)
        fb_conf = round(min(0.08, fb_join * 0.5), 4)
        if fb_join:
            rhythm_ctx["adaptive_join_delta"] = fb_join

        base_join, base_conf = 0.0, 0.0
        if (has_replied and seconds_since < _RECENT_REPLY_TIGHTEN_WINDOW
                or rhythm_ctx.get("seconds_since_ambient_reply", float("inf")) < _RECENT_REPLY_TIGHTEN_WINDOW):
            base_join, base_conf = _RECENT_REPLY_JOIN_DELTA, _RECENT_REPLY_CONF_DELTA
        elif not resting and not crowded and seconds_since >= self.silence_relax_seconds and turns_since >= self.silence_relax_turns:
            time_excess = max(0.0, (seconds_since - self.silence_relax_seconds) / self.silence_relax_seconds)
            turn_excess = max(0.0, (turns_since - self.silence_relax_turns) / float(self.silence_relax_turns))
            progress = min(1.0, 0.35 + 0.65 * min(1.0, 0.5 * (time_excess + turn_excess)))
            base_join = round(_MAX_SILENCE_JOIN_RELAX * progress, 4)
            base_conf = round(_MAX_SILENCE_CONF_RELAX * progress, 4)
        elif (invitation and not resting and telemetrics and 0 < telemetrics.mpm <= CHILL_FADE_ENTER_MPM
              and seconds_since >= self.silence_relax_seconds / 2 and turns_since >= 3 and st
              and st.opportunities[-1] - st.opportunities[0] >= 60):
            # Several distinct opportunities over time, never a single burst followed by a timer.
            base_join, base_conf = -0.04, -0.02

        if crowded and ambient_last_min:
            pressure = min(2, ambient_last_min)
            base_join += 0.04 * pressure
            base_conf += 0.02 * pressure
        if observed_delta > 0:
            base_join, base_conf = max(0.0, base_join), max(0.0, base_conf)

        total_join = round(max(_MAX_SILENCE_JOIN_RELAX, min(_MAX_TOTAL_JOIN_DELTA, base_join + fb_join)), 4)
        total_conf = round(max(_MAX_SILENCE_CONF_RELAX, min(_MAX_TOTAL_CONF_DELTA, base_conf + fb_conf)), 4)
        rhythm_ctx.update(join_delta=total_join, conf_delta=total_conf)
        return total_join, total_conf, rhythm_ctx

    def reset_session(self, umo: str) -> None:
        self._states.pop(umo, None)
