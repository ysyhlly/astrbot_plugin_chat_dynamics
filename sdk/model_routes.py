"""Live model routing owned by Core. Companions keep their local configuration on disk."""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

# This is the complete write surface. URLs, tokens, host policy and other settings
# are never passed to the registry, even when the plugin stores them in the same dict.
MODEL_FIELDS = {
    "dynamics_memory": (
        "provider_settings_llm_provider_id", "provider_settings_background_llm_provider_id",
        "learning_analysis_provider", "feedback_eval_provider_id", "chronicle_llm_provider_id",
        "embedding_provider_id", "rerank_provider_id",
    ),
    "dynamics_world": ("narrative_provider_id", "analysis_provider", "review_provider"),
    "visual_media": ("vision_provider_id", "character_check_provider", "embedding_provider_id"),
}


class ModelBinding:
    """One extension's native selection and the currently published overrides."""

    def __init__(self, handle, read, activate, indexed=None):
        self._indexed = indexed
        self.handle = handle
        self.keys = MODEL_FIELDS[handle.plugin_id]
        self._read, self._activate = read, activate
        self.overrides: dict[str, str] = {}
        self._saved: dict[str, str] = {}

    def native(self):
        current = self._read()
        return {key: self._saved.get(key, str(current.get(key) or "").strip()) for key in self.keys}

    def options(self):
        return {"allow_same_provider_for_review": self._read().get("allow_same_provider_for_review") is True,
                "indexed": bool(self._indexed and self._indexed())}

    def apply(self, values):
        old = self.overrides
        if old == values:
            return
        native = self.native()
        patch = {key: values.get(key, native[key]) for key in set(old) | set(values)}
        previous = {key: old.get(key, native[key]) for key in patch}
        try:
            self._activate(patch)
            current = self._read()
            if any(current.get(k) != v for k, v in patch.items()):
                raise ValueError("模型未能应用到当前模块。")
        except Exception:
            self._activate(previous)
            raise
        self._saved = {key: native[key] for key in values}
        self.overrides = dict(values)

    def protect(self, patch, *, reset_keys=()):
        """Do not let legacy editor saves silently detach a managed task."""
        if self.overrides.keys() & set(reset_keys):
            raise ValueError("此分组有统一管理的模型，请先在模型中心解除接管。")
        clean = dict(patch)
        for k, v in self.overrides.items():
            if k in clean and clean[k] != v or clean.get(k + "__clear"):
                raise ValueError("该模型由模型中心管理，请在模型中心修改或解除接管。")
            clean.pop(k, None)
            clean.pop(k + "__clear", None)
        return clean

    def effective(self, config):
        return {**config, **self.overrides}


class ModelRoutes:
    """Synchronous publication on the host event loop. No I/O in subscriber callbacks."""

    def __init__(self):
        self.owner = None
        self.layers: dict[str, dict[str, str]] = {}
        self.members: dict[str, ModelBinding] = {}
        self.generation = 0

    def bind(self, handle, read, activate, indexed=None) -> ModelBinding:
        if handle.disposed or handle.plugin_id not in MODEL_FIELDS:
            raise ValueError("Invalid model binding")
        pid = handle.plugin_id
        layer = ModelBinding(handle, read, activate, indexed)
        layer.apply(self.layers.get(pid, {}))
        self.members[pid] = layer
        self.generation += 1
        return layer

    def publish(self, owner, layers: dict[str, dict[str, str]]) -> None:
        if owner.plugin_id != "chat_dynamics" or owner.disposed:
            raise ValueError("Only the loaded Core can publish model routes")
        if not isinstance(layers, dict) or any(
            pid not in MODEL_FIELDS or not isinstance(values, dict)
            or not set(values).issubset(MODEL_FIELDS[pid])
            or any(not isinstance(v, str) or not v or len(v) > 256 or not v.isprintable() or "://" in v for v in values.values())
            for pid, values in layers.items()
        ):
            raise ValueError("模型配置包含无效的任务或服务。")
        changed: list[tuple[ModelBinding, Any]] = []
        try:
            for pid, layer in self.members.items():
                values = layers.get(pid, {})
                if layer.overrides != values:
                    changed.append((layer, layer.overrides))
                    layer.apply(values)
        except Exception:
            for layer, previous in reversed(changed):
                layer.apply(previous)
            raise
        self.owner = owner
        self.layers = {k: dict(v) for k, v in layers.items() if v}
        self.generation += 1

    def remove(self, handle):
        member = self.members.get(handle.plugin_id)
        if member and member.handle is handle:
            del self.members[handle.plugin_id]
            self.generation += 1
        if self.owner is handle:
            for layer in self.members.values():
                try:
                    layer.apply({})
                except Exception:
                    log.error("Failed to restore native models for %s", layer.handle.plugin_id)
            self.layers, self.owner = {}, None
            self.generation += 1
