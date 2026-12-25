"""Core autonomy REST endpoints + the new 'autonomy' official SPA tab."""

from __future__ import annotations

import json
import time
from typing import Any

from .services import autonomy_life, growth_context
from .services.autonomy_group_profile import feedback_counts, profile_for, profile_view
from .services.console_ops import save_full_core_config

AUTONOMY_LABELS = ("should_send", "should_not_send", "bad_timing", "bad_content", "good_silence")


def _args(*, params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
          body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for src in (params, query, body, kwargs):
        if isinstance(src, dict):
            out.update(src)
    return out


def register_autonomy_routes(host: Any) -> None:
    """Register /api/dynamics/core/autonomy/* on the CoreWebHost (called from api.py)."""
    scheduler = host.scheduler
    handle = host.handle
    service = getattr(host, "autonomy", None)
    repo = service.repo if service is not None else None
    store = scheduler.store
    handle.register_official_tab("autonomy", "群间自主", icon="activity", order=15, api_prefix="/api/dynamics/core")

    async def overview(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                       body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        personas = []
        if service is not None:
            for pid in service._collect_personas(""):
                rt = repo.runtime(pid)
                latest = (repo.list_cycles(pid, limit=1).get("items") or [None])[0]
                life = autonomy_life.overview(await autonomy_life.load(service, pid))
                life.update(sharing=autonomy_life.sharing(service), gap=autonomy_life.policy(service)["gap"])
                personas.append({"persona_id": pid, "life": life, "rooms": sorted(growth_context.rooms(service, pid)),
                                 "next_due_at": rt.get("next_due_at", 0.0),
                                 "last_cycle_at": rt.get("last_cycle_at", 0.0), "latest_cycle": latest})
        stats = {f"outcomes_{kind}": count for kind, count in feedback_counts(store).items()}
        stats["speak_live"] = stats["outcomes_sent"]
        for name, sql in (
            ("cycles", "SELECT COUNT(*) AS c FROM autonomy_cycles"),
            ("cycles_24h", "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE created_at >= ?"),
            ("speak_shadow", "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE action = 'speak' AND mode = 'shadow'"),
            ("labelled", "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE label != ''"),
            ("invalid_24h", "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE created_at>=? AND reason IN ('invalid_decision','invalid_growth_json','invalid_choice','unsupported_operation')"),
            ("errors_24h", "SELECT COUNT(*) AS c FROM autonomy_cycles WHERE created_at>=? AND reason IN ('provider_error','postscript_provider_error','cycle_error','world_unavailable','growth_error','growth_provider_error','action_incomplete','life_unconfirmed','life_provider_error')"),
        ):
            args = (time.time() - 86400.0,) if name.endswith("_24h") else ()
            stats[name] = int((store.fetchone(sql, args) or {}).get("c") or 0)
        recent = repo.list_cycles(limit=8).get("items", []) if repo is not None else []
        group_profiles = []
        if repo is not None:
            now = time.time()
            for raw in repo.list_group_profiles():
                tz = str(raw.get("timezone") or "Asia/Shanghai")
                profile = profile_for(scheduler, repo, str(raw["umo"]), now=now, tz_name=tz)
                group_profiles.append(profile_view(profile, now=now, tz_name=tz))
        tuning = scheduler.runtime_tuning
        return {"mode": service.mode() if service is not None else "off", "personas": personas, "stats": stats,
                "life_settings": {"enabled": bool(tuning.get("autonomy_life_enabled")),
                                  "share": bool(tuning.get("autonomy_life_sharing_enabled")),
                                  "limited": bool(tuning.get("autonomy_growth_life_writes_only")),
                                  "limit": int(tuning.get("autonomy_life_daily_limit", 6)),
                                  "gap": int(tuning.get("autonomy_life_min_gap_minutes", 90))},
                "recent_cycles": recent, "labels": list(AUTONOMY_LABELS), "group_profiles": group_profiles,
                "growth": {"enabled": bool(scheduler.runtime_tuning.get("autonomy_growth_enabled")),
                           "agency": bool(scheduler.runtime_tuning.get("autonomy_agency_enabled")),
                           "steps": int(scheduler.runtime_tuning.get("autonomy_agency_steps", 2)),
                           "reserve": int(scheduler.runtime_tuning.get("autonomy_agency_reserve", 1)),
                           "limited": bool(scheduler.runtime_tuning.get("autonomy_growth_writes_only")),
                           "writes": bool(scheduler.runtime_tuning.get("autonomy_actions_write_enabled")),
                           "actions": bool(scheduler.runtime_tuning.get("autonomy_actions_enabled", True)),
                           "interval": int(scheduler.runtime_tuning.get("autonomy_growth_interval_hours", 4))}}

    async def list_cycles(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                          body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        pid = str(a.get("persona_id") or "").strip()
        limit = max(1, min(200, int(a.get("limit") or 50)))
        offset = max(0, int(a.get("offset") or 0))
        return repo.list_cycles(pid, limit=limit, offset=offset)

    async def get_cycle(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                        body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        cid = str(a.get("cycle_id") or "").strip()
        cyc = repo.get_cycle(cid)
        if cyc is None:
            raise ValueError(f"Unknown autonomy cycle: {cid}")
        return {"cycle": cyc}

    async def label(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                    body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        cid = str(a.get("cycle_id") or "").strip()
        lab = str(a.get("label") or "").strip()
        if lab and lab not in AUTONOMY_LABELS:
            raise ValueError("Invalid autonomy label.")
        cyc = repo.label_cycle(cid, lab, str(a.get("note") or ""))
        if cyc is None:
            raise ValueError(f"Unknown autonomy cycle: {cid}")
        if getattr(host, "record_audit", None):
            host.record_audit("admin", "autonomy", "label_cycle", {"cycle_id": cid, "label": lab})
        return {"cycle": cyc}

    async def export(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                     body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        pid = str(a.get("persona_id") or "").strip()
        items = repo.export_cycles(pid, limit=int(a.get("limit") or 500), mode=str(a.get("mode") or ""))
        lines = [json.dumps(it, ensure_ascii=False) for it in items]
        return {"items": items, "jsonl": "\n".join(lines), "count": len(items)}

    async def set_mode(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                       body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        mode = str(a.get("mode") or "").strip().lower()
        if mode not in {"off", "shadow", "live"}:
            raise ValueError("mode must be off/shadow/live")
        updated = save_full_core_config(scheduler, {"autonomy_mode": mode})
        if getattr(host, "record_audit", None):
            host.record_audit("admin", "autonomy", "set_mode", {"mode": mode})
        return {"mode": mode, "config": updated}

    async def run_now(params: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                      body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        a = _args(params=params, query=query, body=body, **kwargs)
        if service is None:
            raise ValueError("Autonomy service is not available.")
        pid = str(a.get("persona_id") or "").strip()
        if not pid:
            raise ValueError("请选择要运行的角色")
        if "mode" in a and a["mode"] != service.mode():
            raise ValueError("运行模式已变更，请刷新后重试")
        if "rooms" in a and a["rooms"] != sorted(growth_context.rooms(service, pid)):
            raise ValueError("角色可参与的群聊已变更，请刷新后重试")
        res = await service.step(force=True, only_persona=pid)
        if getattr(host, "record_audit", None):
            host.record_audit("admin", "autonomy", "run_now", {"persona_id": pid, "ran": res.get("ran", []),
                                                                "postscripts": res.get("postscripts", [])})
        latest = repo.list_cycles(pid, limit=1).get("items", []) if res.get("ran") else []
        return {"result": res, "latest_cycle": latest[0] if latest else None}

    for method, path, fn, summary in (
        ("GET", "/api/dynamics/core/autonomy/overview", overview, "自主性总览与统计"),
        ("GET", "/api/dynamics/core/autonomy/cycles", list_cycles, "分页查询自主周期日志"),
        ("GET", "/api/dynamics/core/autonomy/cycle", get_cycle, "查询单个自主周期"),
        ("POST", "/api/dynamics/core/autonomy/label", label, "给影子周期打标签"),
        ("GET", "/api/dynamics/core/autonomy/export", export, "导出影子数据集"),
        ("POST", "/api/dynamics/core/autonomy/mode", set_mode, "切换自主模式 off/shadow/live"),
        ("POST", "/api/dynamics/core/autonomy/run_now", run_now, "立即跑一次该人格的自主周期（调试）"),
    ):
        handle.register_api(method, path, fn, summary=summary)
