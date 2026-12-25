"""Trusted extension declarations. A declaration never installs a host tool."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class ToolScope:
    umo: str
    sender_id: str
    group_id: str
    request: str


@dataclass(frozen=True)
class ToolCapability:
    name: str
    purpose: str
    keywords: tuple[str, ...]
    description: str = ""
    examples: tuple[str, ...] = ()
    access: Literal["read", "write"] = "read"
    egress: Literal["local", "external"] = "local"
    cost: Literal["low", "medium", "high"] = "low"
    available: Callable[[ToolScope], bool] | None = None
    authorize: Callable[[ToolScope, Mapping[str, Any] | None], bool] | None = None
    operations: tuple[str, ...] = ()
    resource_key: str = ""

    def __post_init__(self):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.name) or not self.purpose.strip():
            raise ValueError("Invalid tool identity")
        if self.access not in ("read", "write") or self.egress not in ("local", "external"):
            raise ValueError("Invalid tool policy")
        if self.cost not in ("low", "medium", "high"):
            raise ValueError("Invalid cost")
        for key in ("keywords", "examples", "operations"):
            values = getattr(self, key)
            if not isinstance(values, (tuple, list)) or any(not isinstance(v, str) or len(v.strip()) < 2 for v in values):
                raise ValueError(f"Invalid {key}")
            object.__setattr__(self, key, tuple(v.strip() for v in values))
        if not self.keywords or (self.access == "write" and not self.operations):
            raise ValueError("Provide domain keywords and explicit write operations")


class ToolCapabilities:
    def __init__(self):
        self._items: dict[str, tuple[str, ToolCapability]] = {}

    def register(self, owner: str, spec: ToolCapability) -> Callable[[], None]:
        if spec.name in self._items:
            raise ValueError("Tool already declared")
        entry = (owner, spec)
        self._items[spec.name] = entry

        def unregister():
            if self._items.get(spec.name) is entry:
                del self._items[spec.name]

        return unregister

    def remove_plugin(self, owner: str):
        for key, (plugin, _) in list(self._items.items()):
            if plugin == owner:
                del self._items[key]

    def snapshot(self):
        return dict(self._items)
