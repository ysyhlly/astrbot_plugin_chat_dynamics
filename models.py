"""Domain models for AstrBot Chat Dynamics v2 Core."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from .defaults import (
    DEFAULT_AGENT_CONCURRENCY,
    DEFAULT_DEBOUNCE_MAX_CAP,
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_EXTENDED_COOLDOWN,
    DEFAULT_HOST_HISTORY_MESSAGES,
    DEFAULT_QUOTE_MAX_CHARS,
    DEFAULT_REPLY_HISTORY_MESSAGES,
)
from .sdk.config_schema import _coerce_bool


class GroupChatMode(str, Enum):
    """Dominant conversational energy mode of a group session."""

    FAST_BANTER = "fast_banter"
    SERIOUS_INQUIRY = "serious_inquiry"
    CHILL_FADE = "chill_fade"


@dataclass(slots=True)
class CoreConfig:
    """Validated user-facing Core configuration (18 focused keys)."""

    enable: bool = True
    takeover_all: bool = False
    takeover_groups: list[str] = field(default_factory=list)
    exclude_groups: list[str] = field(default_factory=list)
    private_chat_enabled: bool = False
    shadow_mode: bool = False
    bot_names: list[str] = field(default_factory=list)
    presence_knob: str = "sensible"
    participation_backend: str = "jev"
    decision_provider: str = ""
    routing_backend: str = "rerank"
    rerank_provider: str = ""
    reply_provider: str = ""
    reply_history_messages: int = DEFAULT_REPLY_HISTORY_MESSAGES
    quote_max_chars: int = DEFAULT_QUOTE_MAX_CHARS
    host_history_messages: int = DEFAULT_HOST_HISTORY_MESSAGES
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS
    max_concurrent_agents: int = DEFAULT_AGENT_CONCURRENCY

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> CoreConfig:
        data = raw or {}
        presence = str(data.get("presence_knob") or "sensible").strip().lower()
        if presence not in {"ghost", "sensible", "lively"}:
            presence = "sensible"
        p_backend = str(data.get("participation_backend") or "jev").strip().lower()
        if p_backend not in {"jev", "llm"}:
            p_backend = "jev"
        r_backend = str(data.get("routing_backend") or "rerank").strip().lower()
        if r_backend not in {"rerank", "llm"}:
            r_backend = "rerank"

        def _str_list(val: Any) -> list[str]:
            if not isinstance(val, list):
                return []
            return [str(x).strip() for x in val if str(x).strip()]

        try:
            debounce = max(0.2, min(15.0, float(data.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))))
        except (TypeError, ValueError):
            debounce = DEFAULT_DEBOUNCE_SECONDS
        try:
            conc = max(1, min(16, int(data.get("max_concurrent_agents", DEFAULT_AGENT_CONCURRENCY))))
        except (TypeError, ValueError):
            conc = DEFAULT_AGENT_CONCURRENCY
        try:
            reply_history = max(1, min(200, int(data.get("reply_history_messages", DEFAULT_REPLY_HISTORY_MESSAGES))))
        except (TypeError, ValueError):
            reply_history = DEFAULT_REPLY_HISTORY_MESSAGES
        try:
            quote_chars = max(50, min(4000, int(data.get("quote_max_chars", DEFAULT_QUOTE_MAX_CHARS))))
        except (TypeError, ValueError):
            quote_chars = DEFAULT_QUOTE_MAX_CHARS
        try:
            host_history = max(0, min(100, int(data.get("host_history_messages", DEFAULT_HOST_HISTORY_MESSAGES))))
        except (TypeError, ValueError):
            host_history = DEFAULT_HOST_HISTORY_MESSAGES

        return cls(
            enable=_coerce_bool(data.get("enable", True), True),
            takeover_all=_coerce_bool(data.get("takeover_all", False), False),
            takeover_groups=_str_list(data.get("takeover_groups")),
            exclude_groups=_str_list(data.get("exclude_groups")),
            private_chat_enabled=_coerce_bool(data.get("private_chat_enabled", False), False),
            shadow_mode=_coerce_bool(data.get("shadow_mode", False), False),
            bot_names=_str_list(data.get("bot_names")),
            presence_knob=presence,
            participation_backend=p_backend,
            decision_provider=str(data.get("decision_provider") or "").strip(),
            routing_backend=r_backend,
            rerank_provider=str(data.get("rerank_provider") or "").strip(),
            reply_provider=str(data.get("reply_provider") or "").strip(),
            reply_history_messages=reply_history,
            quote_max_chars=quote_chars,
            host_history_messages=host_history,
            debounce_seconds=debounce,
            max_concurrent_agents=conc,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def extended_debounce_seconds(self) -> float:
        return max(self.debounce_seconds + 1.5, min(DEFAULT_DEBOUNCE_MAX_CAP, DEFAULT_EXTENDED_COOLDOWN))

    def is_scope_enabled(self, group_id: str, *, is_private: bool = False, umo: str = "") -> bool:
        from .scope import takeover
        return takeover(self, group_id, is_private, umo)[0]


@dataclass(slots=True)
class RoomTelemetrics:
    """Rolling physical metrics for a UMO session."""

    mpm: float = 0.0
    token_density: float = 0.0
    emoji_ratio: float = 0.0
    punctuation_formality: float = 0.5
    sample_size: int = 0
    window_duration: float = 60.0
    unique_speakers: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DebounceItem:
    """Single message fragment buffered inside a debounce slot."""

    text: str
    event: Any
    timestamp: float
    msg_id: str = ""
    reply_to_id: str = ""
    mentioned_users: list[str] = field(default_factory=list)
    image_attachments: list[dict[str, Any]] = field(default_factory=list)
    user_id: str = ""
    sender_name: str = ""


@dataclass(slots=True)
class DebounceResult:
    """Consolidated conversational turn flushed from a debounce window."""

    umo: str
    user_id: str
    consolidated_text: str
    items: list[DebounceItem]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def last_event(self) -> Any:
        return self.items[-1].event if self.items else None

    @property
    def last_msg_id(self) -> str:
        return self.items[-1].msg_id if self.items else ""

    @property
    def first_reply_to_id(self) -> str:
        for it in self.items:
            if it.reply_to_id:
                return it.reply_to_id
        return ""

    @property
    def image_attachments(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for it in self.items:
            out.extend(it.image_attachments)
        return out

    @property
    def start_time(self) -> float:
        return float(self.metadata.get("start_time", 0.0))

    @property
    def end_time(self) -> float:
        return float(self.metadata.get("end_time", 0.0))

    @property
    def message_count(self) -> int:
        return len(self.items)

    @property
    def was_extended(self) -> bool:
        return bool(self.metadata.get("was_extended", False))

    @property
    def speaker_ids(self) -> list[str]:
        seen: list[str] = []
        for it in self.items:
            uid = (it.user_id or "").strip()
            if uid and uid not in seen:
                seen.append(uid)
        if seen:
            return seen
        uid = (self.user_id or "").strip()
        return [uid] if uid and uid != "__room__" else []

    @property
    def is_multi_speaker(self) -> bool:
        return len(self.speaker_ids) > 1


@dataclass(slots=True)
class ConversationNode:
    """Discrete turn node in the per-UMO ConversationDAG."""

    msg_id: str
    user_id: str
    sender_name: str
    text: str
    timestamp: float
    reply_to_id: str = ""
    mentioned_users: list[str] = field(default_factory=list)
    parent_ids: set[str] = field(default_factory=set)
    child_ids: set[str] = field(default_factory=set)
    thread_id: str = ""
    topic_id: str = ""
    edge_kinds: dict[str, str] = field(default_factory=dict)
    is_bot: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_summary(self) -> dict[str, Any]:
        return {
            "msg_id": self.msg_id,
            "user_id": self.user_id,
            "sender_name": self.sender_name,
            "text": self.text[:240],
            "timestamp": self.timestamp,
            "reply_to_id": self.reply_to_id,
            "thread_id": self.thread_id,
            "topic_id": self.topic_id,
            "is_bot": self.is_bot,
        }


@dataclass(slots=True)
class TopicRecord:
    """Active discussion cluster tracked inside a UMO session."""

    topic_id: str
    label: str
    created_at: float
    updated_at: float
    message_ids: list[str] = field(default_factory=list)
    participants: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "label": self.label,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "message_count": len(self.message_ids),
            "participants": sorted(self.participants),
        }


@dataclass(slots=True)
class RoutingResult:
    """Deterministic + attributed discussion/recipient resolution for a turn."""

    topic_id: str = ""
    topic_confidence: float = 0.0
    addressee_ids: tuple[str, ...] = ()
    addressee_confidence: float = 0.0
    bot_is_addressee: bool = False
    explicit_mention: bool = False
    vocative_mention: bool = False
    explicit_reply_to_bot: bool = False
    ongoing_bot_thread: bool = False
    backend_used: str = "rules"
    reason: str = "rule_default"
    # Internal diagnostics only. Never included in the classifier or middleware payload.
    trace: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "topic_confidence": round(self.topic_confidence, 4),
            "addressee_ids": list(self.addressee_ids),
            "addressee_confidence": round(self.addressee_confidence, 4),
            "bot_is_addressee": self.bot_is_addressee,
            "explicit_mention": self.explicit_mention,
            "vocative_mention": self.vocative_mention,
            "explicit_reply_to_bot": self.explicit_reply_to_bot,
            "ongoing_bot_thread": self.ongoing_bot_thread,
            "backend_used": self.backend_used,
            "reason": self.reason,
        }


@dataclass(slots=True)
class DecisionInput:
    """Immutable turn snapshot passed into the `chat.decider` slot."""

    umo: str
    group_id: str
    user_id: str
    sender_name: str
    text: str
    msg_id: str
    persona_id: str
    vibe_mode: GroupChatMode
    telemetrics: RoomTelemetrics
    routing: RoutingResult
    recent_history: list[dict[str, Any]] = field(default_factory=list)
    explicit_mention: bool = False
    vocative_mention: bool = False
    explicit_reply_to_bot: bool = False
    ongoing_bot_thread: bool = False
    is_private: bool = False
    presence_knob: str = "sensible"
    previous_state: str = "observing"
    bot_names: tuple[str, ...] = ()
    homeostatic_join_delta: float = 0.0
    homeostatic_conf_delta: float = 0.0
    force_complete: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    context_blocks: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParticipationDecision:
    """Output contract of the `chat.decider` slot."""

    should_reply: bool
    action: str = "ignore"
    state: str = "observing"
    length: str = "normal"
    reason: str = "low_value_chatter"
    confidence: float = 0.0
    join_probability: float = 0.0
    target_msg_id: str = ""
    backend: str = "builtin"
    goal: str = ""
    delay_scale: float = 1.0
    wait_for_completion: bool = False
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_reply": self.should_reply,
            "action": self.action,
            "state": self.state,
            "length": self.length,
            "reason": self.reason,
            "confidence": round(self.confidence, 4),
            "join_probability": round(self.join_probability, 4),
            "target_msg_id": self.target_msg_id,
            "backend": self.backend,
            "goal": self.goal,
            "delay_scale": round(self.delay_scale, 3),
            "wait_for_completion": self.wait_for_completion,
            "timestamp": self.timestamp,
        }


@dataclass(slots=True)
class PacedSegment:
    """Single outgoing text segment with pre-send typing/pacing delay."""

    text: str
    delay_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "delay_seconds": round(self.delay_seconds, 3)}


@dataclass(slots=True)
class PacedPlan:
    """Output contract of the `chat.pacer` slot."""

    segments: list[PacedSegment] = field(default_factory=list)
    mode: str = GroupChatMode.CHILL_FADE.value
    total_delay_seconds: float = 0.0
    backend: str = "builtin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments": [s.to_dict() for s in self.segments],
            "mode": self.mode,
            "total_delay_seconds": round(self.total_delay_seconds, 3),
            "backend": self.backend,
        }


def coerce_decision(raw: Any, msg_id: str) -> ParticipationDecision:
    if isinstance(raw, ParticipationDecision):
        return raw
    if isinstance(raw, dict):
        should = bool(raw.get("should_reply", False))
        return ParticipationDecision(
            should_reply=should,
            action=str(raw.get("action") or ("reply" if should else "ignore")),
            state=str(raw.get("state") or "casual"),
            length=str(raw.get("length") or "normal"),
            reason=str(raw.get("reason") or "custom_decider"),
            confidence=float(raw.get("confidence", 1.0)),
            join_probability=float(raw.get("join_probability", 1.0 if should else 0.0)),
            target_msg_id=str(raw.get("target_msg_id") or msg_id),
            backend=str(raw.get("backend") or "custom"),
            goal=str(raw.get("goal") or ""),
        )
    raise TypeError(f"Invalid chat.decider output type: {type(raw).__name__}")


def coerce_plan(raw: Any, mode: GroupChatMode) -> PacedPlan:
    if isinstance(raw, PacedPlan):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
        segs = [
            PacedSegment(text=str(s.get("text", "")), delay_seconds=float(s.get("delay_seconds", 0.0)))
            for s in raw["segments"]
            if isinstance(s, dict) and str(s.get("text", "")).strip()
        ]
        if segs:
            return PacedPlan(segments=segs, mode=mode.value, total_delay_seconds=sum(s.delay_seconds for s in segs), backend="custom")
    if isinstance(raw, list) and all(isinstance(s, str) for s in raw):
        segs = [PacedSegment(text=s, delay_seconds=0.0) for s in raw if s.strip()]
        if segs:
            return PacedPlan(segments=segs, mode=mode.value, total_delay_seconds=0.0, backend="custom")
    raise TypeError(f"Invalid chat.pacer output type: {type(raw).__name__}")
