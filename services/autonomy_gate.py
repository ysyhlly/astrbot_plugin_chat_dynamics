"""Eligibility checks for the Core autonomy loop."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import defaults as d
from .. import scope
from .autonomy_group_profile import is_fatigued, profile_for, profile_view, score_group
from .outreach_quota import hourly_quota_left


def _tz(tz_name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(str(tz_name or "").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return None


def local_day(tz_name: str, now: float) -> str:
    zone = _tz(tz_name)
    if zone is not None:
        return datetime.fromtimestamp(float(now), zone).strftime("%Y-%m-%d")
    return datetime.fromtimestamp(float(now), timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def intent_allows_group(intent: dict[str, Any], *, umo: str, group_id: str) -> bool:
    """Hard privacy filter: an intent may only be used in its audience scope."""
    if not umo or not group_id:
        return False
    if intent.get("source") == "life_action" and umo in intent.get("_excluded_rooms", ()):
        return False
    targets = intent.get("target_umos")
    if targets is not None and not isinstance(targets, list):
        return False
    allowed = {str(t).strip() for t in (targets or []) if str(t).strip()}
    legacy = str(intent.get("target_umo") or "").strip()
    if not allowed and legacy:
        allowed = {legacy}
    if allowed and umo not in allowed and group_id not in allowed:
        return False
    scope = str(intent.get("audience_scope") or "").strip()
    if scope in ("", "free"):
        return bool(allowed) or str(intent.get("source") or "") not in {"memory", "group", "postscript"}
    return scope in {f"group:{group_id}", f"umo:{umo}"}


def _hourly_quota_left(scheduler: Any, umo: str, now: float) -> bool:
    return hourly_quota_left(scheduler, umo, now, recheck=True)


def candidate_groups(
    scheduler: Any, repo: Any, persona_id: str, *, tuning: dict[str, Any], now: float,
    clock: dict[str, Any] | None = None, allow_active: bool = False,
) -> list[dict[str, Any]]:
    """Return groups eligible for an autonomy cycle right now (deterministic, 0 LLM)."""
    clock = clock or {}
    if str(clock.get("state") or "").lower() in {"sleep", "busy"}:
        return []
    if bool(tuning.get("autonomy_quiet_hours_follow_world", True)) and bool(clock.get("quiet_now")):
        return []
    daily_limit = int(tuning.get("autonomy_daily_limit_per_group", d.DEFAULT_AUTONOMY_DAILY_LIMIT_PER_GROUP))
    if daily_limit <= 0:
        return []
    min_gap = float(tuning.get("autonomy_min_gap_minutes", d.DEFAULT_AUTONOMY_MIN_GAP_MINUTES)) * 60.0
    ignore_limit = int(tuning.get("autonomy_ignore_streak_limit", d.DEFAULT_AUTONOMY_IGNORE_STREAK_LIMIT))
    allow_groups = [str(x).strip() for x in (tuning.get("autonomy_groups") or []) if str(x).strip()]
    grace = float(d.DEFAULT_AUTONOMY_ACTIVE_GRACE_SECONDS)
    tz_name = str(clock.get("timezone") or "Asia/Shanghai")
    day = local_day(tz_name, now)

    stored = scheduler.store.list_sessions(limit=300).get("items", [])
    live = getattr(scheduler, "_sessions", {}) or {}
    by_umo: dict[str, dict[str, Any]] = {}
    for row in stored:
        umo = str(row.get("umo") or "").strip()
        if umo and str(row.get("group_id") or "").strip():
            by_umo[umo] = {
                "umo": umo, "group_id": str(row.get("group_id") or "").strip(),
                "persona_id": str(row.get("persona_id") or "").strip(),
                "last_activity": float(row.get("last_activity") or 0.0),
                "turn_count": int(row.get("turn_count") or 0),
                "reply_count": int(row.get("reply_count") or 0),
                "cooldown_until": float(row.get("cooldown_until") or 0.0),
            }
    for umo, sess in live.items():
        gid = str(getattr(sess, "group_id", "") or "").strip()
        if not gid or getattr(sess, "is_private", False):
            by_umo.pop(umo, None)
            continue
        old = by_umo.get(umo, {})
        by_umo[umo] = {
            "umo": umo, "group_id": gid, "persona_id": str(getattr(sess, "persona_id", "") or old.get("persona_id") or "").strip(),
            "last_activity": max(float(old.get("last_activity") or 0.0), float(getattr(sess, "last_activity", 0.0) or 0.0)),
            "turn_count": int(getattr(sess, "turn_count", 0) or old.get("turn_count") or 0),
            "reply_count": int(getattr(sess, "reply_count", 0) or old.get("reply_count") or 0),
            "cooldown_until": float(getattr(sess, "cooldown_until", 0.0) or 0.0),
        }

    out: list[dict[str, Any]] = []
    for umo, row in by_umo.items():
        if any(marker in umo.casefold() for marker in (":friendmessage:", ":privatemessage:", ":private:")):
            continue
        gid = row["group_id"]
        if allow_groups and not scope.matches(allow_groups, gid, umo):
            continue
        try:
            if not scope.can_participate(scheduler, gid, umo):
                continue
        except Exception:
            continue
        if row["cooldown_until"] > now:
            continue
        if not allow_active and now - row["last_activity"] < grace:
            continue
        try:
            pid = str(row.get("persona_id") or "").strip()
            if persona_id and (pid or "default") != persona_id:
                continue
            q = repo.quota(umo, day)
            if int(q.get("sent") or 0) >= daily_limit:
                continue
            if int(q.get("ignore_streak") or 0) >= ignore_limit:
                continue
            last_attempt = max(float(q.get("last_attempt_at") or 0.0), repo.last_send_at(umo))
            if last_attempt and now - last_attempt < min_gap:
                continue
            if not _hourly_quota_left(scheduler, umo, now):
                continue
        except Exception:
            continue
        profile = profile_for(scheduler, repo, umo, now=now, tz_name=tz_name)
        if is_fatigued(profile):
            continue
        out.append({**row, "day": day, "idle_minutes": round(max(0.0, now - row["last_activity"]) / 60.0, 1),
                    "sent_today": int(q.get("sent") or 0), "ignore_streak": int(q.get("ignore_streak") or 0),
                    "score": score_group(profile, now=now, tz_name=tz_name),
                    "autonomy_profile": profile_view(profile, now=now, tz_name=tz_name)})
    out.sort(key=lambda x: (-x.get("score", 0.0), -x["last_activity"], x["umo"]))
    return out[:8]


def choice_id(g: dict, groups: list) -> str:
    """Only unambiguous bare IDs can be used as model choices."""
    return str(g["umo"] if sum(row["group_id"] == g["group_id"] for row in groups) > 1 else g["group_id"])


def group_for_intent(intent: dict[str, Any], groups: list[dict[str, Any]]) -> str:
    """Return the first eligible group id for an intent, or ''."""
    for g in groups:
        if intent_allows_group(intent, umo=g["umo"], group_id=g["group_id"]):
            return choice_id(g, groups)
    return ""


def select_group(groups: list[dict[str, Any]], group_id: str) -> dict[str, Any] | None:
    gid = str(group_id or "").strip()
    return next((g for g in groups if g["umo"] == gid or choice_id(g, groups) == gid), None)


def game_clock(now: float | None = None) -> float:
    return time.time() if now is None else float(now)
