"""M4 autonomy action registry: bounded, risk-tiered non-chat actions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import defaults as d
from ..sdk.growth import plain

WORLD_HORIZONS_NOTES_PATH = "/api/dynamics/world/horizons/notes"
WORLD_SNAPSHOT_PATH = "/api/dynamics/world/snapshot"
GAME_WIKI_SEARCH_PATH = "/api/dynamics/wiki/search"
GAME_WIKI_SOURCES_PATH = "/api/dynamics/wiki/sources"
MEMORY_GROWTH_REFLECT_PATH = "/api/dynamics/memory/persona_growth/reflect"
WORLD_PROJECTS_PATH = "/api/dynamics/world/projects"
WORLD_SCHEDULE_PATH = "/api/dynamics/world/schedule"
WORLD_STATE_PATH = "/api/dynamics/world/autonomy/state"
_ACTION_WINDOW_SECONDS = 86400.0
_MAX_QUERY_CHARS = 80


@dataclass(frozen=True, slots=True)
class ActionSpec:
    name: str
    description: str
    risk: str  # read | internal_write | outward
    needs_query: bool = False


ACTION_SPECS: tuple[ActionSpec, ...] = (
    ActionSpec("read_horizons", "去读一会儿见闻/书（触发一次 Horizons 阅读）", "read"),
    ActionSpec("wiki_search", "查百科，action_query 写成 游戏名|具体词条，不用群聊原话", "read", needs_query=True),
    ActionSpec("take_snapshot", "随手拍一张此刻的小屋/外出照片并存档（不发送）", "internal_write"),
    ActionSpec("reflect", "回顾最近的记忆与立场，写一句自我反思（低频；72h 最小间隔）", "internal_write"),
    ActionSpec("continue_project", "给一个正在进行的创作项目续写下一段（action_query 写这一段的内容）", "internal_write", needs_query=True),
    ActionSpec("plan_tomorrow", "给自己明天的日程加一条小计划（action_query 写想做什么）", "internal_write", needs_query=True),
)
_BY_NAME = {spec.name: spec for spec in ACTION_SPECS}


def _tuning(service: Any) -> dict[str, Any]:
    return getattr(service, "tuning", {}) or {}


def action_count_today(service: Any, persona_id: str, now: float) -> int:
    row = service.scheduler.store.fetchone(
        "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE persona_id = ? AND (action IN ('act','pursue','grow') OR (trigger='growth' AND reason='action_incomplete')) "
        "AND mode = ? AND created_at >= ?",
        (str(persona_id), str(_tuning(service).get("autonomy_mode") or "shadow"), float(now) - _ACTION_WINDOW_SECONDS),
    ) or {}
    return int(row.get("c") or 0)


def action_budget_left(service: Any, persona_id: str, now: float) -> int:
    tuning = _tuning(service)
    if not bool(tuning.get("autonomy_actions_enabled", d.DEFAULT_AUTONOMY_ACTIONS_ENABLED)):
        return 0
    try:
        limit = int(tuning.get("autonomy_actions_daily_limit", d.DEFAULT_AUTONOMY_ACTIONS_DAILY_LIMIT))
    except (TypeError, ValueError):
        limit = d.DEFAULT_AUTONOMY_ACTIONS_DAILY_LIMIT
    if limit <= 0:
        return 0
    return max(0, limit - action_count_today(service, persona_id, now))


def other_writes_allowed(tuning: dict) -> bool:
    return bool(tuning.get("autonomy_actions_write_enabled", d.DEFAULT_AUTONOMY_ACTIONS_WRITE_ENABLED)
                and not tuning.get("autonomy_growth_writes_only")
                and not tuning.get("autonomy_growth_life_writes_only"))


def growth_budget_left(service: Any, persona_id: str, now: float) -> int:
    """Reserve one read-only opportunity inside the rolling cap, including chained growth."""
    left = action_budget_left(service, persona_id, now)
    t = _tuning(service)
    if not (left and t.get("autonomy_growth_writes_only") and t.get("autonomy_agency_enabled")
            and t.get("autonomy_growth_enabled") and t.get("autonomy_actions_write_enabled")
            and t.get("autonomy_mode") == "live"):
        return left
    try:
        limit = int(t.get("autonomy_actions_daily_limit", d.DEFAULT_AUTONOMY_ACTIONS_DAILY_LIMIT))
        reserve = min(3, max(0, int(t.get("autonomy_agency_reserve", 1))))
    except (ValueError, TypeError):
        return left
    if limit < 3 or limit <= reserve:
        return left
    # A completed pursuit or lookup already used the opportunity. Failed or
    # speculative attempts never mint another place beyond the shared cap.
    read = service.scheduler.store.fetchone(
        "SELECT 1 FROM autonomy_cycles WHERE persona_id=? AND mode='live' AND created_at>=? "
        "AND (action='pursue' OR (action='act' AND json_valid(decision_json) AND "
        "json_extract(decision_json,'$.action_name') IN ('read_horizons','wiki_search'))) LIMIT 1",
        (persona_id, now - _ACTION_WINDOW_SECONDS),
    )
    return left if read else left - 1


def action_window(service, pid, now):
    remaining = action_budget_left(service, pid, now)
    return {"remaining": remaining, "growth_remaining": growth_budget_left(service, pid, now),
            "charged_24h": action_count_today(service, pid, now)}


def action_catalog(service: Any, persona_id: str, now: float) -> list[dict[str, Any]]:
    """Only actions currently allowed by risk tier + budget may be offered to the model."""
    if action_budget_left(service, persona_id, now) <= 0:
        return []
    tuning = _tuning(service)
    write_enabled = other_writes_allowed(tuning)
    out: list[dict[str, Any]] = []
    for spec in ACTION_SPECS:
        if spec.risk == "internal_write" and not write_enabled:
            continue
        if spec.risk == "outward":
            continue
        out.append({"name": spec.name, "description": spec.description, "risk": spec.risk,
                    "needs_query": spec.needs_query})
    return out


async def available(service: Any, pid: str, now: float, ws: dict, life: dict) -> tuple[list, set[str]]:
    from . import autonomy_life, growth_context
    from .autonomy_choices import reserve_for_growth

    actions = action_catalog(service, pid, now)
    if actions and reserve_for_growth(service, pid, now, action_budget_left(service, pid, now)):
        actions = []
    if ws.get("reading_block"):
        actions = [a for a in actions if a["name"] != "read_horizons"]
    if any(a["name"] == "wiki_search" for a in actions):
        games = await wiki_games(service)
        actions = [a for a in actions if a["name"] != "wiki_search" or games]
        for item in actions:
            if item["name"] == "wiki_search":
                item["description"] += "；可选游戏 " + "、".join(g["name"] for g in games[:18])
    if service.tuning.get("autonomy_life_enabled"):
        # An existing manuscript has a private, version-checked writing call.
        actions = [a for a in actions if a["name"] != "continue_project"]
    projects = await growth_context.project_menu(service, pid, actions)
    return [*autonomy_life.menu(life), *actions], projects


async def run_selected(service: Any, pid: str, now: float, decision: dict) -> dict:
    result = await execute_action(service, decision["action_name"], pid, now=now,
                                  query=decision.get("action_query", ""), project_id=decision.get("project_id", ""))
    record = {**decision, "action_result": result}
    if not result.get("ok"):
        return {"action": "stay", "reason": "action_failed:" + str(result.get("reason") or "unknown")[:40],
                "decision_json": record}
    await service._adjust_state(pid, {"curiosity": -2.0, "boredom": -3.0}, now)
    try:
        service.scheduler.store.record_audit(actor="autonomy", domain="autonomy",
                                             action=f"act:{result.get('name')}", detail=result, created_at=now)
    except Exception:
        pass
    return {"action": "act", "reason": f"act:{result.get('name')}", "decision_json": record}


async def wiki_games(service: Any) -> list[dict[str, Any]]:
    res = await service._call("GET", GAME_WIKI_SOURCES_PATH)
    if not isinstance(res, dict) or not res.get("ok"):
        return []
    return [g for g in res.get("items") or [] if isinstance(g, dict) and g.get("name") and g.get("game_id")]


async def _search_wiki(service: Any, query: str) -> dict[str, Any]:
    games = await wiki_games(service)
    clean = query.replace("｜", "|").replace("：", "|").replace(":", "|")
    for game in games:
        names = [str(game["game_id"]), str(game["name"]), *str(game.get("aliases_text") or "").split(" / ")]
        for name in sorted(filter(None, names), key=len, reverse=True):
            if not clean.lower().startswith(name.lower()):
                continue
            term = clean[len(name):].lstrip(" |，-").strip()
            if not term or any(c in term for c in "@[]<>/") or any(len(x) >= 6 and x.isdigit() for x in term.split()):
                return {"ok": False, "reason": "invalid_wiki_term"}
            return await service._call("GET", GAME_WIKI_SEARCH_PATH,
                                       query={"game": str(game["game_id"]), "q": term, "limit": 5})
    return {"ok": False, "reason": "unknown_game"}


def _summary(name: str, result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"ok": result is not None}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if name == "reflect":
        return {"insight": plain((result.get("reflection") or {}).get("summary"), 180), "ok": bool(result.get("ok")), "reason": str(result.get("reason") or "")[:60],
                "reflection_id": str((result.get("reflection") or {}).get("reflection_id") or "")[:60]}
    if name == "take_snapshot":
        return {"ok": bool(result.get("ok")), "postcard_id": str(data.get("postcard_id") or "")[:60],
                "has_image": bool(data.get("data_url") or data.get("image_url") or data.get("mime"))}
    if name == "wiki_search":
        items = result.get("hits") or data.get("items") or []
        ok = bool(result.get("ok") and isinstance(items, list) and items)
        excerpts = [
            {"title": plain(hit.get("title"), 60), "snippet": plain(hit.get("snippet") or hit.get("summary")
                                                                    or hit.get("description") or hit.get("excerpt"), 100)}
            for hit in (items[:3] if ok else []) if isinstance(hit, dict) and plain(hit.get("title"), 60)
        ]
        return {"excerpts": excerpts, "ok": ok, "count": len(items) if isinstance(items, list) else 0,
                "reason": "" if ok else result.get("reason") or "no_wiki_hit",
                "top": str(items[0].get("title") or "")[:80] if ok and isinstance(items[0], dict) else ""}
    if name == "read_horizons":
        note = data.get("note") if isinstance(data.get("note"), dict) else {}
        done = data.get("status") == "ok" and (not note or note.get("review_state") == "approved")
        return {"ok": bool(result.get("ok") and done), "status": str(data.get("status") or "")[:40],
                "reason": str(data.get("reason") or ("" if done else "read_unavailable"))[:60],
                "note_id": str(data.get("note_id") or data.get("note", {}).get("note_id") if isinstance(data.get("note"), dict) else data.get("note_id") or "")[:80]}
    if name == "continue_project":
        return {"ok": bool(result.get("ok") and data.get("project_id")), "project_id": data.get("project_id"),
                "title": plain(data.get("title"), 80), "stage": plain(data.get("stage"), 24)}
    return {"ok": bool(result.get("ok"))}


async def execute_action(service: Any, name: str, persona_id: str, *, now: float, query: str = "", project_id: str = "") -> dict[str, Any]:
    """Execute one registered action. Caller has already parsed/validated it against the catalog."""
    spec = _BY_NAME.get(str(name))
    if spec is None:
        return {"ok": False, "reason": "unknown_action"}
    if action_budget_left(service, persona_id, now) <= 0:
        return {"ok": False, "reason": "action_budget_exhausted"}
    tuning = _tuning(service)
    if spec.risk == "internal_write" and not other_writes_allowed(tuning):
        return {"ok": False, "reason": "write_actions_disabled"}
    if spec.risk == "outward" and not bool(tuning.get("autonomy_outward_actions_enabled", False)):
        return {"ok": False, "reason": "outward_actions_disabled"}

    clean_q = plain(query, 800 if name == "continue_project" else _MAX_QUERY_CHARS)
    if spec.needs_query and len(clean_q) < 2:
        return {"ok": False, "reason": "query_required"}
    try:
        if spec.name == "read_horizons":
            res = await service._call("POST", WORLD_HORIZONS_NOTES_PATH, body={
                "persona_id": persona_id, "action": "read_now", "force": False, "autonomous": True,
            })
        elif spec.name == "wiki_search":
            res = await _search_wiki(service, clean_q)
        elif spec.name == "take_snapshot":
            res = await service._call("POST", WORLD_SNAPSHOT_PATH, body={
                "persona_id": persona_id, "shot_hint": clean_q, "save": True,
            })
        elif spec.name == "reflect":
            res = await service._call("POST", MEMORY_GROWTH_REFLECT_PATH, body={
                "persona_id": persona_id, "force": False,
                "provider_id": service._provider_id(speak=False) if hasattr(service, "_provider_id") else "",
            })
        elif spec.name == "continue_project":
            listed = await service._call("GET", WORLD_PROJECTS_PATH, params={"persona_id": persona_id})
            items = ((listed or {}).get("data") or {}).get("items") if isinstance(listed, dict) else None
            active = [p for p in (items or []) if isinstance(p, dict) and str(p.get("status") or "") == "active"]
            if not active:
                return {"ok": False, "reason": "no_active_project", "name": "continue_project"}
            matches = [p for p in active if p.get("persona_id", persona_id) == persona_id
                       and (not project_id or p.get("project_id") == project_id)]
            if len(matches) != 1 or not matches[0].get("project_id"):
                return {"ok": False, "reason": "choose_project", "name": "continue_project"}
            if hasattr(service, "mode") and (service.mode() != "live" or not other_writes_allowed(service.tuning)):
                return {"ok": False, "reason": "mode_changed"}
            project = matches[0]
            res = await service._call("POST", WORLD_PROJECTS_PATH, body={
                "persona_id": persona_id, "action": "write", "project_id": str(project.get("project_id") or ""),
                "title": "续写", "text": clean_q, "expected_revision": project.get("revision"),
            })
        elif spec.name == "plan_tomorrow":
            state_res = await service._call("GET", WORLD_STATE_PATH, params={"persona_id": persona_id})
            tz_name = str((((state_res or {}).get("data") or {}).get("clock") or {}).get("timezone") or "Asia/Shanghai")
            try:
                zone = ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError):
                zone = None
            if not other_writes_allowed(_tuning(service)):
                return {"ok": False, "reason": "write_actions_disabled"}
            when = datetime.fromtimestamp(now, zone) if zone is not None else datetime.fromtimestamp(now)
            tomorrow = (when + timedelta(days=1)).strftime("%Y-%m-%d")
            res = await service._call("POST", WORLD_SCHEDULE_PATH, body={
                "persona_id": persona_id, "action": "upsert",
                "item": {"date": tomorrow, "activity": clean_q[:80], "start_label": "10:00", "end_label": "10:30"},
            })
        else:
            return {"ok": False, "reason": "unknown_action"}
    except Exception as exc:
        return {"ok": False, "reason": f"exception:{type(exc).__name__}"}
    summary = _summary(spec.name, res)
    summary["name"] = spec.name
    summary["risk"] = spec.risk
    if res is None:
        summary["ok"] = False
        summary["reason"] = "route_missing_or_failed"
    return summary


async def pursue(service: Any, persona_id: str, thread: dict[str, Any], *, now: float) -> dict[str, Any]:
    """Progress requires an actual approved reading, never just the model's motivation."""
    if action_budget_left(service, persona_id, now) <= 0:
        return {"ok": False, "reason": "action_budget_exhausted"}
    candidate = thread.get("next_read") or {}
    response = await service._call("POST", WORLD_HORIZONS_NOTES_PATH, body={
        "persona_id": persona_id, "action": "read_now", "force": False, "autonomous": True,
        "thread_id": thread["thread_id"], "candidate_id": str(candidate.get("candidate_id") or ""),
    })
    summary = _summary("read_horizons", response)
    if not summary.get("ok"):
        return summary
    note = (response.get("data") or {}).get("note") or {}
    if note.get("review_state") != "approved" or not note.get("note_id"):
        return {**summary, "ok": False, "reason": "no_approved_note"}
    if not candidate.get("candidate_id") or note.get("candidate_id") != candidate["candidate_id"] or note.get("persona_id") != persona_id:
        return {**summary, "ok": False, "reason": "unrelated_material"}
    advanced = await service._call("POST", "/api/dynamics/world/autonomy/threads", body={
        "action": "advance", "persona_id": persona_id, "thread_id": thread["thread_id"], "stage": "pursue",
        "note": str(note.get("digest") or note.get("title") or "")[:220], "evidence_ref": note["note_id"], "heat_delta": 0.1,
    })
    if not (advanced or {}).get("ok"):
        return {**summary, "ok": False, "reason": "advance_failed"}
    return {**summary, "watch_mode": str(note.get("watch_mode") or "metadata_only")}
