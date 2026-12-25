"""ExtensionHandle and DynamicsHub singleton for Dynamics SDK v2."""

from __future__ import annotations

import sys
import types
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .bus import EventBus
from .games import DEFAULT_CATALOG, GameCatalog
from .gateway import LLMGateway, _ScopedLLMGateway
from .io_runner import IORunner
from .model_routes import ModelRoutes
from .panel import PanelRouter
from .slots import SlotRegistry
from .tool_capabilities import ToolCapabilities, ToolCapability
from .turn_context import TurnStagingRegistry
from .types import SDK_API_VERSION, ApiRoute, CapabilityInfo, SlotCandidate, TabSpec


class ExtensionHandle:
    """Scoped extension handle with atomic ``dispose()`` hot-reload cleanup."""

    def __init__(self, hub: DynamicsHub, plugin_id: str, version: str) -> None:
        self._hub, self.plugin_id, self.version, self._disposed = hub, plugin_id, version, False

    @property
    def disposed(self) -> bool:
        return self._disposed

    @property
    def hub(self) -> DynamicsHub:
        return self._hub

    @property
    def bus(self) -> EventBus:
        return self._hub.bus

    @property
    def slots(self) -> SlotRegistry:
        return self._hub.slots

    @property
    def panel(self) -> PanelRouter:
        return self._hub.panel

    @property
    def llm(self) -> Any:
        return _ScopedLLMGateway(self._hub.llm, self.plugin_id, self)

    @property
    def io(self) -> IORunner:
        return self._hub.io

    def submit_io(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        name: str = "io",
        timeout: float | None = None,
        on_drop: Callable[[], None] | None = None,
    ) -> bool:
        self._alive()
        return self._hub.submit_io(coro_factory, name=name, timeout=timeout, plugin_id=self.plugin_id, on_drop=on_drop)

    def has_active_turn(self, umo: str = "") -> bool:
        return self._hub.has_active_turn(umo)

    def turn_staging_status(self, umo: str = "") -> str:
        """An expired tool must discard its output, including direct delivery."""
        return self._hub.turn_staging_status(umo)

    def stage_turn_attachment(self, umo: str, attachment: dict[str, Any]) -> bool:
        self._alive()
        return self._hub.stage_turn_attachment(umo, attachment)

    def _alive(self) -> None:
        if self._disposed:
            raise RuntimeError(f"ExtensionHandle '{self.plugin_id}' is disposed.")

    def on(self, event_name: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        self._alive()
        return self._hub.bus.subscribe(event_name, self.plugin_id, handler, priority=priority)

    def use(self, stage: str, handler: Callable[..., Any], *, priority: int = 100) -> Callable[[], None]:
        self._alive()
        return self._hub.bus.use(stage, self.plugin_id, handler, priority=priority)

    def register_tool(self, spec: ToolCapability) -> Callable[[], None]:
        self._alive()
        return self._hub.tool_capabilities.register(self.plugin_id, spec)

    def register_slot(
        self,
        slot_id: str,
        provider_id: str,
        handler: Any,
        *,
        label: str = "",
        description: str = "",
        priority: int = 100,
        is_builtin: bool | None = None,
    ) -> SlotCandidate:
        self._alive()
        return self._hub.slots.register(
            slot_id, provider_id, self.plugin_id, handler,
            label=label, description=description, priority=priority, is_builtin=is_builtin,
        )

    def register_api(self, method: str, path: str, handler: Callable[..., Any], *, summary: str = "") -> ApiRoute:
        self._alive()
        return self._hub.panel.register_api(self.plugin_id, method, path, handler, summary=summary)

    def register_official_tab(
        self, tab_id: str, title: str, *, icon: str = "layers", order: int = 50, api_prefix: str = "", static_mounts: dict[str, str] | None = None
    ) -> TabSpec:
        self._alive()
        return self._hub.panel.register_official_tab(self.plugin_id, tab_id, title, icon=icon, order=order, api_prefix=api_prefix, static_mounts=static_mounts)

    def register_schema_tab(
        self, tab_id: str, title: str, schema: dict[str, Any], *, icon: str = "puzzle", order: int = 200, api_prefix: str = ""
    ) -> TabSpec:
        self._alive()
        return self._hub.panel.register_schema_tab(self.plugin_id, tab_id, title, schema, icon=icon, order=order, api_prefix=api_prefix)

    def register_iframe_tab(
        self, tab_id: str, title: str, iframe_url: str, *, icon: str = "window", order: int = 210, api_prefix: str = "", static_mounts: dict[str, str] | None = None
    ) -> TabSpec:
        self._alive()
        return self._hub.panel.register_iframe_tab(self.plugin_id, tab_id, title, iframe_url, icon=icon, order=order, api_prefix=api_prefix, static_mounts=static_mounts)

    def register_static_mount(self, mount_name: str, directory: str | Path) -> str:
        self._alive()
        return self._hub.panel.register_static_mount(self.plugin_id, mount_name, directory)

    def publish_game_catalog(self, catalog: GameCatalog) -> None:
        """Replace the optional Wiki extension's in-memory directory atomically."""
        self._alive()
        if self.plugin_id != "game_wiki":
            raise ValueError("Only game_wiki may publish game identities")
        self._hub.game_catalog = catalog

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._hub.model_routes.remove(self)
        # Bindings retain stores and callbacks. Only the current owner may
        # release them, since a replacement can bind before the old unload.
        for name in ("_member_controls", "_member_summary", "_chronicle_controls", "_model_profiles"):
            binding = getattr(self._hub, name, None)
            if binding is not None and binding[0] is self:
                delattr(self._hub, name)
        self._hub.tool_capabilities.remove_plugin(self.plugin_id)
        self._hub.bus.remove_plugin(self.plugin_id)
        self._hub.slots.remove_plugin(self.plugin_id)
        self._hub.panel.remove_plugin(self.plugin_id)
        self._hub.llm.cancel_plugin(self.plugin_id)
        self._hub.io.cancel_plugin(self.plugin_id)
        if self._hub._extensions.get(self.plugin_id) is self:
            self._hub._extensions.pop(self.plugin_id, None)
            if self.plugin_id == "game_wiki":
                self._hub.game_catalog = DEFAULT_CATALOG


class DynamicsHub:
    """Central star-topology hub owned by Core and shared via ``chat_dynamics.sdk``."""

    def __init__(self) -> None:
        self.bus, self.slots, self.panel, self.llm = EventBus(), SlotRegistry(), PanelRouter(), LLMGateway()
        self.io = IORunner()
        self._turn_staging = TurnStagingRegistry()
        self.game_catalog = DEFAULT_CATALOG
        self._extensions: dict[str, ExtensionHandle] = {}
        self.tool_capabilities = ToolCapabilities()
        self.model_routes = ModelRoutes()

    def submit_io(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        name: str = "io",
        timeout: float | None = None,
        plugin_id: str = "",
        on_drop: Callable[[], None] | None = None,
    ) -> bool:
        return self.io.submit(coro_factory, name=name, timeout=timeout, plugin_id=plugin_id, on_drop=on_drop)

    def open_turn_staging(self, umo: str, ctx_extra: dict[str, Any] | None = None) -> Any:
        return self._turn_staging.open(umo, ctx_extra=ctx_extra)

    def has_active_turn(self, umo: str = "") -> bool:
        return self._turn_staging.has_active_turn(umo)

    def turn_staging_status(self, umo: str = "") -> str:
        return self._turn_staging.status(umo)

    def stage_turn_attachment(self, umo: str, attachment: dict[str, Any]) -> bool:
        return self._turn_staging.stage_attachment(umo, attachment)

    def register_extension(
        self,
        plugin_id: str,
        version: str,
        *,
        title: str = "",
        description: str = "",
        official: bool = False,
        api_prefix: str = "",
        sdk_version: str = SDK_API_VERSION,
    ) -> ExtensionHandle:
        if sdk_version.split(".")[0] != SDK_API_VERSION.split(".")[0]:
            raise ValueError(f"Incompatible SDK version '{sdk_version}'; Core provides '{SDK_API_VERSION}'.")
        if plugin_id in self._extensions:
            self._extensions[plugin_id].dispose()
        handle = ExtensionHandle(self, plugin_id, version)
        self._extensions[plugin_id] = handle
        self.panel.register_capability(CapabilityInfo(plugin_id, version, title or plugin_id, description, official, api_prefix))
        return handle

    def get_capabilities_payload(self) -> dict[str, Any]:
        return self.panel.capabilities_payload(self.slots)

    def get_slots_payload(self) -> dict[str, Any]:
        return {"sdk_version": SDK_API_VERSION, **self.slots.snapshot()}

    def update_slot(self, slot_id: str, active: str | list[str]) -> dict[str, Any]:
        return {"sdk_version": SDK_API_VERSION, "slot": self.slots.set_active(slot_id, active)}

    def reset(self) -> None:
        self._turn_staging.clear()
        for h in list(self._extensions.values()):
            h.dispose()
        self.bus, self.slots, self.panel, self.llm = EventBus(), SlotRegistry(), PanelRouter(), LLMGateway()
        self.io = IORunner()
        self._turn_staging = TurnStagingRegistry()
        self.game_catalog = DEFAULT_CATALOG
        self._extensions.clear()
        self.tool_capabilities = ToolCapabilities()
        self.model_routes = ModelRoutes()


_STATE_MOD = "_dynamics_sdk_v2_state"
_state = sys.modules.get(_STATE_MOD)
if _state is None:
    _state = types.ModuleType(_STATE_MOD)
    sys.modules[_STATE_MOD] = _state
if not hasattr(_state, "default_hub"):
    _state.default_hub = DynamicsHub()  # type: ignore[attr-defined]
_DEFAULT_HUB: DynamicsHub = _state.default_hub  # type: ignore[attr-defined]
if not hasattr(_DEFAULT_HUB, "tool_capabilities"):
    _DEFAULT_HUB.tool_capabilities = ToolCapabilities()


def get_hub() -> DynamicsHub:
    return _DEFAULT_HUB


def reset_hub() -> DynamicsHub:
    _DEFAULT_HUB.reset()
    return _DEFAULT_HUB


def register_extension(
    plugin_id: str,
    version: str,
    *,
    title: str = "",
    description: str = "",
    official: bool = False,
    api_prefix: str = "",
    sdk_version: str = SDK_API_VERSION,
) -> ExtensionHandle:
    return _DEFAULT_HUB.register_extension(
        plugin_id, version, title=title, description=description,
        official=official, api_prefix=api_prefix, sdk_version=sdk_version,
    )
