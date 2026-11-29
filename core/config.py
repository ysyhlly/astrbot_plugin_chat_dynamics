"""Validated runtime configuration for Chat Dynamics."""

from __future__ import annotations

import math
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Callable, List, Tuple

from .prompt_policy import DEFAULT_DECISION_PROMPT, DEFAULT_REPLY_PROMPT, MAX_PROMPT_CHARS, resolve_prompt_default
from .reply_diversity import (
    DEFAULT_DIVERSITY_MODE,
    DEFAULT_MULTI_CANDIDATE_COUNT,
    normalize_diversity_mode,
    parse_group_overrides,
)


PIPELINE_FILTER = "filter"
PIPELINE_EXCLUSIVE = "exclusive"
_PIPELINE_MODES = {PIPELINE_FILTER, PIPELINE_EXCLUSIVE}


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool
    autonomous_blocking_required: bool
    pipeline_mode: str
    ambient_intervention: bool
    takeover_all: bool
    takeover_groups: frozenset[str]
    exclude_groups: frozenset[str]
    bot_names: tuple[str, ...]
    provider_id: str
    reply_provider_id: str
    vibe_provider_id: str
    command_prefix: str
    debounce_base_cooldown: float
    debounce_extended_cooldown: float
    debounce_max_cap: float
    pending_input_timeout: float
    strong_addressivity_threshold: float
    safe_hover_threshold: float
    deep_cooling_minutes: float
    chars_per_second: float
    base_thinking_delay: float
    max_fragments: int
    max_fragment_chars: int
    inter_burst_interval: float
    casual_emoji_enabled: bool
    strip_markdown_in_banter: bool
    vibe_llm_enabled: bool
    shadow_mode: bool
    console_show_message_content: bool
    telemetrics_window_seconds: float
    fast_banter_enter_mpm: float
    chill_fade_enter_mpm: float
    wts_topic_weight: float
    wts_professionalism_weight: float
    wts_question_weight: float
    wts_participation_weight: float
    wts_fatigue_weight: float
    neural_embedding_enabled: bool
    embedding_provider: str
    neural_link_threshold: float
    embedding_cache_size: int
    embedding_cache_ttl_seconds: int
    peer_bot_ids: tuple[str, ...] = ()
    show_advanced_options: bool = False
    peer_bot_max_rounds: int = 3
    peer_bot_reset_seconds: float = 1800.0
    conversation_router_enabled: bool = True
    reply_first_sentence_enabled: bool = True
    rule_topic_routing_enabled: bool = True
    discussion_judgment_mode: str = "rerank"
    discussion_llm_provider: str = ""
    discussion_llm_timeout: float = 3.0
    discussion_reranker_provider: str = ""
    discussion_rerank_threshold: float = 0.65
    discussion_rerank_margin: float = 0.10
    topic_reranker_enabled: bool = True
    topic_reranker_provider: str = ""
    topic_reranker_timeout: float = 6.0
    topic_title_timeout: float = 10.0
    topic_batch_interval: float = 30.0
    replay_show_topic_titles: bool = True
    routing_neural_timeout: float = 0.5
    topic_window_seconds: float = 300.0
    replay_message_limit: int = 500
    topic_join_threshold: float = 0.48
    topic_commit_threshold: float = 0.0
    topic_ambiguity_threshold: float = 0.0
    topic_margin_threshold: float = 0.06
    parent_window_seconds: float = 180.0
    parent_accept_threshold: float = 0.72
    decision_mode: str = "persona_model"
    decision_provider_id: str = ""
    decision_llm_provider: str = ""
    decision_llm_timeout: float = 6.0
    decision_timeout: float = 8.0
    # Transport selection is exposed as participation_backend; old backend keys stay retired.
    decision_backend: str = "jev"
    reply_probability_threshold: float = 70.0
    context_completion_enabled: bool = False
    quote_reply_threshold: float = 35.0
    name_reply_threshold: float = 70.0
    jev_timeout: float = 6.0
    jev_min_confidence: float = 0.6
    reply_timeout: float = 60.0
    tool_agent_timeout: float = 120.0
    presence_knob: str = "sensible"
    decision_prompt: str = DEFAULT_DECISION_PROMPT
    reply_prompt: str = DEFAULT_REPLY_PROMPT
    social_manners_enabled: bool = True
    relay_baton_enabled: bool = True
    private_chat_enabled: bool = False
    private_field_enabled: bool = True
    hyped_quota_enabled: bool = True
    mood_memory_enabled: bool = False
    slang_trial_enabled: bool = False
    group_memory_enabled: bool = True
    selflearning_integration: bool = True
    selflearning_hub_url: str = ""
    selflearning_hub_key_env: str = "SELFLEARNING_HUB_API_KEY"
    media_image_gate_enabled: bool = True
    media_voice_gate_enabled: bool = True
    media_understand_reply_enabled: bool = False
    media_privacy_strict: bool = True
    deciding_detect_enabled: bool = True
    gap_fill_proactive_enabled: bool = True
    cold_memory_nudge_enabled: bool = True
    newcomer_caution_enabled: bool = True
    pace_align_enabled: bool = True
    proactive_quota_enabled: bool = True
    proactive_quota_per_hour: int = 2
    proactive_quota_per_topic: int = 1
    daily_rhythm_enabled: bool = True
    rhythm_timezone: str = ""
    rhythm_morning_hi_enabled: bool = True
    rhythm_day_share_slots: int = 1
    rhythm_goodnight_text_quota: int = 1
    rhythm_sleep_after_winddown: bool = True
    rhythm_allow_self_sleep: bool = True
    rhythm_allow_wake: bool = True
    rhythm_insomnia_enabled: bool = False
    rhythm_force_sleep: bool = False
    rhythm_skip_morning_hi_tonight: bool = False
    natural_reply_rhythm_enabled: bool = False
    rhythm_catchup_enabled: bool = True
    rhythm_afterthought_enabled: bool = True
    rhythm_micro_pacing_enabled: bool = True
    rhythm_lookback_minutes: int = 30
    rhythm_direct_lookback_minutes: int = 120
    rhythm_distract_min_seconds: float = 60.0
    rhythm_distract_max_seconds: float = 300.0
    rhythm_distract_probability: float = 0.30
    rhythm_catchup_max_items: int = 2
    rhythm_afterthought_min_seconds: float = 60.0
    rhythm_afterthought_max_seconds: float = 240.0
    rhythm_afterthought_cooldown_seconds: float = 1500.0
    rhythm_afterthought_probability: float = 0.25
    narrative_enabled: bool = False
    narrative_all_groups: bool = False
    narrative_private_chat_enabled: bool = False
    narrative_sessions: frozenset[str] = frozenset()
    narrative_outreach_enabled: bool = False
    narrative_outreach_sessions: frozenset[str] = frozenset()
    narrative_context_retention_days: int = 7
    narrative_archive_retention_days: int = 30
    narrative_dead_letter_ttl_days: int = 7
    narrative_rpc_timeout_seconds: int = 5
    narrative_evidence_timeout_seconds: int = 10
    stream_safe_strip_tools: bool = False
    history_cache_high_rounds: int = 20
    history_cache_low_rounds: int = 10
    diversity_mode: str = DEFAULT_DIVERSITY_MODE
    diversity_group_overrides: tuple[tuple[str, str], ...] = ()
    multi_candidate_judge_provider: str = ""
    multi_candidate_count: int = DEFAULT_MULTI_CANDIDATE_COUNT
    force_refine_host_caption: bool = False
    isolate_volatile_system_tail: bool = True
    pending_input_soft_timeout: float = 12.0
    slow_turn_ack_enabled: bool = True
    slow_turn_ack_seconds: float = 8.0
    light_analysis_provider: str = ""
    vision_provider: str = ""
    rerank_provider: str = ""
    private_shared_group_sources: tuple[str, ...] = ()
    resource_profile: str = "auto"


def _get(raw: Any, key: str, default: Any) -> Any:
    try:
        value = raw.get(key)
    except Exception:
        return default
    return default if value is None else value


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _strings(value: Any) -> tuple[str, ...]:
    source: Iterable[Any]
    if isinstance(value, str):
        source = value.split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        source = value
    else:
        source = ()
    return tuple(dict.fromkeys(str(item).strip() for item in source if str(item).strip()))


def _number(
    raw: Any,
    key: str,
    default: float,
    valid: Callable[[float], bool],
    warnings: List[str],
) -> float:
    if isinstance(_get(raw, key, default), bool):
        warnings.append(f"{key} is invalid; using {default}")
        return default
    try:
        value = float(_get(raw, key, default))
    except (TypeError, ValueError, OverflowError):
        value = default
    if not math.isfinite(value) or not valid(value):
        warnings.append(f"{key} is invalid; using {default}")
        return default
    return value


def _integer(
    raw: Any,
    key: str,
    default: int,
    minimum: int,
    maximum: int,
    warnings: List[str],
) -> int:
    if isinstance(_get(raw, key, default), bool):
        warnings.append(f"{key} is invalid; using {default}")
        return default
    try:
        value = float(_get(raw, key, default))
    except (TypeError, ValueError, OverflowError):
        value = float(default)
    if not math.isfinite(value) or not value.is_integer() or not minimum <= value <= maximum:
        warnings.append(f"{key} is invalid; using {default}")
        return default
    return int(value)



_PRESENCE_KNOBS = {"ghost", "sensible", "lively"}

# Which classifier reads the room's mood. Deliberately separate from
# `decision_backend`: the turn decision runs every turn while this one is a
# low-frequency calibration, so an operator can want a decision model for one and
# not the other.

# The Hub reads one credential out of the process environment. The variable name
# is part of the published config, so it is restricted to names that are
# plausibly this integration's own: an arbitrary name would let a config write
# turn any unrelated secret into a Bearer header sent to the Hub host.
_HUB_KEY_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HUB_KEY_ENV_HINT = re.compile(r"HUB|SELFLEARNING|CHAT_DYNAMICS", re.IGNORECASE)
_HUB_KEY_ENV_DEFAULT = "SELFLEARNING_HUB_API_KEY"


def _hub_key_env(value: Any, warnings: List[str]) -> str:
    name = str(value or "").strip() or _HUB_KEY_ENV_DEFAULT
    if not _HUB_KEY_ENV_NAME.match(name) or not _HUB_KEY_ENV_HINT.search(name):
        warnings.append(
            f"selflearning_hub_key_env must be a Hub-related environment variable name ({_HUB_KEY_ENV_DEFAULT} is used)"
        )
        return _HUB_KEY_ENV_DEFAULT
    return name


def _presence_knob(value: Any, warnings: List[str]) -> str:
    raw = str(value or "sensible").strip().lower()
    if raw not in _PRESENCE_KNOBS:
        warnings.append("presence_knob is invalid; using sensible")
        return "sensible"
    return raw


def _prompt(raw: Any, key: str, default: str, warnings: List[str]) -> str:
    has_key = isinstance(raw, dict) and key in raw
    value = _get(raw, key, default)
    if not isinstance(value, str):
        warnings.append(f"{key} must be text; using default")
        return default
    if key == "reply_prompt" and has_key and not value.strip():
        return ""
    value = resolve_prompt_default(key, value)
    if len(value) > MAX_PROMPT_CHARS:
        warnings.append(f"{key} exceeds {MAX_PROMPT_CHARS} characters; truncating")
        value = value[:MAX_PROMPT_CHARS]
    return value


def parse_runtime_config(raw: Any) -> Tuple[RuntimeConfig, tuple[str, ...]]:
    """Parse user configuration without allowing invalid values into the pipeline."""
    warnings: List[str] = []
    base = _number(raw, "debounce_base_cooldown", 0.25, lambda value: 0 <= value <= 30, warnings)
    extended = _number(raw, "debounce_extended_cooldown", 1.0, lambda value: 0 <= value <= 60, warnings)
    cap = _number(raw, "debounce_max_cap", 4.0, lambda value: 0 <= value <= 120, warnings)
    if (base, extended, cap) == (3.5, 6.5, 12.0):
        # Upgrade the previous default combination; custom windows remain intact.
        base, extended, cap = 0.25, 1.0, 4.0
    merge_window = min(base, 0.25)
    if extended < merge_window:
        warnings.append("debounce_extended_cooldown is below merge window; using merge window")
        extended = merge_window
    if cap < max(merge_window, extended):
        warnings.append("debounce_max_cap is below cooldowns; using the larger cooldown")
        cap = max(merge_window, extended)

    hover = _number(raw, "safe_hover_threshold", 0.40, lambda value: 0 <= value <= 1, warnings)
    strong = _number(raw, "strong_addressivity_threshold", 0.70, lambda value: 0 <= value <= 1, warnings)
    if hover >= strong:
        warnings.append("addressivity thresholds overlap; using defaults 0.40/0.70")
        hover, strong = 0.40, 0.70

    history_high = _integer(raw, "history_cache_high_rounds", 20, 0, 200, warnings)
    history_low = _integer(raw, "history_cache_low_rounds", 10, 0, 199, warnings)
    if history_high > 0 and (history_low <= 0 or history_low >= history_high):
        warnings.append("history_cache_low_rounds must be below history_cache_high_rounds; using defaults 20/10")
        history_high, history_low = 20, 10

    raw_div_mode = _get(raw, "diversity_mode", DEFAULT_DIVERSITY_MODE)
    div_mode = normalize_diversity_mode(raw_div_mode, default="")
    if not div_mode:
        warnings.append(f"diversity_mode is invalid; using {DEFAULT_DIVERSITY_MODE}")
        div_mode = DEFAULT_DIVERSITY_MODE
    div_overrides = parse_group_overrides(_get(raw, "diversity_group_overrides", ()), warnings)
    multi_cand_count = _integer(raw, "multi_candidate_count", DEFAULT_MULTI_CANDIDATE_COUNT, 2, 3, warnings)

    names = _strings(_get(raw, "bot_names", []))
    takeover = _strings(_get(raw, "takeover_groups", []))
    excluded = _strings(_get(raw, "exclude_groups", []))
    prefix = str(_get(raw, "command_prefix", "/") or "/").strip() or "/"
    mode = str(_get(raw, "pipeline_mode", PIPELINE_FILTER) or PIPELINE_FILTER).strip().lower()
    if mode not in _PIPELINE_MODES:
        warnings.append(f"pipeline_mode is invalid; using {PIPELINE_FILTER}")
        mode = PIPELINE_FILTER

    rhythm_timezone = str(_get(raw, "rhythm_timezone", "") or "").strip()
    if rhythm_timezone:
        try:
            ZoneInfo(rhythm_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            warnings.append("rhythm_timezone is invalid or unavailable; using system local timezone")
            rhythm_timezone = ""

    # Old routing/training settings cannot reactivate removed consumers.

    config = RuntimeConfig(
        show_advanced_options=_bool(_get(raw, "show_advanced_options", False), False),
        rhythm_timezone=rhythm_timezone,
        decision_mode="persona_model",
        decision_provider_id=str(_get(raw, "decision_provider", "") or "").strip(),
        decision_llm_provider=str(_get(raw, "decision_llm_provider", "") or "").strip(),
        decision_llm_timeout=_number(raw, "decision_llm_timeout", 6.0, lambda value: 1 <= value <= 30, warnings),
        decision_timeout=_number(raw, "decision_timeout", 8.0, lambda value: 1 <= value <= 30, warnings),
        decision_backend="llm" if _get(raw, "participation_backend", "jev") == "llm" else "jev",
        context_completion_enabled=_bool(_get(raw, "context_completion_enabled", False), False),
        reply_probability_threshold=_number(
            raw, "reply_probability_threshold", 70.0, lambda value: 0 <= value <= 100, warnings
        ),
        quote_reply_threshold=_number(raw, "quote_reply_threshold", 35.0, lambda value: 0 <= value <= 100, warnings),
        name_reply_threshold=_number(raw, "name_reply_threshold", 70.0, lambda value: 0 <= value <= 100, warnings),
        jev_timeout=_number(raw, "jev_timeout", 6.0, lambda value: 1 <= value <= 30, warnings),
        jev_min_confidence=_number(raw, "jev_min_confidence", 0.6, lambda value: 0.3 <= value <= 0.95, warnings),
        # A local decision call is tens of milliseconds; the budget only has to
        # absorb a cold first request, not a remote round trip.
        reply_timeout=_number(raw, "reply_timeout", 60.0, lambda value: 5 <= value <= 300, warnings),
        reply_first_sentence_enabled=_bool(_get(raw, 'reply_first_sentence_enabled', True), True),
        tool_agent_timeout=_number(raw, "tool_agent_timeout", 120.0, lambda value: 5 <= value <= 600, warnings),
        wts_topic_weight=0.12,
        wts_professionalism_weight=0.08,
        wts_question_weight=0.08,
        wts_participation_weight=0.06,
        wts_fatigue_weight=1.0,
        enabled=_bool(_get(raw, "enable", True), True),
        autonomous_blocking_required=_bool(_get(raw, "autonomous_blocking_required", False), False),
        pipeline_mode=mode,
        ambient_intervention=False,
        takeover_all=_bool(_get(raw, "takeover_all", False), False),
        takeover_groups=frozenset(takeover),
        exclude_groups=frozenset(excluded),
        bot_names=names,
        peer_bot_ids=tuple(_strings(_get(raw, "peer_bot_ids", []))),
        peer_bot_max_rounds=_integer(raw, "peer_bot_max_rounds", 3, 1, 100, warnings),
        peer_bot_reset_seconds=_number(raw, "peer_bot_reset_seconds", 1800.0,
            lambda value: 60 <= value <= 86400, warnings),
        provider_id="",
        reply_provider_id=str(_get(raw, "reply_provider", "") or "").strip(),
        vibe_provider_id=str(_get(raw, "vibe_provider", "") or _get(raw, "vibe_provider_id", "") or "").strip(),
        command_prefix=prefix,
        debounce_base_cooldown=base,
        debounce_extended_cooldown=extended,
        debounce_max_cap=cap,
        pending_input_timeout=_number(raw, "pending_input_timeout", 60.0, lambda value: 1 <= value <= 300, warnings),
        strong_addressivity_threshold=strong,
        safe_hover_threshold=hover,
        deep_cooling_minutes=_number(raw, "deep_cooling_minutes", 15.0, lambda value: 0 <= value <= 180, warnings),
        chars_per_second=_number(raw, "chars_per_second", 25.0, lambda value: 1 <= value <= 100, warnings),
        base_thinking_delay=_number(raw, "base_thinking_delay", 0.0, lambda value: 0 <= value <= 10, warnings),
        max_fragments=_integer(raw, "max_fragments", 10, 1, 10, warnings),
        max_fragment_chars=_integer(raw, "max_fragment_chars", 120, 40, 500, warnings),
        inter_burst_interval=_number(raw, "inter_burst_interval", 1.2, lambda value: 0.6 <= value <= 3, warnings),
        casual_emoji_enabled=False,
        strip_markdown_in_banter=_bool(_get(raw, "strip_markdown_in_banter", True), True),
        vibe_llm_enabled=False,
        shadow_mode=_bool(_get(raw, "shadow_mode", False), False),
        console_show_message_content=_bool(_get(raw, "console_show_message_content", False), False),
        telemetrics_window_seconds=_number(
            raw, "telemetrics_window_seconds", 60.0, lambda value: 15 <= value <= 300, warnings
        ),
        fast_banter_enter_mpm=_number(raw, "fast_banter_enter_mpm", 12.0, lambda value: 4 <= value <= 40, warnings),
        chill_fade_enter_mpm=_number(raw, "chill_fade_enter_mpm", 3.0, lambda value: 0.5 <= value <= 12, warnings),
        neural_embedding_enabled=_bool(_get(raw, "neural_embedding_enabled", False), False),
        conversation_router_enabled=_bool(_get(raw, "conversation_router_enabled", True), True),
        topic_reranker_enabled=_bool(_get(raw, "topic_reranker_enabled", True), True),
        rule_topic_routing_enabled=_bool(_get(raw, "rule_topic_routing_enabled", True), True),
        discussion_judgment_mode=("llm" if _get(raw, "discussion_judgment_mode", "rerank") == "llm" else "rerank"),
        discussion_llm_provider=str(_get(raw, "discussion_llm_provider", "") or "").strip(),
        discussion_llm_timeout=_number(raw, "discussion_llm_timeout", 3.0, lambda value: 0.1 <= value <= 30, warnings),
        discussion_reranker_provider=str(_get(raw, "discussion_reranker_provider", "") or "").strip(),
        discussion_rerank_threshold=_number(raw, "discussion_rerank_threshold", 0.65, lambda value: 0 <= value <= 1, warnings),
        discussion_rerank_margin=_number(raw, "discussion_rerank_margin", 0.10, lambda value: 0 <= value <= 1, warnings),
        topic_reranker_provider=str(_get(raw, "topic_reranker_provider", "") or "").strip(),
        topic_reranker_timeout=_number(raw, "topic_reranker_timeout", 6.0, lambda value: 0.1 <= value <= 30, warnings),
        topic_title_timeout=_number(raw, "topic_title_timeout", 10.0, lambda value: 1 <= value <= 30, warnings),
        topic_batch_interval=_number(raw, "topic_batch_interval", 30.0, lambda value: 5 <= value <= 300, warnings),
        replay_show_topic_titles=_bool(_get(raw, "replay_show_topic_titles", True), True),
        routing_neural_timeout=_number(raw, "routing_neural_timeout", 0.5, lambda value: 0 <= value <= 2, warnings),
        replay_message_limit=_integer(raw, "replay_message_limit", 500, 80, 500, warnings),
        topic_window_seconds=_number(
            raw, "topic_window_seconds", 300.0, lambda value: 60.0 <= value <= 1800.0, warnings
        ),
        topic_join_threshold=_number(raw, "topic_join_threshold", 0.48, lambda value: 0.30 <= value <= 0.85, warnings),
        topic_commit_threshold=_number(
            raw,
            "topic_commit_threshold",
            0.0,
            lambda value: value == 0 or 0.30 <= value <= 0.95,
            warnings,
        ),
        topic_ambiguity_threshold=_number(
            raw,
            "topic_ambiguity_threshold",
            0.0,
            lambda value: value == 0 or 0.30 <= value <= 0.95,
            warnings,
        ),
        topic_margin_threshold=_number(
            raw,
            "topic_margin_threshold",
            0.06,
            lambda value: 0 <= value <= 0.5,
            warnings,
        ),
        parent_window_seconds=_number(
            raw, "parent_window_seconds", 180.0, lambda value: 30.0 <= value <= 600.0, warnings
        ),
        parent_accept_threshold=_number(
            raw, "parent_accept_threshold", 0.72, lambda value: 0.50 <= value <= 0.95, warnings
        ),
        embedding_provider=str(_get(raw, "embedding_provider", "") or "").strip(),
        neural_link_threshold=_number(raw, "neural_link_threshold", 0.78, lambda value: 0.5 <= value <= 0.95, warnings),
        embedding_cache_size=_integer(raw, "embedding_cache_size", 512, 64, 4096, warnings),
        embedding_cache_ttl_seconds=_integer(raw, "embedding_cache_ttl_seconds", 1800, 0, 7200, warnings),
        presence_knob=_presence_knob(_get(raw, "presence_knob", "sensible"), warnings),
        narrative_enabled=_bool(_get(raw, "narrative_enabled", False), False),
        narrative_all_groups=_bool(_get(raw, "narrative_all_groups", False), False),
        narrative_private_chat_enabled=_bool(_get(raw, "narrative_private_chat_enabled", False), False),
        narrative_sessions=frozenset(_strings(_get(raw, "narrative_sessions", []))),
        narrative_outreach_sessions=frozenset(_strings(_get(raw, "narrative_outreach_sessions", []))),
        narrative_context_retention_days=_integer(raw, "narrative_context_retention_days", 7, 1, 90, warnings),
        narrative_archive_retention_days=_integer(raw, "narrative_archive_retention_days", 30, 1, 365, warnings),
        narrative_dead_letter_ttl_days=_integer(raw, "narrative_dead_letter_ttl_days", 7, 1, 90, warnings),
        narrative_outreach_enabled=_bool(_get(raw, "narrative_outreach_enabled", False), False),
        narrative_rpc_timeout_seconds=_integer(raw, "narrative_rpc_timeout_seconds", 5, 1, 60, warnings),
        narrative_evidence_timeout_seconds=_integer(raw, "narrative_evidence_timeout_seconds", 10, 1, 120, warnings),
        decision_prompt=_prompt(raw, "decision_prompt", DEFAULT_DECISION_PROMPT, warnings),
        reply_prompt=_prompt(raw, "reply_prompt", DEFAULT_REPLY_PROMPT, warnings),
        social_manners_enabled=_bool(_get(raw, "social_manners_enabled", True), True),
        relay_baton_enabled=_bool(_get(raw, "relay_baton_enabled", True), True),
        private_chat_enabled=_bool(_get(raw, "private_chat_enabled", False), False),
        private_field_enabled=_bool(_get(raw, "private_field_enabled", True), True),
        hyped_quota_enabled=_bool(_get(raw, "hyped_quota_enabled", True), True),
        mood_memory_enabled=_bool(_get(raw, "mood_memory_enabled", False), False),
        slang_trial_enabled=_bool(_get(raw, "slang_trial_enabled", False), False),
        group_memory_enabled=_bool(_get(raw, "group_memory_enabled", True), True),
        selflearning_integration=_bool(_get(raw, "selflearning_integration", True), True),
        selflearning_hub_url=str(_get(raw, "selflearning_hub_url", "") or "").strip(),
        selflearning_hub_key_env=_hub_key_env(_get(raw, "selflearning_hub_key_env", _HUB_KEY_ENV_DEFAULT), warnings),
        media_image_gate_enabled=_bool(_get(raw, "media_image_gate_enabled", True), True),
        media_voice_gate_enabled=_bool(_get(raw, "media_voice_gate_enabled", True), True),
        media_understand_reply_enabled=_bool(_get(raw, "media_understand_reply_enabled", False), False),
        media_privacy_strict=_bool(_get(raw, "media_privacy_strict", True), True),
        deciding_detect_enabled=_bool(_get(raw, "deciding_detect_enabled", True), True),
        gap_fill_proactive_enabled=_bool(_get(raw, "gap_fill_proactive_enabled", True), True),
        cold_memory_nudge_enabled=_bool(_get(raw, "cold_memory_nudge_enabled", True), True),
        newcomer_caution_enabled=_bool(_get(raw, "newcomer_caution_enabled", True), True),
        pace_align_enabled=_bool(_get(raw, "pace_align_enabled", True), True),
        proactive_quota_enabled=_bool(_get(raw, "proactive_quota_enabled", True), True),
        proactive_quota_per_hour=_integer(raw, "proactive_quota_per_hour", 2, 0, 20, warnings),
        proactive_quota_per_topic=_integer(raw, "proactive_quota_per_topic", 1, 0, 10, warnings),
        daily_rhythm_enabled=_bool(_get(raw, "daily_rhythm_enabled", True), True),
        rhythm_morning_hi_enabled=_bool(_get(raw, "rhythm_morning_hi_enabled", True), True),
        rhythm_day_share_slots=_integer(raw, "rhythm_day_share_slots", 1, 0, 2, warnings),
        rhythm_goodnight_text_quota=_integer(raw, "rhythm_goodnight_text_quota", 1, 1, 2, warnings),
        rhythm_sleep_after_winddown=_bool(_get(raw, "rhythm_sleep_after_winddown", True), True),
        rhythm_allow_self_sleep=_bool(_get(raw, "rhythm_allow_self_sleep", True), True),
        rhythm_allow_wake=_bool(_get(raw, "rhythm_allow_wake", True), True),
        rhythm_insomnia_enabled=_bool(_get(raw, "rhythm_insomnia_enabled", False), False),
        rhythm_force_sleep=_bool(_get(raw, "rhythm_force_sleep", False), False),
        rhythm_skip_morning_hi_tonight=_bool(_get(raw, "rhythm_skip_morning_hi_tonight", False), False),
        natural_reply_rhythm_enabled=_bool(_get(raw, "natural_reply_rhythm_enabled", False), False),
        rhythm_catchup_enabled=_bool(_get(raw, "rhythm_catchup_enabled", True), True),
        rhythm_afterthought_enabled=_bool(_get(raw, "rhythm_afterthought_enabled", True), True),
        rhythm_micro_pacing_enabled=_bool(_get(raw, "rhythm_micro_pacing_enabled", True), True),
        rhythm_lookback_minutes=_integer(raw, "rhythm_lookback_minutes", 30, 5, 240, warnings),
        rhythm_direct_lookback_minutes=_integer(raw, "rhythm_direct_lookback_minutes", 120, 5, 480, warnings),
        rhythm_distract_min_seconds=_number(
            raw, "rhythm_distract_min_seconds", 60.0, lambda value: 5 <= value <= 1800, warnings
        ),
        rhythm_distract_max_seconds=_number(
            raw, "rhythm_distract_max_seconds", 300.0, lambda value: 5 <= value <= 3600, warnings
        ),
        rhythm_distract_probability=_number(
            raw, "rhythm_distract_probability", 0.30, lambda value: 0.0 <= value <= 1.0, warnings
        ),
        rhythm_catchup_max_items=_integer(raw, "rhythm_catchup_max_items", 2, 1, 5, warnings),
        rhythm_afterthought_min_seconds=_number(
            raw, "rhythm_afterthought_min_seconds", 60.0, lambda value: 5 <= value <= 1800, warnings
        ),
        rhythm_afterthought_max_seconds=_number(
            raw, "rhythm_afterthought_max_seconds", 240.0, lambda value: 5 <= value <= 3600, warnings
        ),
        rhythm_afterthought_cooldown_seconds=_number(
            raw, "rhythm_afterthought_cooldown_seconds", 1500.0, lambda value: 0 <= value <= 14400, warnings
        ),
        rhythm_afterthought_probability=_number(
            raw, "rhythm_afterthought_probability", 0.25, lambda value: 0.0 <= value <= 1.0, warnings
        ),
        stream_safe_strip_tools=_bool(_get(raw, "stream_safe_strip_tools", False), False),
        history_cache_high_rounds=history_high,
        history_cache_low_rounds=history_low,
        diversity_mode=div_mode,
        diversity_group_overrides=div_overrides,
        multi_candidate_judge_provider=str(_get(raw, "multi_candidate_judge_provider", "") or "").strip(),
        multi_candidate_count=multi_cand_count,
        force_refine_host_caption=_bool(_get(raw, "force_refine_host_caption", False), False),
        isolate_volatile_system_tail=_bool(_get(raw, "isolate_volatile_system_tail", True), True),
        pending_input_soft_timeout=_number(
            raw, "pending_input_soft_timeout", 12.0, lambda value: 0 <= value <= 60, warnings
        ),
        slow_turn_ack_enabled=_bool(_get(raw, "slow_turn_ack_enabled", True), True),
        slow_turn_ack_seconds=_number(
            raw, "slow_turn_ack_seconds", 8.0, lambda value: 0 <= value <= 60, warnings
        ),
        light_analysis_provider=str(_get(raw, "light_analysis_provider", "") or "").strip(),
        vision_provider=str(_get(raw, "vision_provider", "") or "").strip(),
        rerank_provider=str(_get(raw, "rerank_provider", "") or "").strip(),
        private_shared_group_sources=tuple(_strings(_get(raw, "private_shared_group_sources", []))),
        resource_profile=(
            rp
            if (rp := str(_get(raw, "resource_profile", "auto") or "auto").strip().lower())
            in ("auto", "standard", "low_memory", "low_memory_aggressive")
            else "auto"
        ),
    )
    return config, tuple(warnings)
