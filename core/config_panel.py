"""ConfigPanel operations composed around the plugin runtime host."""
from __future__ import annotations

from typing import Any
import inspect
import json
import math
import re
from astrbot.api import logger
from astrbot.core.provider.provider import DecisionProvider
from astrbot.core.provider.register import provider_cls_map
from .config import PIPELINE_FILTER, RuntimeConfig, parse_runtime_config
from .prompt_policy import MAX_PROMPT_CHARS, PROMPT_DEFAULTS, resolve_prompt_default
from .systemone.native import is_decision_provider

_PRESETS = {
    "observe": {
        "shadow_mode": True,
        "presence_knob": "sensible",
        "reply_probability_threshold": 70.0,
        "debounce_base_cooldown": 0.25,
        "debounce_extended_cooldown": 1.0,
        "debounce_max_cap": 4.0,
        "deep_cooling_minutes": 15.0,
    },
    "quiet": {
        "pipeline_mode": PIPELINE_FILTER,
        "shadow_mode": False,
        "presence_knob": "ghost",
        "reply_probability_threshold": 80.0,
        "debounce_base_cooldown": 0.25,
        "debounce_extended_cooldown": 1.2,
        "debounce_max_cap": 5.0,
        "deep_cooling_minutes": 20.0,
    },
    "sensible": {
        "pipeline_mode": PIPELINE_FILTER,
        "shadow_mode": False,
        "presence_knob": "sensible",
        "reply_probability_threshold": 70.0,
        "debounce_base_cooldown": 0.25,
        "debounce_extended_cooldown": 1.0,
        "debounce_max_cap": 4.0,
        "deep_cooling_minutes": 15.0,
    },
    "lively": {
        "pipeline_mode": PIPELINE_FILTER,
        "shadow_mode": False,
        "presence_knob": "lively",
        "reply_probability_threshold": 55.0,
        "debounce_base_cooldown": 0.15,
        "debounce_extended_cooldown": 0.75,
        "debounce_max_cap": 3.0,
        "deep_cooling_minutes": 10.0,
    },
}

_PRESET_ALIASES: dict[str, str] = {
    "balanced": "sensible",
    "active": "lively",
}

_PRESET_META: dict[str, dict[str, str]] = {
    "observe": {"label": "先观察试跑", "badge": "只看不发", "desc": "开启观察模式，只记录判断结果、不实际发送回复。"},
    "quiet": {"label": "安静克制", "badge": "少插话", "desc": "平时多旁听少打扰，点名或高把握时再接话，冷却间隔更长。"},
    "sensible": {"label": "懂事自然", "badge": "推荐", "desc": "读懂场合再接话，兼顾自然互动与社交分寸。"},
    "lively": {"label": "活跃爱聊", "badge": "更主动", "desc": "更积极参与群聊与接梗，防抖聚合更灵敏，冷却时间更短。"},
}


def _effective_int(cfg: Any, key: str, default: int) -> int:
    val = getattr(cfg, key, None)
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class ConfigPanel:
    def __init__(self, host: Any) -> None:
        self.host = host

    def preset_catalog(self) -> dict[str, Any]:
        effective = self.get_effective_config()
        current = {}
        for name, values in _PRESETS.items():
            meta = _PRESET_META.get(name, {})
            changes = {
                key: value
                for key, value in values.items()
                if self.host.config.get(key) != value
            }
            diff = [
                {
                    "key": key,
                    "before": effective.get(key, self.host.config.get(key)),
                    "after": value,
                }
                for key, value in values.items()
                if effective.get(key, self.host.config.get(key)) != value
            ]
            current[name] = {
                "label": meta.get("label", name),
                "badge": meta.get("badge", ""),
                "desc": meta.get("desc", ""),
                "values": dict(values),
                "changes": changes,
                "diff": diff,
            }
        return {
            "presets": current,
            "current": {
                "shadow_mode": self.host.shadow_mode,
                "pipeline_mode": self.host.pipeline_mode,
                "presence_knob": effective.get("presence_knob", "sensible"),
                "reply_probability_threshold": effective.get("reply_probability_threshold", 70.0),
            },
        }


    async def apply_preset(self, name: str) -> dict[str, Any]:
        async with self.host._config_lock:
            return await self._apply_preset_locked(name)


    def _config_schema(self) -> dict[str, Any]:
        try:
            from pathlib import Path as _Path
            path = _Path(__file__).resolve().parents[1] / "_conf_schema.json"
            loaded = json.loads(path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}


    def _config_stored_values(self) -> dict[str, Any]:
        raw = self.host._coerce_config(getattr(self.host, "config", {}) or {})
        schema = self._config_schema()
        values: dict[str, Any] = {}
        for key in schema:
            try:
                values[key] = raw.get(key)
            except Exception:
                values[key] = None
        return values


    def get_effective_config(self, *, runtime_config: RuntimeConfig | None = None) -> dict[str, Any]:
        cfg = runtime_config if runtime_config is not None else getattr(self.host, "_runtime_config", None)
        if cfg is None:
            cfg, _ = parse_runtime_config(self.host._coerce_config(getattr(self.host, "config", {}) or {}))
        return {
            "peer_bot_ids": list(cfg.peer_bot_ids),
            "show_advanced_options": cfg.show_advanced_options,
            "peer_bot_max_rounds": cfg.peer_bot_max_rounds,
            "peer_bot_reset_seconds": cfg.peer_bot_reset_seconds,
            "enable": bool(getattr(cfg, "enabled", True)),
            "autonomous_blocking_required": bool(getattr(cfg, "autonomous_blocking_required", False)),
            "conversation_router_enabled": getattr(cfg, "conversation_router_enabled", True),
            "routing_neural_timeout": getattr(cfg, "routing_neural_timeout", 0.5),
            "topic_reranker_enabled": cfg.topic_reranker_enabled,
            "rule_topic_routing_enabled": cfg.rule_topic_routing_enabled,
            "discussion_judgment_mode": cfg.discussion_judgment_mode,
            "discussion_llm_provider": cfg.discussion_llm_provider,
            "discussion_llm_timeout": cfg.discussion_llm_timeout,
            "discussion_reranker_provider": cfg.discussion_reranker_provider,
            "discussion_rerank_threshold": cfg.discussion_rerank_threshold,
            "discussion_rerank_margin": cfg.discussion_rerank_margin,
            "topic_reranker_provider": cfg.topic_reranker_provider,
            "topic_reranker_timeout": cfg.topic_reranker_timeout,
            "topic_title_timeout": cfg.topic_title_timeout,
            "topic_batch_interval": cfg.topic_batch_interval,
            "replay_show_topic_titles": cfg.replay_show_topic_titles,
            "decision_provider": getattr(cfg, "decision_provider_id", ""),
            "participation_backend": cfg.decision_backend,
            "decision_llm_provider": cfg.decision_llm_provider,
            "decision_llm_timeout": cfg.decision_llm_timeout,
            "decision_prompt": cfg.decision_prompt,
            "reply_prompt": cfg.reply_prompt,
            "reply_first_sentence_enabled": cfg.reply_first_sentence_enabled,
            "reply_probability_threshold": getattr(cfg, "reply_probability_threshold", 70.0),
            "context_completion_enabled": cfg.context_completion_enabled,
            "quote_reply_threshold": getattr(cfg, "quote_reply_threshold", 35.0),
            "name_reply_threshold": getattr(cfg, "name_reply_threshold", 70.0),
            "decision_timeout": getattr(cfg, "decision_timeout", 8.0),
            "jev_timeout": getattr(cfg, "jev_timeout", 6.0),
            "jev_min_confidence": getattr(cfg, "jev_min_confidence", 0.6),
            "reply_timeout": cfg.reply_timeout,
            "tool_agent_timeout": cfg.tool_agent_timeout,
            "topic_commit_threshold": cfg.topic_commit_threshold,
            "topic_ambiguity_threshold": cfg.topic_ambiguity_threshold,
            "topic_margin_threshold": cfg.topic_margin_threshold,
            "topic_join_threshold": cfg.topic_join_threshold,
            "topic_window_seconds": cfg.topic_window_seconds,
            "replay_message_limit": cfg.replay_message_limit,
            "pipeline_mode": getattr(cfg, "pipeline_mode", PIPELINE_FILTER),
            "takeover_all": bool(getattr(cfg, "takeover_all", False)),
            "takeover_groups": sorted(getattr(cfg, "takeover_groups", ()) or ()),
            "exclude_groups": sorted(getattr(cfg, "exclude_groups", ()) or ()),
            "reply_provider": getattr(cfg, "reply_provider_id", ""),
            "vibe_provider": getattr(cfg, "vibe_provider_id", ""),
            "parent_window_seconds": getattr(cfg, "parent_window_seconds", 180.0),
            "parent_accept_threshold": getattr(cfg, "parent_accept_threshold", 0.72),
            "bot_names": list(getattr(cfg, "bot_names", ()) or ()),
            "command_prefix": getattr(cfg, "command_prefix", "/"),
            "debounce_base_cooldown": getattr(cfg, "debounce_base_cooldown", 0.25),
            "debounce_extended_cooldown": getattr(cfg, "debounce_extended_cooldown", 1.0),
            "debounce_max_cap": getattr(cfg, "debounce_max_cap", 4.0),
            "pending_input_timeout": cfg.pending_input_timeout,
            "pending_input_soft_timeout": float(getattr(cfg, "pending_input_soft_timeout", 12.0)),
            "slow_turn_ack_enabled": bool(getattr(cfg, "slow_turn_ack_enabled", True)),
            "slow_turn_ack_seconds": float(getattr(cfg, "slow_turn_ack_seconds", 8.0)),
            "strong_addressivity_threshold": getattr(cfg, "strong_addressivity_threshold", 0.7),
            "safe_hover_threshold": getattr(cfg, "safe_hover_threshold", 0.4),
            "deep_cooling_minutes": getattr(cfg, "deep_cooling_minutes", 15.0),
            "chars_per_second": getattr(cfg, "chars_per_second", 25.0),
            "base_thinking_delay": getattr(cfg, "base_thinking_delay", 0.0),
            "max_fragments": getattr(cfg, "max_fragments", 10),
            "max_fragment_chars": getattr(cfg, "max_fragment_chars", 120),
            "inter_burst_interval": getattr(cfg, "inter_burst_interval", 1.2),
            "strip_markdown_in_banter": bool(getattr(cfg, "strip_markdown_in_banter", True)),
            "shadow_mode": bool(getattr(cfg, "shadow_mode", False)),
            "console_show_message_content": bool(getattr(cfg, "console_show_message_content", False)),
            "telemetrics_window_seconds": getattr(cfg, "telemetrics_window_seconds", 60.0),
            "fast_banter_enter_mpm": getattr(cfg, "fast_banter_enter_mpm", 12.0),
            "chill_fade_enter_mpm": getattr(cfg, "chill_fade_enter_mpm", 3.0),
            "neural_embedding_enabled": bool(getattr(cfg, "neural_embedding_enabled", False)),
            "embedding_provider": getattr(cfg, "embedding_provider", ""),
            "neural_link_threshold": getattr(cfg, "neural_link_threshold", 0.78),
            "embedding_cache_size": getattr(cfg, "embedding_cache_size", 512),
            "embedding_cache_ttl_seconds": getattr(cfg, "embedding_cache_ttl_seconds", 1800),
            "presence_knob": getattr(cfg, "presence_knob", "sensible"),
            "narrative_enabled": getattr(cfg, "narrative_enabled", False),
            "narrative_all_groups": getattr(cfg, "narrative_all_groups", False),
            "narrative_private_chat_enabled": getattr(cfg, "narrative_private_chat_enabled", False),
            "narrative_sessions": sorted(getattr(cfg, "narrative_sessions", ())),
            "narrative_outreach_enabled": getattr(cfg, "narrative_outreach_enabled", False),
            "narrative_outreach_sessions": sorted(getattr(cfg, "narrative_outreach_sessions", ())),
            "narrative_context_retention_days": getattr(cfg, "narrative_context_retention_days", 7),
            "narrative_archive_retention_days": getattr(cfg, "narrative_archive_retention_days", 30),
            "narrative_dead_letter_ttl_days": getattr(cfg, "narrative_dead_letter_ttl_days", 7),
            "narrative_rpc_timeout_seconds": _effective_int(cfg, "narrative_rpc_timeout_seconds", 5),
            "narrative_evidence_timeout_seconds": _effective_int(cfg, "narrative_evidence_timeout_seconds", 10),
            "social_manners_enabled": bool(getattr(cfg, "social_manners_enabled", True)),
            "relay_baton_enabled": bool(getattr(cfg, "relay_baton_enabled", True)),
            "private_chat_enabled": bool(getattr(cfg, "private_chat_enabled", False)),
            "private_field_enabled": bool(getattr(cfg, "private_field_enabled", True)),
            "hyped_quota_enabled": bool(getattr(cfg, "hyped_quota_enabled", True)),
            "media_image_gate_enabled": bool(getattr(cfg, "media_image_gate_enabled", True)),
            "media_voice_gate_enabled": bool(getattr(cfg, "media_voice_gate_enabled", True)),
            "media_understand_reply_enabled": bool(getattr(cfg, "media_understand_reply_enabled", False)),
            "media_privacy_strict": bool(getattr(cfg, "media_privacy_strict", True)),
            "deciding_detect_enabled": bool(getattr(cfg, "deciding_detect_enabled", True)),
            "gap_fill_proactive_enabled": bool(getattr(cfg, "gap_fill_proactive_enabled", True)),
            "cold_memory_nudge_enabled": bool(getattr(cfg, "cold_memory_nudge_enabled", True)),
            "newcomer_caution_enabled": bool(getattr(cfg, "newcomer_caution_enabled", True)),
            "pace_align_enabled": bool(getattr(cfg, "pace_align_enabled", True)),
            "proactive_quota_enabled": bool(getattr(cfg, "proactive_quota_enabled", True)),
            "proactive_quota_per_hour": _effective_int(cfg, "proactive_quota_per_hour", 2),
            "proactive_quota_per_topic": _effective_int(cfg, "proactive_quota_per_topic", 1),
            "rhythm_timezone": str(getattr(cfg, "rhythm_timezone", "") or ""),
            "daily_rhythm_enabled": bool(getattr(cfg, "daily_rhythm_enabled", True)),
            "rhythm_morning_hi_enabled": bool(getattr(cfg, "rhythm_morning_hi_enabled", True)),
            "rhythm_day_share_slots": _effective_int(cfg, "rhythm_day_share_slots", 1),
            "rhythm_goodnight_text_quota": int(getattr(cfg, "rhythm_goodnight_text_quota", 1) or 1),
            "rhythm_sleep_after_winddown": bool(getattr(cfg, "rhythm_sleep_after_winddown", True)),
            "rhythm_allow_self_sleep": bool(getattr(cfg, "rhythm_allow_self_sleep", True)),
            "rhythm_allow_wake": bool(getattr(cfg, "rhythm_allow_wake", True)),
            "rhythm_insomnia_enabled": bool(getattr(cfg, "rhythm_insomnia_enabled", False)),
            "rhythm_force_sleep": bool(getattr(cfg, "rhythm_force_sleep", False)),
            "rhythm_skip_morning_hi_tonight": bool(getattr(cfg, "rhythm_skip_morning_hi_tonight", False)),
            "natural_reply_rhythm_enabled": bool(getattr(cfg, "natural_reply_rhythm_enabled", False)),
            "rhythm_catchup_enabled": bool(getattr(cfg, "rhythm_catchup_enabled", True)),
            "rhythm_afterthought_enabled": bool(getattr(cfg, "rhythm_afterthought_enabled", True)),
            "rhythm_micro_pacing_enabled": bool(getattr(cfg, "rhythm_micro_pacing_enabled", True)),
            "rhythm_lookback_minutes": _effective_int(cfg, "rhythm_lookback_minutes", 30),
            "rhythm_direct_lookback_minutes": _effective_int(cfg, "rhythm_direct_lookback_minutes", 120),
            "rhythm_distract_min_seconds": float(getattr(cfg, "rhythm_distract_min_seconds", 60.0)),
            "rhythm_distract_max_seconds": float(getattr(cfg, "rhythm_distract_max_seconds", 300.0)),
            "rhythm_distract_probability": float(getattr(cfg, "rhythm_distract_probability", 0.30)),
            "rhythm_catchup_max_items": _effective_int(cfg, "rhythm_catchup_max_items", 2),
            "rhythm_afterthought_min_seconds": float(getattr(cfg, "rhythm_afterthought_min_seconds", 60.0)),
            "rhythm_afterthought_max_seconds": float(getattr(cfg, "rhythm_afterthought_max_seconds", 240.0)),
            "rhythm_afterthought_cooldown_seconds": float(getattr(cfg, "rhythm_afterthought_cooldown_seconds", 1500.0)),
            "rhythm_afterthought_probability": float(getattr(cfg, "rhythm_afterthought_probability", 0.25)),
            "mood_memory_enabled": bool(getattr(cfg, "mood_memory_enabled", False)),
            "slang_trial_enabled": bool(getattr(cfg, "slang_trial_enabled", False)),
            "group_memory_enabled": bool(getattr(cfg, "group_memory_enabled", True)),
            "selflearning_integration": bool(getattr(cfg, "selflearning_integration", True)),
            "selflearning_hub_url": cfg.selflearning_hub_url,
            "selflearning_hub_key_env": cfg.selflearning_hub_key_env,
            "stream_safe_strip_tools": bool(getattr(cfg, "stream_safe_strip_tools", False)),
            "history_cache_high_rounds": _effective_int(cfg, "history_cache_high_rounds", 20),
            "history_cache_low_rounds": _effective_int(cfg, "history_cache_low_rounds", 10),
            "diversity_mode": str(getattr(cfg, "diversity_mode", "guarded_retry") or "guarded_retry"),
            "diversity_group_overrides": [
                f"{k}={v}" for k, v in (getattr(cfg, "diversity_group_overrides", ()) or ())
            ],
            "multi_candidate_judge_provider": str(getattr(cfg, "multi_candidate_judge_provider", "") or ""),
            "multi_candidate_count": _effective_int(cfg, "multi_candidate_count", 3),
            "force_refine_host_caption": bool(getattr(cfg, "force_refine_host_caption", False)),
            "isolate_volatile_system_tail": bool(getattr(cfg, "isolate_volatile_system_tail", True)),
            "light_analysis_provider": str(getattr(cfg, "light_analysis_provider", "") or ""),
            "vision_provider": str(getattr(cfg, "vision_provider", "") or ""),
            "rerank_provider": str(getattr(cfg, "rerank_provider", "") or ""),
            "private_shared_group_sources": list(getattr(cfg, "private_shared_group_sources", ()) or ()),
        }


    def get_config_panel(self, *, refresh: bool = True) -> dict[str, Any]:
        if refresh:
            self.host._sync_runtime_from_config()
        stored = self._config_stored_values()
        effective = self.get_effective_config()
        raw = self.host._coerce_config(getattr(self.host, "config", {}) or {})
        defaults = self.get_effective_config(runtime_config=parse_runtime_config({})[0])
        missing = object()
        mismatches = []
        for key, eff in effective.items():
            if key not in stored:
                continue
            value = raw.get(key, missing)
            if value is missing:
                value = defaults.get(key)
            elif key in {"takeover_groups", "exclude_groups"} and isinstance(value, (str, list, tuple, set, frozenset)):
                source = value.split(",") if isinstance(value, str) else value
                value = sorted({str(item).strip() for item in source if str(item).strip()})
            elif key == "diversity_group_overrides":
                from .reply_diversity import parse_group_overrides

                value = [f"{k}={v}" for k, v in parse_group_overrides(value)]
            elif key in PROMPT_DEFAULTS and isinstance(value, str):
                value = "" if key == "reply_prompt" and not value.strip() else resolve_prompt_default(key, value)
            if value != eff:
                mismatches.append(key)
        return {
            "schema": self._config_schema(),
            "stored": stored,
            "effective": effective,
            "mismatches": mismatches,
            "warnings": list(getattr(self.host, "_config_warnings_seen", set()) or []),
        }


    def _normalize_config_update_value(self, key: str, value: Any, field_schema: dict[str, Any]) -> Any:
        if key in PROMPT_DEFAULTS:
            if not isinstance(value, str):
                raise ValueError(f"{key}：提示词必须是文本")
            if len(value.strip()) > MAX_PROMPT_CHARS:
                raise ValueError(f"{key}：提示词最多 {MAX_PROMPT_CHARS} 字符")
            return value
        field_type = str((field_schema or {}).get("type") or "string")
        if field_type == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}:
                return value.strip().lower() in {"true", "1", "yes"}
            raise ValueError(f"{key} must be a boolean")
        if field_type == "int":
            if isinstance(value, bool) or value is None:
                raise ValueError(f"{key} must be an integer")
            if isinstance(value, str) and not value.strip():
                raise ValueError(f"{key} must be an integer")
            try:
                number = float(value) if not isinstance(value, int) else float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{key} must be an integer") from None
            if not math.isfinite(number) or abs(number - round(number)) > 1e-9:
                raise ValueError(f"{key} must be an integer")
            if key == "peer_bot_max_rounds" and not 1 <= number <= 100:
                raise ValueError("Bot 互聊轮数必须在 1–100 之间")
            return int(round(number))
        if field_type == "float":
            if isinstance(value, bool) or value is None:
                raise ValueError(f"{key} must be a number")
            if isinstance(value, str) and not value.strip():
                raise ValueError(f"{key} must be a number")
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{key} must be a number") from None
            if not math.isfinite(number):
                raise ValueError(f"{key} must be a finite number")
            if key in {"reply_probability_threshold", "quote_reply_threshold", "name_reply_threshold"} and not 0 <= number <= 100:
                raise ValueError(f"{field_schema.get('description', key)}必须在 0–100 之间")
            if key in {'discussion_rerank_threshold', 'discussion_rerank_margin'} and not 0 <= number <= 1:
                raise ValueError(f'{key} 必须在 0–1 之间')
            if key == "peer_bot_reset_seconds" and not 60 <= number <= 86400:
                raise ValueError("Bot 互聊重置间隔必须在 60–86400 秒之间")
            return number
        if field_type == "list":
            if value is None:
                return []
            if isinstance(value, list):
                return value
            if isinstance(value, str):
                return [part.strip() for part in re.split(r"[\n,]", value) if part.strip()]
            raise ValueError(f"{key} must be a list")
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)


    def _prepare_config_candidate(
        self, candidate: tuple[RuntimeConfig, tuple[str, ...]], updates: dict[str, Any],
    ) -> tuple[RuntimeConfig, tuple[str, ...]]:
        prepare = getattr(self.host, "_prepare_config_candidate", None)
        if callable(prepare):
            return prepare(candidate[0], explicit_persona=updates.get("decision_mode") == "persona_model"), candidate[1]
        self.host._validate_runtime_config(candidate[0])
        return candidate

    async def save_config_values(self, updates: dict[str, Any], *, baseline: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("config must be an object")
        if baseline is not None and not isinstance(baseline, dict):
            raise ValueError("baseline must be an object")
        schema = self._config_schema()
        unknown = sorted(set(updates) - set(schema))
        if unknown:
            raise ValueError("unknown fields: " + ", ".join(unknown))
        normalized: dict[str, Any] = {}
        for key, value in updates.items():
            field_schema = schema.get(key) if isinstance(schema.get(key), dict) else {}
            normalized[key] = self._normalize_config_update_value(key, value, field_schema)
        async with self.host._config_lock:
            if baseline is not None:
                conflicts = [key for key in normalized if key not in baseline or
                             self.host.config.get(key) != baseline[key]]
                if conflicts:
                    raise ValueError("配置冲突：这些字段已被其他页面修改，请重新读取后再保存：" + ", ".join(conflicts))
            missing = object()
            original = {key: self.host.config.get(key, missing) for key in normalized}
            self.host._config_save_in_progress = True
            try:
                for key, value in normalized.items():
                    try:
                        self.host.config[key] = value
                    except Exception as exc:
                        raise RuntimeError(f"failed to set {key}: {type(exc).__name__}") from exc
                candidate = parse_runtime_config(self.host.config)
                self._validate_model_selection(candidate[0], normalized)
                candidate = self._prepare_config_candidate(candidate, normalized)
                saver = getattr(self.host.config, "save_config", None)
                if not callable(saver):
                    saver = getattr(self.host, "save_config", None)
                if callable(saver):
                    result = saver()
                    if inspect.isawaitable(result):
                        result = await result
                    if result is False:
                        raise RuntimeError("save_config returned false")
            except BaseException:
                # Cancellation during an async save must restore live config too.
                for key, previous in original.items():
                    if self.host.config.get(key, missing) == previous:
                        continue
                    if previous is missing:
                        del self.host.config[key]
                    else:
                        self.host.config[key] = previous
                raise
            finally:
                self.host._config_save_in_progress = False
            self.host._sync_runtime_from_config(validated_config=candidate)
            from .series_hub import invalidate_series_matrix_cache

            invalidate_series_matrix_cache(self.host)
            self.host._metric("config_saved")
            return self.get_config_panel(refresh=False)


    def _validate_model_selection(self, cfg: RuntimeConfig, updates: dict[str, Any]) -> None:
        context = getattr(self.host, "context", None)
        getter = getattr(context, "get_provider_by_id", None)
        if updates.get('discussion_reranker_provider'):
            provider = getter(updates['discussion_reranker_provider']) if callable(getter) else None
            if not callable(getattr(provider, 'rerank', None)):
                raise ValueError('discussion_reranker_provider：请选择已加载的原生重排序模型服务。')
        text_keys = {
            "reply_provider",
            "vibe_provider",
            "topic_reranker_provider",
            "discussion_llm_provider",
            "decision_llm_provider",
        }
        for key in text_keys.intersection(updates):
            provider = getter(updates[key]) if callable(getter) and updates[key] else None
            if is_decision_provider(provider):
                raise ValueError(f"{key}：Jev / OpenAI Decisions 只用于决策，请选择普通聊天模型生成文字。")
            if key in {"discussion_llm_provider", "decision_llm_provider"} and updates[key] and not callable(getattr(provider, "text_chat", None)):
                raise ValueError(f"{key}：请选择已加载的普通聊天模型。")
        if cfg.decision_backend == "llm":
            selected = cfg.decision_llm_provider or cfg.reply_provider_id
            provider = getter(selected) if callable(getter) and selected else None
            if selected and (is_decision_provider(provider) or not callable(getattr(provider, "text_chat", None))):
                raise ValueError("decision_llm_provider：LLM 决策需要已加载的普通聊天模型，不能使用 Jev 或重排序模型。")
            return
        if not {"decision_provider", "participation_backend"}.intersection(updates):
            return
        if not cfg.decision_provider_id:
            raise ValueError("decision_provider：请选择在 AstrBot 模型服务中添加的 Jev / System One 或 OpenAI Decisions 模型。")
        provider = getter(cfg.decision_provider_id) if callable(getter) else None
        if not is_decision_provider(provider):
            raise ValueError("decision_provider：所选决策模型未加载或类型不匹配，请启用 Jev / System One 或 OpenAI Decisions。")
        if not getattr(getattr(self.host, "jev", None), "is_systemone_router", False):
            raise ValueError("内置决策模型连接尚未就绪，请重新加载 Chat Dynamics。")

    def _serialize_provider(self, provider: Any) -> dict[str, Any]:
        meta = None
        try:
            meta_fn = getattr(provider, "meta", None)
            if callable(meta_fn):
                meta = meta_fn()
        except Exception:
            meta = None
        cfg = getattr(provider, "provider_config", None) or {}
        if not isinstance(cfg, dict):
            cfg = {}
        pid = ""
        model = ""
        ptype = ""
        provider_type = ""
        if meta is not None:
            pid = str(getattr(meta, "id", "") or "")
            model = str(getattr(meta, "model", "") or "")
            ptype = str(getattr(meta, "type", "") or "")
            role = getattr(meta, "provider_type", "")
            provider_type = str(getattr(role, 'value', role) or "")
        if not pid:
            pid = str(cfg.get("id") or "")
        if not model:
            model = str(getattr(provider, "model_name", "") or cfg.get("model") or "")
        if not ptype:
            ptype = str(cfg.get("type") or "")
        if not provider_type:
            provider_type = str(cfg.get("provider_type") or "")
        label_bits = [pid]
        if model and model != pid:
            label_bits.append(model)
        if ptype and ptype not in label_bits:
            label_bits.append(ptype)
        manager = getattr(getattr(self.host,'context',None),'provider_manager',None)
        loader = getattr(getattr(manager,'load_provider',None),'__func__',None)
        loader_globals = getattr(loader,'__globals__',{})
        return {
            "id": pid,
            "model": model,
            "type": ptype,
            "provider_type": provider_type,
            "systemone": bool(getattr(provider, "is_systemone_provider", False)),
            "decision": isinstance(provider, DecisionProvider),
            "native_ask": callable(getattr(provider,'ask',None)),
            "runtime_decision_api": {
                "has_decision_list": hasattr(manager,'decision_provider_insts'),
                "same_native_base": loader_globals.get('DecisionProvider') is DecisionProvider,
                "same_adapter_registry": loader_globals.get('provider_cls_map') is provider_cls_map,
            } if is_decision_provider(provider) else None,
            "adapter_bases": ([base.__module__+'.'+base.__name__ for base in type(provider).__mro__]
                if getattr(provider,'is_systemone_provider',False) and not isinstance(provider,DecisionProvider) else None),
            "decision_protocol": getattr(provider, "decision_protocol", "systemone")
            if getattr(provider, "is_systemone_provider", False) else
            ("native_decision" if is_decision_provider(provider) else ""),
            "label": " · ".join(bit for bit in label_bits if bit) or pid or "(unnamed)",
        }


    def list_available_providers(self) -> dict[str, Any]:
        """List AstrBot chat/embedding providers for config dropdowns."""
        ctx = getattr(self.host, "context", None)
        chat: list[dict[str, Any]] = []
        decision: list[dict[str, Any]] = []
        embedding: list[dict[str, Any]] = []
        rerank: list[dict[str, Any]] = []
        if ctx is not None:
            for provider in getattr(getattr(ctx, 'provider_manager', None), 'rerank_provider_insts', ()) or ():
                item = self._serialize_provider(provider)
                if item.get('id'):
                    rerank.append(item)
            getter = getattr(ctx, "get_all_providers", None)
            if callable(getter):
                try:
                    for provider in list(getter() or []):
                        item = self._serialize_provider(provider)
                        if item.get("id"):
                            (decision if is_decision_provider(provider) else chat).append(item)
                except Exception as exc:
                    logger.warning(
                        "[ChatDynamics] list chat providers failed type=%s",
                        type(exc).__name__,
                    )
            decision_getter = getattr(ctx,'get_all_decision_providers',None)
            try:
                manager = getattr(ctx,'provider_manager',None)
                native_decisions = (manager.decision_provider_insts if
                    hasattr(manager,'decision_provider_insts') else
                    (decision_getter() if callable(decision_getter) else []))
                by_id = {row['id']:row for row in decision}
                for provider in native_decisions or []:
                    item = self._serialize_provider(provider)
                    if item.get('id'):
                        by_id[item['id']] = item
                decision = list(by_id.values())
            except Exception as exc:
                logger.warning('[ChatDynamics] list decision providers failed type=%s',type(exc).__name__)
            emb_getter = getattr(ctx, "get_all_embedding_providers", None)
            if callable(emb_getter):
                try:
                    for provider in list(emb_getter() or []):
                        item = self._serialize_provider(provider)
                        if item.get("id"):
                            embedding.append(item)
                except Exception as exc:
                    logger.warning(
                        "[ChatDynamics] list embedding providers failed type=%s",
                        type(exc).__name__,
                    )
        # Stable order for UI.
        chat.sort(key=lambda row: str(row.get("id") or "").lower())
        embedding.sort(key=lambda row: str(row.get("id") or "").lower())
        decision.sort(key=lambda row: str(row.get("id") or "").lower())
        return {
            "chat": chat,
            "decision": decision,
            "systemone": decision,  # Existing plugin pages use this compatibility alias.
            "embedding": embedding,
            "rerank": sorted(rerank, key=lambda row: str(row.get('id') or '').lower()),
            "systemone_router_ready": bool(getattr(getattr(self.host, "jev", None), "is_systemone_router", False)),
        }


    async def apply_stored_config(self) -> dict[str, Any]:
        async with self.host._config_lock:
            self.host._sync_runtime_from_config()
            from .series_hub import invalidate_series_matrix_cache

            invalidate_series_matrix_cache(self.host)
            self.host._metric("config_applied")
            return self.get_config_panel()


    async def _apply_preset_locked(self, name: str) -> dict[str, Any]:
        canonical = name if name in _PRESETS else _PRESET_ALIASES.get(name, "")
        if not canonical or canonical not in _PRESETS:
            raise KeyError(name)
        values = _PRESETS[canonical]
        changed: dict[str, Any] = {}
        missing = object()
        original: dict[str, Any] = {}
        saver = getattr(self.host.config, "save_config", None)
        if not callable(saver):
            saver = getattr(self.host, "save_config", None)
        saved = False
        self.host._config_save_in_progress = True
        try:
            for key, value in values.items():
                try:
                    current = self.host.config.get(key, missing)
                except Exception:
                    current = missing
                original[key] = current
                if current != value:
                    self.host.config[key] = value
                    changed[key] = value
            candidate = parse_runtime_config(self.host.config)
            candidate = self._prepare_config_candidate(candidate, values)
            if callable(saver):
                result = saver()
                if inspect.isawaitable(result):
                    result = await result
                if result is False:
                    raise RuntimeError("save_config returned false")
                saved = True
        except BaseException:
            for key, previous in original.items():
                try:
                    if previous is missing:
                        pop = getattr(self.host.config, "pop", None)
                        if callable(pop):
                            pop(key, None)
                        else:
                            del self.host.config[key]
                    else:
                        self.host.config[key] = previous
                except Exception:
                    pass
            self.host._config_save_in_progress = False
            self.host._sync_runtime_from_config()
            self.host._metric("preset_apply_failed")
            raise
        finally:
            self.host._config_save_in_progress = False
        self.host._sync_runtime_from_config(validated_config=candidate)
        from .series_hub import invalidate_series_matrix_cache

        invalidate_series_matrix_cache(self.host)
        self.host._metric("preset_applied")
        return {"name": name, "changed": changed, "saved": saved}
