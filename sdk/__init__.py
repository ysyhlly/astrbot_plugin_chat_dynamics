"""AstrBot Dynamics SDK v2 public interface."""

# ruff: noqa: E402
from __future__ import annotations

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

# AstrBot removes data.plugins.<plugin>.* on unload. Keep the SDK's module
# identities (including relative imports in delayed callbacks) under the
# public package for the lifetime of the shared v2 hub.
_PUBLIC = "chat_dynamics.sdk"
_SUBMODULES = (
    "types", "bus", "callbacks", "slots", "store", "gateway", "gateway_scope", "embed_cache", "io_runner", "panel", "hub",
    "config_schema", "qq_sticker", "turn_context", "snapshot_turn", "games", "growth", "member_preferences",
    "model_profiles", "model_routes", "tool_capabilities", "usage", "agency", "expression", "followup", "project_progress",
)


def _bind_private_sdk() -> None:
    parent = sys.modules.get("chat_dynamics")
    if parent is None:
        try:
            parent = import_module("chat_dynamics")
        except ModuleNotFoundError as exc:
            if exc.name != "chat_dynamics":
                raise
            parent = ModuleType("chat_dynamics")
            parent.__path__ = []
            sys.modules["chat_dynamics"] = parent

    # Split installs have no top-level package on sys.path. A package-local
    # search path lets normal import locks, failed imports and reload() work.
    if not getattr(parent, "__path__", None):
        parent.__path__ = [str(Path(__file__).resolve().parents[1])]
    previous = sys.modules.get(_PUBLIC)
    if getattr(previous, "_IS_DYNAMICS_STUB", False):
        del sys.modules[_PUBLIC]
    try:
        public = import_module(_PUBLIC)
    except BaseException:
        if previous is not None:
            sys.modules[_PUBLIC] = previous
        raise

    if getattr(public, "SDK_API_VERSION", "").split(".")[0] != "2":
        raise ImportError("Expected Dynamics SDK major version 2")
    modules = {name: import_module(f"{_PUBLIC}.{name}") for name in _SUBMODULES}
    parent.sdk = public
    for name, module in modules.items():
        sys.modules[f"{__name__}.{name}"] = module
        globals()[name] = module
    sys.modules[__name__] = public


if __name__ != _PUBLIC:
    _bind_private_sdk()

from . import games, growth, member_preferences, model_profiles, tool_capabilities
from .bus import EVENT_NAMES, MIDDLEWARE_NAMES, EventBus
from .config_schema import SECRET_MASK, ConfigSchemaManager
from .embed_cache import EmbedCache
from .gateway import LLMGateway, TokenUsageRecord, estimate_tokens, extract_or_estimate_usage
from .hub import DynamicsHub, ExtensionHandle, get_hub, register_extension, reset_hub
from .io_runner import IORunner
from .panel import PanelRouter
from .qq_sticker import (
    STICKER_SUMMARY,
    build_qq_sticker_segments,
    is_sticker_attachment,
    parse_aiocqhttp_umo,
    resolve_aiocqhttp_client,
    resolve_sticker_file_value,
    try_send_qq_sticker,
    try_send_qq_sticker_for_event,
)
from .slots import SlotRegistry
from .store import SQLiteStore
from .tool_capabilities import ToolCapability, ToolScope
from .turn_context import ActiveTurnStaging, TurnStagingRegistry
from .types import (
    BUILTIN_PROVIDER_ID,
    OFFICIAL_SLOTS,
    SDK_API_VERSION,
    ApiRoute,
    CapabilityInfo,
    IdleTickEvent,
    PersonaChangedEvent,
    ReplyContext,
    ReplyDraft,
    ReplySentEvent,
    SlotCandidate,
    SlotHealth,
    SlotSpec,
    TabSpec,
    TurnEvent,
)


def is_in_active_turn(umo: str = "") -> bool:
    """Return True when executing inside a Core-managed reply turn for ``umo``."""
    return get_hub().has_active_turn(umo)


def turn_staging_status(umo: str = "") -> str:
    """Return active, inactive or expired. Never directly deliver expired tool output."""
    return get_hub().turn_staging_status(umo)


def stage_turn_attachment(umo: str, attachment: dict[str, Any]) -> bool:
    """Stage a sticker/image attachment for Core Pacer delivery during an active reply turn."""
    return get_hub().stage_turn_attachment(umo, attachment)


__all__ = [
    "ToolCapability", "ToolScope", "model_profiles", "tool_capabilities",
    "BUILTIN_PROVIDER_ID", "EVENT_NAMES", "MIDDLEWARE_NAMES", "OFFICIAL_SLOTS", "SDK_API_VERSION", "SECRET_MASK",
    "STICKER_SUMMARY", "ActiveTurnStaging", "ApiRoute", "CapabilityInfo", "ConfigSchemaManager", "DynamicsHub",
    "EventBus", "EmbedCache", "ExtensionHandle", "IORunner", "IdleTickEvent", "LLMGateway", "PanelRouter", "PersonaChangedEvent",
    "ReplyContext", "ReplyDraft", "ReplySentEvent", "SQLiteStore", "SlotCandidate", "SlotHealth", "SlotRegistry",
    "SlotSpec", "TabSpec", "TokenUsageRecord", "TurnEvent", "TurnStagingRegistry", "build_qq_sticker_segments",
    "estimate_tokens", "extract_or_estimate_usage", "games", "get_hub", "growth", "member_preferences", "is_in_active_turn", "is_sticker_attachment",
    "parse_aiocqhttp_umo", "register_extension", "reset_hub", "resolve_aiocqhttp_client",
    "resolve_sticker_file_value", "stage_turn_attachment", "turn_staging_status", "try_send_qq_sticker", "try_send_qq_sticker_for_event",
]
