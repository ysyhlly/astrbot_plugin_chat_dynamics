"""Panel router for capabilities, REST routes, static mounts, and 3rd-party UI tabs."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .slots import SlotRegistry
from .types import SDK_API_VERSION, ApiRoute, CapabilityInfo, TabSpec

logger = logging.getLogger("chat_dynamics.sdk.panel")


class PanelRouter:
    """Registry of plugin capabilities, REST routes, static mounts, and SPA tabs."""

    def __init__(self) -> None:
        self._caps: dict[str, CapabilityInfo] = {}
        self._routes: dict[tuple[str, str], ApiRoute] = {}
        self._tabs: dict[str, TabSpec] = {}
        self._mounts: dict[tuple[str, str], str] = {}
        self._route_listeners: list[Callable[[ApiRoute], Any]] = []
        self._static_url_builder: Callable[[str, str], str] | None = None

    def _resolve_mount_url(self, plugin_id: str, mount_name: str) -> str:
        return self._static_url_builder(plugin_id, mount_name) if self._static_url_builder else f"/static/dynamics/{plugin_id}/{mount_name}"

    def add_route_listener(self, callback: Callable[[ApiRoute], Any]) -> Callable[[], None]:
        """Subscribe to route registrations; replays already-registered routes immediately."""
        self._route_listeners.append(callback)
        for route in list(self._routes.values()):
            try:
                callback(route)
            except Exception as exc:
                logger.warning("Route listener replay failed for %s %s: %s", route.method, route.path, exc)
        return lambda: self._route_listeners.remove(callback) if callback in self._route_listeners else None

    def set_static_url_builder(self, builder: Callable[[str, str], str] | None) -> None:
        """Configure how static mounts resolve to public URLs (e.g. AstrBot Plugin Pages)."""
        self._static_url_builder = builder

    def register_capability(self, info: CapabilityInfo) -> None:
        self._caps[info.plugin_id] = info

    def register_api(self, plugin_id: str, method: str, path: str, handler: Callable[..., Any], *, summary: str = "") -> ApiRoute:
        m, p = method.upper().strip(), "/" + path.strip().lstrip("/")
        if not p.startswith("/api/dynamics/"):
            raise ValueError(f"API path '{p}' must start with '/api/dynamics/'.")
        if (prev := self._routes.get((m, p))) is not None and prev.plugin_id != plugin_id:
            raise ValueError(f"Route {m} {p} already owned by '{prev.plugin_id}'.")
        route = ApiRoute(m, p, handler, plugin_id, summary)
        self._routes[(m, p)] = route
        for listener in list(self._route_listeners):
            try:
                listener(route)
            except Exception as exc:
                logger.warning("Route listener failed for %s %s: %s", m, p, exc)
        return route

    def _add_tab(self, spec: TabSpec) -> TabSpec:
        if (prev := self._tabs.get(spec.tab_id)) is not None and prev.plugin_id != spec.plugin_id:
            raise ValueError(f"Tab '{spec.tab_id}' already owned by '{prev.plugin_id}'.")
        self._tabs[spec.tab_id] = spec
        return spec

    def register_official_tab(self, plugin_id: str, tab_id: str, title: str, *, icon: str = "layers", order: int = 50, api_prefix: str = "", static_mounts: dict[str, str] | None = None) -> TabSpec:
        return self._add_tab(TabSpec(tab_id, plugin_id, title, "official", icon, order, api_prefix, None, "", dict(static_mounts or {})))

    def register_schema_tab(self, plugin_id: str, tab_id: str, title: str, schema: dict[str, Any], *, icon: str = "puzzle", order: int = 200, api_prefix: str = "") -> TabSpec:
        if not isinstance(schema, dict):
            raise ValueError("Schema tab requires a dict schema.")
        return self._add_tab(TabSpec(tab_id, plugin_id, title, "schema", icon, order, api_prefix, schema, "", {}))

    def register_iframe_tab(self, plugin_id: str, tab_id: str, title: str, iframe_url: str, *, icon: str = "window", order: int = 210, api_prefix: str = "", static_mounts: dict[str, str] | None = None) -> TabSpec:
        if not iframe_url:
            raise ValueError("Iframe tab requires a non-empty iframe_url.")
        return self._add_tab(TabSpec(tab_id, plugin_id, title, "iframe", icon, order, api_prefix, None, iframe_url, dict(static_mounts or {})))

    def register_static_mount(self, plugin_id: str, mount_name: str, directory: str | Path) -> str:
        clean = mount_name.strip().strip("/")
        self._mounts[(plugin_id, clean)] = str(Path(directory))
        return self._resolve_mount_url(plugin_id, clean)

    def remove_plugin(self, plugin_id: str) -> None:
        self._caps.pop(plugin_id, None)
        self._routes = {k: v for k, v in self._routes.items() if v.plugin_id != plugin_id}
        self._tabs = {k: v for k, v in self._tabs.items() if v.plugin_id != plugin_id}
        self._mounts = {k: v for k, v in self._mounts.items() if k[0] != plugin_id}

    def list_routes(self) -> list[ApiRoute]:
        return list(self._routes.values())

    def list_static_mounts(self) -> dict[str, str]:
        return {self._resolve_mount_url(pid, name): directory for (pid, name), directory in self._mounts.items()}

    def resolve_route(self, method: str, path: str) -> ApiRoute | None:
        return self._routes.get((method.upper(), "/" + path.lstrip("/")))

    async def dispatch(self, method: str, path: str, **kwargs: Any) -> Any:
        if (route := self.resolve_route(method, path)) is None:
            raise KeyError(f"Route not found: {method.upper()} {path}")
        res = route.handler(**kwargs)
        return await res if inspect.isawaitable(res) else res

    def _resolve_iframe_url(self, tab: TabSpec) -> str:
        url = tab.iframe_url
        if not url:
            return ""
        for (pid, name) in self._mounts:
            if pid != tab.plugin_id:
                continue
            default_prefix = f"/static/dynamics/{pid}/{name}"
            if url == default_prefix or url.startswith(default_prefix + "/"):
                return self._resolve_mount_url(pid, name) + url[len(default_prefix):]
        return url

    def capabilities_payload(self, slots: SlotRegistry) -> dict[str, Any]:
        tabs = sorted(self._tabs.values(), key=lambda t: (t.order, t.tab_id))
        caps = sorted(self._caps.values(), key=lambda c: (not c.official, c.plugin_id))
        return {
            "sdk_version": SDK_API_VERSION,
            "plugins": [
                {
                    "plugin_id": c.plugin_id, "version": c.version, "title": c.title or c.plugin_id,
                    "description": c.description, "official": c.official, "api_prefix": c.api_prefix,
                    "healthy": c.healthy, "slots_provided": slots.slots_for_plugin(c.plugin_id),
                }
                for c in caps
            ],
            "tabs": [
                {
                    "tab_id": t.tab_id, "plugin_id": t.plugin_id, "title": t.title, "kind": t.kind,
                    "icon": t.icon, "order": t.order, "api_prefix": t.api_prefix, "schema": t.schema,
                    "iframe_url": self._resolve_iframe_url(t),
                    "static_mounts": {
                        k: (self._resolve_mount_url(t.plugin_id, k) if (t.plugin_id, k) in self._mounts else v)
                        for k, v in t.static_mounts.items()
                    },
                }
                for t in tabs
            ],
            "static_mounts": self.list_static_mounts(),
        }
