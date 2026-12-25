"""Data-driven grouped configuration schema engine for Dynamics v2 plugins."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SECRET_MASK = "••••••••"


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        if (low := value.strip().lower()) in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return bool(default)


def _coerce_number(value: Any, item: Mapping[str, Any], *, as_int: bool) -> int | float:
    default = item.get("default", 0 if as_int else 0.0)
    try:
        num = float(default) if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        num = float(default)
    if not math.isfinite(num):
        num = float(default)
    if (lo := item.get("min")) is not None:
        num = max(float(lo), num)
    if (hi := item.get("max")) is not None:
        num = min(float(hi), num)
    return int(round(num)) if as_int else num


def _coerce_list(value: Any, default: Any) -> list[Any]:
    if isinstance(value, (list, tuple, set)):
        return list(value)
    if isinstance(value, str):
        return [p for chunk in value.replace("，", ",").splitlines() for p in (x.strip() for x in chunk.split(",")) if p]
    return copy.deepcopy(default) if isinstance(default, list) else []


def _coerce_value(value: Any, item: Mapping[str, Any]) -> Any:
    kind = str(item.get("type") or "string").lower()
    default = item.get("default")
    if value is None:
        return copy.deepcopy(default)
    if kind in {"bool", "boolean"}:
        return _coerce_bool(value, bool(default))
    if kind in {"int", "integer"}:
        return _coerce_number(value, item, as_int=True)
    if kind in {"float", "number"}:
        return _coerce_number(value, item, as_int=False)
    if kind in {"list", "array"}:
        return _coerce_list(value, default)
    if kind in {"object", "dict", "json"}:
        if isinstance(value, dict):
            return copy.deepcopy(value)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return copy.deepcopy(default) if isinstance(default, dict) else {}

    # string / text / select
    text = str(value)
    options = item.get("options")
    if isinstance(options, list) and options:
        valid = [str(opt) for opt in options]
        if text not in valid:
            return str(default) if default is not None else valid[0]
    return text


class ConfigSchemaManager:
    """Loads a plugin's grouped ``config_schema.json`` and handles normalization, secrets, diffs, and resets."""

    def __init__(self, schema: Mapping[str, Any]) -> None:
        if not isinstance(schema, Mapping) or not isinstance(schema.get("groups"), list):
            raise ValueError("Config schema must be a mapping containing a 'groups' list.")
        self.version: str = str(schema.get("version") or "2.0")
        self._groups: list[dict[str, Any]] = []
        self._items: dict[str, dict[str, Any]] = {}
        self._group_keys: dict[str, list[str]] = {}
        self._secret_keys: set[str] = set()

        for raw_group in schema["groups"]:
            if not isinstance(raw_group, Mapping):
                continue
            gid = str(raw_group.get("id") or "").strip()
            if not gid:
                raise ValueError("Each config schema group must have a non-empty 'id'.")
            clean_items: list[dict[str, Any]] = []
            keys_in_group: list[str] = []
            for raw_item in raw_group.get("items") or ():
                if not isinstance(raw_item, Mapping):
                    continue
                key = str(raw_item.get("key") or "").strip()
                if not key:
                    raise ValueError(f"Config item in group '{gid}' missing 'key'.")
                if key in self._items:
                    raise ValueError(f"Duplicate config key '{key}' in schema.")
                item = copy.deepcopy(dict(raw_item))
                item["key"] = key
                item.setdefault("type", "string")
                item.setdefault("tier", "advanced")
                item["secret"] = bool(item.get("secret", False))
                self._items[key] = item
                clean_items.append(item)
                keys_in_group.append(key)
                if item["secret"]:
                    self._secret_keys.add(key)
            self._group_keys[gid] = keys_in_group
            self._groups.append({
                "id": gid, "title": str(raw_group.get("title") or gid),
                "description": str(raw_group.get("description") or ""),
                "icon": str(raw_group.get("icon") or "sliders"), "items": clean_items,
            })

    @classmethod
    def from_file(cls, path: str | Path) -> ConfigSchemaManager:
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))

    @property
    def groups(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._groups)

    @property
    def items_by_key(self) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(self._items)

    @property
    def total_keys(self) -> int:
        return len(self._items)

    @property
    def secret_keys(self) -> frozenset[str]:
        return frozenset(self._secret_keys)

    def defaults(self) -> dict[str, Any]:
        return {key: copy.deepcopy(item.get("default")) for key, item in self._items.items()}

    def normalize(
        self,
        raw: Mapping[str, Any] | None,
        *,
        existing: Mapping[str, Any] | None = None,
        mask_secrets: bool = False,
        allow_empty_secrets: bool = False,
    ) -> dict[str, Any]:
        """Coerce types, clamp ranges, validate options, strip unknown keys, and protect secrets."""
        base = self.defaults()
        if existing:
            for key, item in self._items.items():
                if key in existing:
                    base[key] = _coerce_value(existing[key], item)
        src, out = raw or {}, {}
        for key, item in self._items.items():
            if item["secret"]:
                if _coerce_bool(src.get(f"{key}__clear"), False):
                    val = ""
                elif key not in src:
                    val = base[key]
                else:
                    inc = "" if src[key] is None else str(src[key])
                    is_mask = bool(inc) and (inc == SECRET_MASK or set(inc) <= {"•", "*"})
                    if is_mask:
                        val = base[key]
                    elif not inc:
                        val = "" if allow_empty_secrets else base[key]
                    else:
                        val = _coerce_value(src[key], item)
            elif key not in src:
                val = base[key]
            else:
                val = _coerce_value(src[key], item)
            out[key] = (SECRET_MASK if str(val or "") else "") if (mask_secrets and item["secret"]) else val
        return out

    def diff_from_base(self, current: Mapping[str, Any], base: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return only schema keys whose normalized values differ from ``base`` (or defaults)."""
        norm = self.normalize(current, allow_empty_secrets=True)
        ref = self.normalize(base, allow_empty_secrets=True) if base is not None else self.defaults()
        return {key: norm[key] for key in self._items if norm[key] != ref[key]}

    def merge_patch(self, current: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
        """Apply a partial config update onto ``current`` while preserving untouched secrets."""
        return self.normalize({**current, **patch}, existing=current)

    def diff_from_defaults(self, current: Mapping[str, Any]) -> list[str]:
        """Return schema keys whose normalized values differ from their defaults."""
        norm = self.normalize(current)
        defs = self.defaults()
        return [key for key in self._items if norm[key] != defs[key]]

    def reset_group(self, current: Mapping[str, Any], group_id: str | None = None) -> dict[str, Any]:
        """Reset one group (by ``group_id``) or all groups (when ``None``/empty) back to defaults."""
        if not group_id:
            return self.defaults()
        if group_id not in self._group_keys:
            raise KeyError(f"Unknown config group '{group_id}'.")
        norm = self.normalize(current)
        defs = self.defaults()
        for key in self._group_keys[group_id]:
            norm[key] = defs[key]
        return norm

    def to_api_payload(self, current: Mapping[str, Any]) -> dict[str, Any]:
        """Build the unified Console API payload with masked secrets and ``<key>_set`` flags."""
        norm = self.normalize(current)
        masked = self.normalize(norm, mask_secrets=True)
        for skey in self._secret_keys:
            masked[f"{skey}_set"] = bool(str(norm.get(skey) or ""))
        return {
            "version": self.version,
            "config": masked,
            "defaults": self.defaults(),
            "groups": copy.deepcopy(self._groups),
            "modified_keys": self.diff_from_defaults(norm),
            "total_keys": len(self._items),
        }
