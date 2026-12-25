"""Autonomy config normalizers (split from tuning_sync to keep files small)."""

from __future__ import annotations

from typing import Any

from .. import defaults as d


def autonomy_tuning_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    raw_mode = str(cfg.get("autonomy_mode") or d.DEFAULT_AUTONOMY_MODE).strip().lower()
    return {
        "autonomy_mode": raw_mode if raw_mode in {"off", "shadow", "live"} else "off",
        "autonomy_groups": [str(x).strip() for x in (cfg.get("autonomy_groups") or ()) if str(x).strip()],
        "autonomy_daily_limit_per_group": max(0, min(20, int(cfg.get("autonomy_daily_limit_per_group", d.DEFAULT_AUTONOMY_DAILY_LIMIT_PER_GROUP)))),
        "autonomy_min_gap_minutes": max(15.0, min(1440.0, float(cfg.get("autonomy_min_gap_minutes", d.DEFAULT_AUTONOMY_MIN_GAP_MINUTES)))),
        "autonomy_interval_min_minutes": max(5.0, min(240.0, float(cfg.get("autonomy_interval_min_minutes", d.DEFAULT_AUTONOMY_INTERVAL_MIN_MINUTES)))),
        "autonomy_interval_max_minutes": max(10.0, min(360.0, float(cfg.get("autonomy_interval_max_minutes", d.DEFAULT_AUTONOMY_INTERVAL_MAX_MINUTES)))),
        "autonomy_ignore_streak_limit": max(1, min(10, int(cfg.get("autonomy_ignore_streak_limit", d.DEFAULT_AUTONOMY_IGNORE_STREAK_LIMIT)))),
        "autonomy_allow_low_info": bool(cfg.get("autonomy_allow_low_info", True)),
        "autonomy_shadow_generate_text": bool(cfg.get("autonomy_shadow_generate_text", True)),
        "autonomy_provider_id": str(cfg.get("autonomy_provider_id") or "").strip(),
        "autonomy_quiet_hours_follow_world": bool(cfg.get("autonomy_quiet_hours_follow_world", True)),
        "autonomy_journal_retention_days": max(1, min(365, int(cfg.get("autonomy_journal_retention_days", d.DEFAULT_AUTONOMY_JOURNAL_RETENTION_DAYS)))),
        "autonomy_growth_writes_only": cfg.get("autonomy_growth_writes_only", False) is True,
        "autonomy_growth_life_writes_only": cfg.get("autonomy_growth_life_writes_only", False) is True,
        "autonomy_life_enabled": cfg.get("autonomy_life_enabled", False) is True,
        "autonomy_life_sharing_enabled": cfg.get("autonomy_life_sharing_enabled", False) is True,
        "autonomy_life_daily_limit": max(0, min(20, int(cfg.get("autonomy_life_daily_limit", 6)))),
        "autonomy_life_min_gap_minutes": max(15, min(1440, int(cfg.get("autonomy_life_min_gap_minutes", 90)))),
        "autonomy_growth_enabled": cfg.get("autonomy_growth_enabled", False) is True,
        "autonomy_agency_enabled": cfg.get("autonomy_agency_enabled", False) is True,
        "autonomy_agency_steps": max(1, min(3, int(cfg.get("autonomy_agency_steps", 2)))),
        "autonomy_agency_reserve": max(0, min(3, int(cfg.get("autonomy_agency_reserve", 1)))),
        "autonomy_growth_interval_hours": max(1, min(48, int(cfg.get("autonomy_growth_interval_hours", 4)))),
        "autonomy_actions_enabled": bool(cfg.get("autonomy_actions_enabled", d.DEFAULT_AUTONOMY_ACTIONS_ENABLED)),
        "autonomy_actions_write_enabled": bool(cfg.get("autonomy_actions_write_enabled", d.DEFAULT_AUTONOMY_ACTIONS_WRITE_ENABLED)),
        "autonomy_actions_daily_limit": max(0, min(20, int(cfg.get("autonomy_actions_daily_limit", d.DEFAULT_AUTONOMY_ACTIONS_DAILY_LIMIT)))),
    }
