"""Room-level batch target planning, ambient cooldown/budget, and homeostatic pacing."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from typing import Any

from ..defaults import DEFAULT_AMBIENT_COOLDOWN_SECONDS
from ..models import DebounceItem, DebounceResult
from .graph_identity import match_bot_call, quote_author
from .recipient_candidates import called_peer, is_text, recent

__all__ = [
    "BatchPlan",
    "RoomBudgetTracker",
    "SINGLE_POINT_BATCH_PROMPT_ZH",
    "plan_batch_turn",
    "plan_batch_turns",
]

SINGLE_POINT_BATCH_PROMPT_ZH = (
    "【群聊合批切入约束】同一时间窗内有多位群友发言，请只挑其中最有话聊的 1 个点自然接话，"
    "严禁逐条点名回复、严禁做会议纪要或把每个人的话都总结一遍；说完这一个点就自然收住。"
)

_TRIVIAL_ITEM_RE = re.compile(
    r"^(?:\[图片\]|嗯+|哦+|啊+|哈+|6+|ok|好的|行|收到|笑死|确实|对+|草+|\+1|[~～?？!！.\s]+)$",
    re.IGNORECASE,
)
_WORLD_SUPPRESS_CUES = ("sleeping", "sleep", "asleep", "熟睡", "入睡", "睡觉", "睡眠", "勿扰")
_WORLD_BOOL_SUPPRESS_KEYS = frozenset({"sleeping", "is_sleeping", "dnd", "do_not_disturb"})
_MAX_TRACKED_ROOMS = 512
_RECENT_REPLY_TIGHTEN_WINDOW = 45.0
_RECENT_REPLY_JOIN_DELTA = 0.08
_RECENT_REPLY_CONF_DELTA = 0.04
_MAX_SILENCE_JOIN_RELAX = -0.12
_MAX_SILENCE_CONF_RELAX = -0.08
_FEEDBACK_WINDOW_SECONDS = 1800.0
_MAX_FEEDBACK_JOIN_DELTA = 0.18
_MAX_TOTAL_JOIN_DELTA = 0.20
_MAX_TOTAL_CONF_DELTA = 0.10


@dataclass(slots=True)
class BatchPlan:
    """Resolved target & background partition for a flushed room/user debounce batch."""

    primary_item: DebounceItem
    target_items: list[DebounceItem]
    background_items: list[DebounceItem]
    consolidated_text: str
    multi_speaker_ambient: bool
    has_direct_anchor: bool
    merged_msg_ids: set[str]
    image_attachments: list[dict[str, Any]]
    split_multi_direct: bool = False

    def routing_node(self, node):
        """A direct name belongs to the original fragment. Keep merged text on the actual DAG node."""
        if self.has_direct_anchor and not node.mentioned_users and not node.reply_to_id and len(self.target_items) > 1:
            return replace(node, text=self.primary_item.text)
        return node


def _matches_bot_name(text: str, name: str) -> bool:
    return bool(match_bot_call(text, (name,)))


def _is_trivial_item(item: DebounceItem) -> bool:
    clean = (item.text or "").strip()
    return not clean or bool(_TRIVIAL_ITEM_RE.match(clean))


def _reply_sender_from_dag(item: DebounceItem, dag: Any) -> tuple[Any | None, str]:
    nodes = getattr(dag, "nodes", None) if dag is not None else None
    if not isinstance(nodes, dict):
        return None, ""
    quoted = nodes.get(item.reply_to_id) if item.reply_to_id else None
    reply_sender = ""
    if item.msg_id and (node := nodes.get(item.msg_id)) is not None:
        meta = getattr(node, "metadata", None)
        if isinstance(meta, dict):
            reply_sender = quote_author(meta)
        if item.reply_to_id and getattr(node, "reply_to_id", "") == item.reply_to_id and callable(getattr(dag,"quoted",None)):
            quoted = dag.quoted(node)
    return quoted, reply_sender


def _is_explicit_bot_item(item: DebounceItem, *, bot_id: str, dag: Any) -> bool:
    if item.mentioned_users:
        return bool(bot_id and bot_id in item.mentioned_users)
    if _is_broadcast(item, dag):
        return False
    quoted, reply_sender = _reply_sender_from_dag(item, dag)
    if quoted is not None and (getattr(quoted, "is_bot", False) or (bot_id and getattr(quoted, "user_id", "") == bot_id)):
        return True
    return bool(reply_sender and bot_id and reply_sender == bot_id)


def _is_broadcast(item: DebounceItem, dag: Any) -> bool:
    node = (getattr(dag, "nodes", None) or {}).get(item.msg_id)
    return bool((getattr(node, "metadata", None) or {}).get("at_all"))


def calls_peer(dag, node, bot_id: str, bot_names: tuple[str, ...]) -> bool:
    """Share the recipient router's unique, recent display name check before a claim."""
    return bool(node and is_text(node) and callable(getattr(dag, "get_recent_nodes", None))
                and called_peer(node.text.strip(), [node, *recent(dag, node, set())], node.user_id, bot_id, bot_names))


def _addresses_other_human(item: DebounceItem, *, bot_id: str, dag: Any, bot_names=(), own_ids=()) -> bool:
    if (item.mentioned_users or _is_broadcast(item, dag)) and (not bot_id or bot_id not in item.mentioned_users):
        return True
    quoted, reply_sender = _reply_sender_from_dag(item, dag)
    author = reply_sender or getattr(quoted, "user_id", "")
    if author and author != bot_id and (author != item.user_id or item.reply_to_id not in own_ids):
        return True
    node = getattr(dag, "nodes", {}).get(item.msg_id)
    return calls_peer(dag, node, bot_id, bot_names)


def _is_vocative_item(item: DebounceItem, *, bot_names: tuple[str, ...]) -> bool:
    return bool(bot_names and item.text and any(_matches_bot_name(item.text, n) for n in bot_names if n))


def _format_target_text(items: list[DebounceItem]) -> str:
    speakers = list(dict.fromkeys(it.user_id.strip() for it in items if (it.user_id or "").strip()))
    if len(speakers) > 1:
        return "\n".join(
            f"[{it.sender_name or it.user_id}]: {it.text.strip()}" for it in items if it.text and it.text.strip()
        )
    return "\n".join(it.text.strip() for it in items if it.text and it.text.strip())


def _pick_primary_item(candidates: list[DebounceItem], *, fallback: list[DebounceItem]) -> DebounceItem:
    for it in reversed(candidates):
        if not _is_trivial_item(it):
            return it
    return candidates[-1] if candidates else fallback[-1]


def _partition_anchored(
    items: list[DebounceItem], anchors: list[DebounceItem], *, bot_id: str, dag: Any, bot_names: tuple[str, ...]
) -> tuple[list[DebounceItem], list[DebounceItem], DebounceItem]:
    anchor_ids = {id(it) for it in anchors}
    anchor_speakers = {it.user_id for it in anchors if it.user_id}
    if anchor_speakers:
        own_ids = {it.msg_id for it in items if it.msg_id and it.user_id in anchor_speakers}
        target_items = [
            it
            for it in items
            if id(it) in anchor_ids
            or (it.user_id in anchor_speakers and not _addresses_other_human(
                it, bot_id=bot_id, dag=dag, bot_names=bot_names, own_ids=own_ids,
            ))
        ]
    else:
        target_items = list(items)
    target_id_set = {id(it) for it in target_items}
    background_items = [it for it in items if id(it) not in target_id_set]
    return target_items, background_items, _pick_primary_item(anchors, fallback=target_items)


def _build_batch_plan(
    *,
    primary_item: DebounceItem,
    target_items: list[DebounceItem],
    background_items: list[DebounceItem],
    fallback_text: str,
    multi_speaker_ambient: bool,
    has_direct_anchor: bool,
    split_multi_direct: bool = False,
) -> BatchPlan:
    consolidated_text = _format_target_text(target_items) or fallback_text
    image_attachments: list[dict[str, Any]] = []
    for it in target_items:
        if it.image_attachments:
            image_attachments.extend(it.image_attachments)
    merged_msg_ids = {
        it.msg_id
        for it in target_items
        if it.msg_id and it.msg_id != primary_item.msg_id and it.text.strip() != "[图片]"
    }
    return BatchPlan(
        primary_item=primary_item,
        target_items=target_items,
        background_items=background_items,
        consolidated_text=consolidated_text,
        multi_speaker_ambient=multi_speaker_ambient,
        has_direct_anchor=has_direct_anchor,
        merged_msg_ids=merged_msg_ids,
        image_attachments=image_attachments,
        split_multi_direct=split_multi_direct,
    )


_WEEKDAY = re.compile(r"(?:周|星期|礼拜)[一二三四五六日天]")
_REPLACE = re.compile(r"不是([^，,。！？\n]{1,24})[，, ]+(?:而|应该)?是([^，,。！？\n]{1,24})[。！! ]*$")
_WEEKDAY_FIX = re.compile(
    r"(?:错了?|更正(?:一下)?|口误|不对|改成|改为|改到)[，,：:。！!\s]*(?:应该)?(?:是)?"
    r"((?:周|星期|礼拜)[一二三四五六日天])(?:[，,。！？?!\s]*(?:不是(?:周|星期|礼拜)[一二三四五六日天])?[。！!\s]*)$"
)


def amend_plan(plan: BatchPlan, changes: list[DebounceItem]) -> BatchPlan:
    """Keep the original recipient, evidence and quote. Retain ambiguous changes verbatim."""
    amended = _build_batch_plan(
        primary_item=plan.primary_item, target_items=[*plan.target_items, *changes],
        background_items=plan.background_items, fallback_text=plan.consolidated_text,
        multi_speaker_ambient=False, has_direct_anchor=plan.has_direct_anchor, split_multi_direct=plan.split_multi_direct,
    )
    text = plan.consolidated_text
    for change in changes:
        replacement = _REPLACE.search(change.text)
        fix = _WEEKDAY_FIX.search(change.text)
        if replacement and text.count(replacement[1]) == 1:
            text = text.replace(replacement[1], replacement[2], 1)
        elif fix and len(_WEEKDAY.findall(text)) == 1:
            text = _WEEKDAY.sub(fix[1], text)
        else:
            text = f"{text}\n【更正，以此为准】{change.text}"
    amended.consolidated_text = text
    return amended


def plan_batch_turns(
    turn: DebounceResult,
    *,
    bot_id: str,
    bot_names: tuple[str, ...],
    dag: Any,
) -> list[BatchPlan]:
    """Partition a flushed batch into one or more plans, splitting multi-speaker direct @/reply batches per speaker."""
    items = list(turn.items)
    if not items:
        synth = DebounceItem(
            text=turn.consolidated_text, event=None, timestamp=turn.end_time, user_id=turn.user_id, sender_name=turn.user_id
        )
        return [BatchPlan(synth, [synth], [], turn.consolidated_text, False, False, set(), [])]

    explicit_ids = {id(it) for it in items if _is_explicit_bot_item(it, bot_id=bot_id, dag=dag)}
    anchors = [
        it
        for it in items
        if id(it) in explicit_ids
        or (not it.reply_to_id and not it.mentioned_users and not _is_broadcast(it, dag)
            and _is_vocative_item(it, bot_names=bot_names))
    ]

    if anchors:
        ordered_speakers = list(dict.fromkeys(it.user_id for it in anchors if it.user_id))
        if len(ordered_speakers) > 1:
            plans: list[BatchPlan] = []
            for speaker in ordered_speakers:
                sp_anchors = [it for it in anchors if it.user_id == speaker]
                target_items, background_items, primary_item = _partition_anchored(
                    items, sp_anchors, bot_id=bot_id, dag=dag, bot_names=bot_names
                )
                plans.append(
                    _build_batch_plan(
                        primary_item=primary_item,
                        target_items=target_items,
                        background_items=background_items,
                        fallback_text=primary_item.text or turn.consolidated_text,
                        multi_speaker_ambient=False,
                        has_direct_anchor=True,
                        split_multi_direct=True,
                    )
                )
            return plans
        target_items, background_items, primary_item = _partition_anchored(
            items, anchors, bot_id=bot_id, dag=dag, bot_names=bot_names,
        )
        return [
            _build_batch_plan(
                primary_item=primary_item,
                target_items=target_items,
                background_items=background_items,
                fallback_text=turn.consolidated_text,
                multi_speaker_ambient=False,
                has_direct_anchor=True,
            )
        ]

    target_items, background_items = list(items), []
    unique_speakers = list(dict.fromkeys(it.user_id.strip() for it in target_items if (it.user_id or "").strip()))
    multi_speaker_ambient = len(unique_speakers) > 1
    primary_item = _pick_primary_item(target_items, fallback=target_items)
    return [
        _build_batch_plan(
            primary_item=primary_item,
            target_items=target_items,
            background_items=background_items,
            fallback_text=turn.consolidated_text,
            multi_speaker_ambient=multi_speaker_ambient,
            has_direct_anchor=False,
        )
    ]


def plan_batch_turn(
    turn: DebounceResult,
    *,
    bot_id: str,
    bot_names: tuple[str, ...],
    dag: Any,
) -> BatchPlan:
    """Partition a flushed batch into anchored target items vs background context."""
    return plan_batch_turns(turn, bot_id=bot_id, bot_names=bot_names, dag=dag)[0]


def _is_world_sleeping_or_busy(world_state: Any) -> bool:
    """Detect sleeping/busy hints from world_state values (never from dict keys)."""
    if world_state is None:
        return False
    if isinstance(world_state, str):
        low = world_state.lower()
        return any(cue in low for cue in _WORLD_SUPPRESS_CUES)
    if isinstance(world_state, dict):
        for k, v in world_state.items():
            if isinstance(k, str) and k.lower() in _WORLD_BOOL_SUPPRESS_KEYS and v is True:
                return True
            if _is_world_sleeping_or_busy(v):
                return True
        return False
    if isinstance(world_state, (list, tuple, set)):
        return any(_is_world_sleeping_or_busy(elem) for elem in world_state)
    return False


@dataclass(slots=True)
class _RoomRhythmState:
    last_bot_reply_at: float = 0.0
    last_ambient_reply_at: float = 0.0
    ambient_reply_times: list[float] = field(default_factory=list)
    ambient_skip_times: list[float] = field(default_factory=list)
    barge_in_times: list[float] = field(default_factory=list)
    turns_since_bot_reply: int = 0
    first_human_turn_at: float = 0.0
    last_human_turn_at: float = 0.0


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
                oldest = min(
                    self._states,
                    key=lambda k: max(self._states[k].last_human_turn_at, self._states[k].last_bot_reply_at),
                )
                self._states.pop(oldest, None)
            st = _RoomRhythmState()
            self._states[umo] = st
        return st

    @staticmethod
    def _prune_ambient(st: _RoomRhythmState, now: float) -> None:
        cutoff = now - 60.0
        st.ambient_reply_times = [ts for ts in st.ambient_reply_times if ts > cutoff]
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
        st.turns_since_bot_reply += max(1, int(count))
        if st.first_human_turn_at <= 0.0:
            st.first_human_turn_at = cur
        st.last_human_turn_at = max(st.last_human_turn_at, cur)

    def record_bot_reply(self, umo: str, *, now: float | None = None, is_ambient: bool = True) -> None:
        cur = time.time() if now is None else float(now)
        st = self._get_or_create(umo)
        st.last_bot_reply_at = cur
        st.turns_since_bot_reply = 0
        if is_ambient:
            st.last_ambient_reply_at = cur
            self._prune_ambient(st, cur)
            st.ambient_reply_times.append(cur)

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
        if knob == "ghost":
            return False, "ghost_mode"
        cur = time.time() if now is None else float(now)
        st = self._states.get(umo)
        if st is not None:
            if (
                st.last_ambient_reply_at > 0.0
                and self.ambient_cooldown_seconds > 0.0
                and (cur - st.last_ambient_reply_at) < self.ambient_cooldown_seconds
            ):
                return False, "ambient_cooldown"
            self._prune_ambient(st, cur)
            recent_count = len(st.ambient_reply_times)
        else:
            recent_count = 0

        budget = self.budget_lively if knob == "lively" else self.budget_sensible
        if recent_count >= budget:
            return False, "ambient_rate_limit"
        return True, ""

    def compute_homeostatic_adjustment(
        self,
        umo: str,
        *,
        presence_knob: str = "sensible",
        is_direct: bool = False,
        is_ongoing: bool = False,
        world_state: Any = None,
        timing_miss_rate: float | None = None,
        now: float | None = None,
    ) -> tuple[float, float, dict[str, Any]]:
        cur = time.time() if now is None else float(now)
        st = self._states.get(umo)
        if st is not None:
            self._prune_ambient(st, cur)
            has_replied = st.last_bot_reply_at > 0.0
            if has_replied:
                seconds_since = max(0.0, cur - st.last_bot_reply_at)
            elif st.first_human_turn_at > 0.0:
                seconds_since = max(0.0, cur - st.first_human_turn_at)
            else:
                seconds_since = 0.0
            turns_since = st.turns_since_bot_reply
            ambient_last_min = len(st.ambient_reply_times)
            skips_recent = len(st.ambient_skip_times)
            barge_ins_recent = len(st.barge_in_times)
        else:
            has_replied, seconds_since, turns_since, ambient_last_min = False, 0.0, 0, 0
            skips_recent, barge_ins_recent = 0, 0

        eff_tmr: float | None = None
        if timing_miss_rate is not None:
            try:
                val = float(timing_miss_rate)
                if 0.0 <= val <= 1.0:
                    eff_tmr = val
            except (TypeError, ValueError):
                eff_tmr = None

        rhythm_ctx: dict[str, Any] = {
            "seconds_since_bot_reply": round(seconds_since, 1),
            "turns_since_bot_reply": turns_since,
            "ambient_replies_last_min": ambient_last_min,
            "ambient_skips_recent": skips_recent,
            "barge_ins_recent": barge_ins_recent,
        }
        if eff_tmr is not None:
            rhythm_ctx["timing_miss_rate"] = round(eff_tmr, 3)

        knob = (presence_knob or "sensible").strip().lower()
        if not self.homeostatic_enabled or is_direct or is_ongoing or knob == "ghost":
            return 0.0, 0.0, rhythm_ctx

        # Bounded, reversible adaptive feedback delta from timing_miss_rate, [SKIP], and barge-ins.
        fb_join = 0.0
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
        if fb_join > 0.0:
            rhythm_ctx["adaptive_join_delta"] = fb_join

        base_join, base_conf = 0.0, 0.0
        if has_replied and seconds_since < _RECENT_REPLY_TIGHTEN_WINDOW:
            base_join, base_conf = _RECENT_REPLY_JOIN_DELTA, _RECENT_REPLY_CONF_DELTA
        elif not _is_world_sleeping_or_busy(world_state) and seconds_since >= self.silence_relax_seconds and turns_since >= self.silence_relax_turns:
            time_excess = max(0.0, (seconds_since - self.silence_relax_seconds) / self.silence_relax_seconds)
            turn_excess = max(0.0, (turns_since - self.silence_relax_turns) / float(self.silence_relax_turns))
            progress = min(1.0, 0.35 + 0.65 * min(1.0, 0.5 * (time_excess + turn_excess)))
            base_join = round(_MAX_SILENCE_JOIN_RELAX * progress, 4)
            base_conf = round(_MAX_SILENCE_CONF_RELAX * progress, 4)

        total_join = round(max(_MAX_SILENCE_JOIN_RELAX, min(_MAX_TOTAL_JOIN_DELTA, base_join + fb_join)), 4)
        total_conf = round(max(_MAX_SILENCE_CONF_RELAX, min(_MAX_TOTAL_CONF_DELTA, base_conf + fb_conf)), 4)
        return total_join, total_conf, rhythm_ctx

    def reset_session(self, umo: str) -> None:
        self._states.pop(umo, None)
