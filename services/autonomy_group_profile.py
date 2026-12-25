"""M2 group-level social learning: outcome rates, activity rhythm, readiness scoring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..store import group_activity

PROFILE_STALE_SECONDS = 3600.0
FATIGUE_WINDOW_SECONDS = 900.0
FATIGUE_MESSAGE_THRESHOLD = 30
MIN_REPLY_SAMPLES = 3
_FEEDBACK_VERSION = 5
_WEEK = 14 * 86400.0


# Preserve the stored/World outcome vocabulary. Old rows without a signal
# retain their historical meaning and do not imply observed group activity.
_FEEDBACK_KIND = """CASE
    WHEN outcome='replied' AND detail_json LIKE '%"last_activity"%' THEN 'legacy'
    WHEN outcome='ignored' AND json_valid(detail_json) THEN CASE json_extract(detail_json, '$.signal')
        WHEN 'no_activity' THEN 'no_activity'
        WHEN 'no_direct_response' THEN 'no_direct_response'
        ELSE 'ignored' END
    ELSE outcome END"""


def feedback_counts(store: Any, *, umo: str | None = None, since: float = 0.0) -> dict[str, int]:
    where = "WHERE umo = ? AND sent_at >= ?" if umo is not None else ""
    rows = store.fetchall(
        f"SELECT {_FEEDBACK_KIND} AS kind, COUNT(*) AS c FROM autonomy_outcomes {where} GROUP BY kind",
        (umo, since) if umo is not None else (),
    )
    counts = dict.fromkeys(("replied", "ignored", "negative", "pending", "legacy", "invalid", "no_activity", "no_direct_response"), 0)
    for row in rows:
        if row["kind"] in counts:
            counts[row["kind"]] = int(row["c"])
    counts["sent"] = sum(counts.values())
    counts["ignored"] += counts["no_direct_response"]
    counts["scored"] = counts["replied"] + counts["ignored"] + counts["negative"]
    return counts


def _zone(tz_name: str) -> Any:
    try:
        return ZoneInfo(str(tz_name or "").strip() or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _local_hour(ts: float, tz_name: str) -> int:
    zone = _zone(tz_name)
    if zone is not None:
        return datetime.fromtimestamp(float(ts), zone).hour
    return datetime.fromtimestamp(float(ts), timezone(timedelta(hours=8))).hour


def refresh_profile(scheduler: Any, repo: Any, umo: str, *, now: float, tz_name: str = "Asia/Shanghai") -> dict[str, Any]:
    store = scheduler.store
    cutoff = float(now) - _WEEK
    counts = feedback_counts(store, umo=umo, since=cutoff)
    decided = counts["scored"]
    reply_rate = round(counts["replied"] / decided, 4) if decided else 0.0
    pid = group_activity.active_persona(scheduler, umo)
    hist_rows = group_activity.hourly_rows(store, umo, pid, now)
    zone = _zone(tz_name) or timezone(timedelta(hours=8))
    hour_hist = [0] * 24
    dates = set()
    for r in hist_rows:
        local = datetime.fromtimestamp(r["bucket"], zone)
        hour_hist[local.hour] += int(r["messages"])
        dates.add(local.date())
    recent_15m = group_activity.recent(store, umo, pid, now)
    sess = store.get_session(umo) or {}
    last_row = store.fetchone(
        # A silent window must neither penalize the group nor erase a recent refusal.
        f"SELECT outcome, outcome_at FROM autonomy_outcomes WHERE umo = ? AND ({_FEEDBACK_KIND}) "
        "IN ('replied','ignored','no_direct_response','negative') ORDER BY outcome_at DESC, sent_at DESC LIMIT 1",
        (umo,),
    ) or {}
    profile = {
        "umo": umo,
        "window_days": 14, "feedback_version": _FEEDBACK_VERSION,
        "sent_14d": counts["sent"] - counts["legacy"], "scored_14d": decided,
        "pending_14d": counts["pending"], "legacy_14d": counts["legacy"],
        "no_activity_14d": counts["no_activity"], "no_direct_response_14d": counts["no_direct_response"],
        "negative_14d": counts["negative"],
        "replied_14d": counts["replied"],
        "ignored_14d": counts["ignored"],
        "reply_rate": reply_rate,
        "attempts_14d": counts["sent"],
        "hour_hist": hour_hist, "activity_persona": pid, "activity_days": len(dates),
        "hour_total": sum(hour_hist),
        "recent_15m": recent_15m,
        "last_outcome": str(last_row.get("outcome") or ""),
        "last_outcome_at": float(last_row.get("outcome_at") or 0.0),
        "turn_count": int(sess.get("turn_count") or 0),
        "last_activity": float(sess.get("last_activity") or 0.0),
        "timezone": tz_name,
        "updated_at": float(now),
    }
    repo.save_group_profile(umo, profile, now=now)
    profile["speakers_60m"] = group_activity.speakers(scheduler, umo, pid, now)
    return profile


def recent_activity(store: Any, umo: str, now: float) -> int:
    persona = str((store.get_session(umo) or {}).get("persona_id") or "")
    return group_activity.recent(store, umo, persona, now)


def profile_for(scheduler: Any, repo: Any, umo: str, *, now: float, tz_name: str = "Asia/Shanghai") -> dict[str, Any]:
    profile = repo.get_group_profile(umo)
    fresh = float(profile.get("updated_at") or 0.0)
    pid = group_activity.active_persona(scheduler, umo)
    if (profile.get("feedback_version") != _FEEDBACK_VERSION or not fresh
            or not 0 <= float(now) - fresh < PROFILE_STALE_SECONDS
            or profile.get("activity_persona") != pid or str(profile.get("timezone") or "") != str(tz_name or "")):
        return refresh_profile(scheduler, repo, umo, now=now, tz_name=tz_name)
    # fatigue is a live signal: always read the current 15-minute window, not the cached hourly value
    profile["recent_15m"] = group_activity.recent(scheduler.store, umo, pid, now)
    profile["speakers_60m"] = group_activity.speakers(scheduler, umo, pid, now)
    return profile


def is_fatigued(profile: dict[str, Any]) -> bool:
    return int(profile.get("recent_15m") or 0) >= FATIGUE_MESSAGE_THRESHOLD


def score_group(profile: dict[str, Any], *, now: float, tz_name: str = "Asia/Shanghai") -> float:
    """Deterministic readiness score used only to rank candidate groups (never a hard gate)."""
    score = 1.0
    ignored = int(profile.get("ignored_14d") or 0)
    decided = int(profile.get("replied_14d") or 0) + ignored + int(profile.get("negative_14d") or 0)
    last = profile.get("last_outcome")
    if last in {"ignored", "negative"}:
        age_hours = max(0.0, (now - float(profile.get("last_outcome_at") or 0.0)) / 3600)
        if age_hours < 24:
            penalty = 0.5 if last == "negative" else 0.15
            score *= 1.0 - penalty * (1.0 - age_hours / 24.0)
    if decided >= MIN_REPLY_SAMPLES:
        rate = max(0.0, min(1.0, float(profile.get("reply_rate") or 0.0)))
        # The rate remains descriptive. Rank weak misses at 0.85, stops at 0.55 and replies at 1.30.
        score *= 0.55 + 0.75 * rate + 0.30 * ignored / decided
    hist = profile.get("hour_hist") if isinstance(profile.get("hour_hist"), list) else []
    total = int(profile.get("hour_total") or sum(int(x or 0) for x in hist))
    if total >= 24 and len(hist) == 24 and int(profile.get("activity_days", 0)) >= 3:
        share = max(0.0, float(hist[_local_hour(now, tz_name)] or 0) / total)
        score *= 0.75 + min(1.0, share / 0.15) * 0.45
    if is_fatigued(profile):
        score *= 0.25
    if int(profile.get("turn_count") or 0) <= 2:
        score *= 0.85
    if int(profile.get("speakers_60m") or 0) >= 2 and last != "negative" and not is_fatigued(profile):
        score *= 1.05
    return round(score, 4)


def profile_view(profile: dict[str, Any], *, now: float, tz_name: str = "Asia/Shanghai") -> dict[str, Any]:
    hist = profile.get("hour_hist") if isinstance(profile.get("hour_hist"), list) else []
    top = sorted((h for h in range(min(24, len(hist))) if hist[h]), key=lambda h: (-int(hist[h]), h))[:3]
    return {
        "umo": profile.get("umo", ""),
        "reply_rate": profile.get("reply_rate", 0.0),
        "sent_14d": profile.get("sent_14d", 0), "scored_14d": profile.get("scored_14d", 0),
        "pending_14d": profile.get("pending_14d", 0), "legacy_14d": profile.get("legacy_14d", 0),
        "no_activity_14d": profile.get("no_activity_14d", 0),
        "no_direct_response_14d": profile.get("no_direct_response_14d", 0),
        "replied_14d": profile.get("replied_14d", 0),
        "ignored_14d": profile.get("ignored_14d", 0), "negative_14d": profile.get("negative_14d", 0),
        "attempts_14d": profile.get("attempts_14d", 0),
        "activity_days": profile.get("activity_days", 0), "activity_window_days": 30,
        "hour_total": profile.get("hour_total", 0),
        "active_hours": top,
        "recent_15m": profile.get("recent_15m", 0),
        "speakers_60m": profile.get("speakers_60m", 0),
        "score_without_speakers": score_group({**profile, "speakers_60m": 0}, now=now, tz_name=tz_name),
        "fatigued": is_fatigued(profile),
        "last_outcome": profile.get("last_outcome", ""),
        "turn_count": profile.get("turn_count", 0),
        "last_activity": profile.get("last_activity", 0.0),
        "timezone": profile.get("timezone", tz_name),
        "updated_at": profile.get("updated_at", 0.0),
        "score": score_group(profile, now=now, tz_name=tz_name),
    }


def hour_histogram(profile: dict[str, Any]) -> list[int]:
    raw = profile.get("hour_hist")
    if isinstance(raw, list) and len(raw) == 24:
        return [int(x or 0) for x in raw]
    return [0] * 24
