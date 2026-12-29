"""Public constants, slot specs, and data models for Dynamics SDK v2."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

SDK_API_VERSION = "2.0"
BUILTIN_PROVIDER_ID = "builtin"


@dataclass(frozen=True, slots=True)
class SlotSpec:
    slot_id: str
    title: str
    mode: Literal["single", "multi"] = "single"
    owner: str = ""
    description: str = ""


OFFICIAL_SLOTS: dict[str, SlotSpec] = {
    "chat.decider": SlotSpec("chat.decider", "参与决策器", "single", "chat_dynamics", "决定机器人是否介入当前群聊发言。"),
    "chat.pacer": SlotSpec("chat.pacer", "回复节奏器", "single", "chat_dynamics", "控制回复分段拆句与拟人化发送节奏。"),
    "memory.retriever": SlotSpec("memory.retriever", "记忆检索器", "single", "dynamics_memory", "从统一证据与记忆库中召回相关上下文。"),
    "memory.reranker": SlotSpec("memory.reranker", "记忆重排器", "single", "dynamics_memory", "对召回的候选记忆进行相关性重排序。"),
    "world.horizon_source": SlotSpec("world.horizon_source", "见闻信源", "multi", "dynamics_world", "角色空闲深读使用的可叠加多源内容适配器。"),
    "visual.image_backend": SlotSpec("visual.image_backend", "图像生成后端", "single", "visual_media", "根据提示词与参考图生成或编辑图片。"),
}


@dataclass(slots=True)
class TurnEvent:
    umo: str
    group_id: str
    sender_id: str
    sender_name: str
    text: str
    timestamp: float = field(default_factory=time.time)
    message_id: str = ""
    is_bot: bool = False
    mentions_bot: bool = False
    persona_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ReplySentEvent:
    umo: str
    group_id: str
    reply_text: str
    segments: list[str] = field(default_factory=list)
    persona_id: str = ""
    timestamp: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class IdleTickEvent:
    umo: str = ""
    persona_id: str = ""
    now: float = field(default_factory=time.time)
    idle_seconds: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PersonaChangedEvent:
    umo: str
    old_persona_id: str
    new_persona_id: str
    timestamp: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ReplyContext:
    umo: str
    group_id: str
    persona_id: str
    trigger_text: str
    sender_id: str = ""
    sender_name: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)
    system_blocks: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    # Local-only prefetch guard. It must never enter persisted reply metadata.
    prefetch_valid: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    memory_valid: Callable[[], bool] | None = field(default=None, repr=False, compare=False)

    def add_block(self, tag: str, content: str) -> None:
        if text := content.strip():
            self.system_blocks.append(f"[{tag}]\n{text}")


@dataclass(slots=True)
class ReplyDraft:
    umo: str
    group_id: str
    persona_id: str
    text: str
    attachments: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    suppress: bool = False


@dataclass(slots=True)
class SlotCandidate:
    slot_id: str
    provider_id: str
    plugin_id: str
    handler: Any
    label: str = ""
    description: str = ""
    priority: int = 100
    is_builtin: bool = False


@dataclass(slots=True)
class SlotHealth:
    error_count: int = 0
    last_error: str = ""
    last_error_at: float = 0.0
    circuit_open_until: float = 0.0


@dataclass(slots=True)
class ApiRoute:
    method: str
    path: str
    handler: Callable[..., Any]
    plugin_id: str
    summary: str = ""


@dataclass(slots=True)
class TabSpec:
    tab_id: str
    plugin_id: str
    title: str
    kind: Literal["official", "schema", "iframe"]
    icon: str = "puzzle"
    order: int = 100
    api_prefix: str = ""
    schema: dict[str, Any] | None = None
    iframe_url: str = ""
    static_mounts: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class CapabilityInfo:
    plugin_id: str
    version: str
    title: str = ""
    description: str = ""
    official: bool = False
    api_prefix: str = ""
    healthy: bool = True
    registered_at: float = field(default_factory=time.time)
