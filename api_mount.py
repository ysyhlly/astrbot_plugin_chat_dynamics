"""AstrBot exact-match web API route mounting helpers for CoreWebHost."""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .sdk import ApiRoute
from .services.release_info import SERIES, runtime_build

if TYPE_CHECKING:
    from .api import CoreWebHost

logger = logging.getLogger("chat_dynamics.api")
ASTRBOT_PLUGIN_NAME = "astrbot_plugin_chat_dynamics"


def astrbot_route_for(api_path: str) -> str:
    """Map SDK path ``/api/dynamics/...`` -> exact AstrBot route ``/astrbot_plugin_chat_dynamics/dynamics/...``."""
    clean = "/" + (api_path or "").strip().lstrip("/")
    suffix = clean.removeprefix("/api") if clean.startswith("/api/") else clean
    return f"/{ASTRBOT_PLUGIN_NAME}{suffix}"


def astrbot_plugin_page_url(plugin_id: str, mount_name: str) -> str:
    """Emit a neutral AstrBot Plugin Page descriptor URI resolved at runtime by the SPA."""
    pkg = plugin_id if plugin_id.startswith("astrbot_plugin_") else f"astrbot_plugin_{plugin_id}"
    return f"plugin-page://{pkg}/{mount_name.strip().strip('/')}"


def extract_request_query(req: Any) -> dict[str, Any]:
    """Read query parameters from AstrBot's PluginRequest (``request.query``) or fallback ``request.args``."""
    q = getattr(req, "query", None)
    if q is None:
        q = getattr(req, "args", None)
    if q is None:
        return {}
    if isinstance(q, dict):
        return dict(q)
    items_fn = getattr(q, "items", None)
    if callable(items_fn):
        try:
            return dict(items_fn())
        except Exception:
            return {}
    return {}


def safe_resolve_file(root: Path, rel_path: str) -> Path | None:
    """Resolve ``rel_path`` strictly inside ``root``; reject traversal or non-files."""
    try:
        base = root.resolve()
        cleaned = (rel_path or "").lstrip("/\\")
        target = (base / cleaned).resolve()
        target.relative_to(base)
    except (OSError, ValueError):
        return None
    return target if target.is_file() else None


def wrap_json(status: int, data: dict[str, Any]) -> Any:
    try:
        from astrbot.api.web import json_response

        return json_response(data, status_code=status)
    except ImportError:
        return status, data


def mount_core_routes_on_astrbot(host: CoreWebHost, context: Any) -> bool:
    """Mount exact-match routes on AstrBot's ``/api/plug/<plugin_name>/...`` router."""
    register_web_api = getattr(context, "register_web_api", None)
    if not callable(register_web_api):
        return False

    host.unmount()
    host.hub.panel.set_static_url_builder(astrbot_plugin_page_url)

    def _mount_route(route: ApiRoute) -> None:
        # A companion can reload on the same URL. The original handler already
        # looks up the current route, but its cached build fingerprint is stale.
        if route.plugin_id in SERIES:
            runtime_build.cache_clear()
        exact_route = astrbot_route_for(route.path)
        key = (exact_route, route.method)
        if key in host._mounted_astrbot_keys:
            return
        r_method, r_path = route.method, route.path

        async def _view_handler(
            *, body: dict[str, Any] | None = None, query: dict[str, Any] | None = None
        ) -> Any:
            req_query, req_body = query, body
            if req_query is None and req_body is None:
                try:
                    from astrbot.api.web import request

                    req_query = extract_request_query(request)
                    if r_method in {"POST", "PUT", "PATCH"}:
                        raw_bytes: bytes | str | None = None
                        data_fn = getattr(request, "get_data", None) or getattr(request, "body", None)
                        if callable(data_fn):
                            try:
                                d = data_fn()
                                raw_bytes = await d if inspect.isawaitable(d) else d
                            except Exception:
                                raw_bytes = None
                        elif hasattr(request, "data"):
                            raw_bytes = getattr(request, "data", None)
                        is_empty = isinstance(raw_bytes, (bytes, bytearray, str)) and not str(
                            raw_bytes.decode("utf-8", errors="ignore") if isinstance(raw_bytes, (bytes, bytearray)) else raw_bytes
                        ).strip()
                        if is_empty:
                            req_body = {}
                        elif callable(loader := getattr(request, "get_json", None) or getattr(request, "json", None)):
                            try:
                                raw = loader()
                                raw = await raw if inspect.isawaitable(raw) else raw
                            except Exception:
                                return wrap_json(400, {"error": "请求体不是合法的 JSON 格式。"})
                            if raw is None:
                                if raw_bytes is not None:
                                    return wrap_json(400, {"error": "请求体不是合法的 JSON 格式。"})
                                req_body = {}
                            elif not isinstance(raw, dict):
                                return wrap_json(400, {"error": "请求体必须是 JSON 对象。"})
                            else:
                                req_body = raw
                except ImportError:
                    pass
            status, data = await host.dispatch_http(r_method, r_path, body=req_body, query=req_query)
            return wrap_json(status, data)

        try:
            register_web_api(exact_route, _view_handler, [r_method], route.summary or r_path)
            host._mounted_astrbot_keys.add(key)
        except Exception as exc:
            logger.warning("Failed to mount AstrBot exact route '%s' [%s]: %s", exact_route, r_method, exc)

    host._unsub_route_listener = host.hub.panel.add_route_listener(_mount_route)
    return True
