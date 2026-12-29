"""Core Web API host, SDK capabilities/slots endpoints, and AstrBot exact-route mounting."""

from __future__ import annotations

import inspect
import logging
import math
import mimetypes
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .api_autonomy import register_autonomy_routes
from .api_mount import (
    ASTRBOT_PLUGIN_NAME,
    astrbot_plugin_page_url,
    astrbot_route_for,
    mount_core_routes_on_astrbot,
    safe_resolve_file,
    wrap_json,
)
from .sdk import DynamicsHub, ExtensionHandle
from .sdk.config_schema import _coerce_bool
from .sdk.gateway import sanitize_error_text
from .services import CoreDialogueScheduler
from .services.admin_ops import (
    apply_preset,
    build_decision_feed,
    build_health_snapshot,
    build_session_graph,
    compute_config_warnings,
    copy_group_profile,
    export_core_config,
    import_core_config,
    list_host_providers,
    list_presets,
    load_conf_schema,
    load_group_profiles,
    run_dry_run,
    save_group_profile,
    shadow_go_live,
    toggle_group_scope,
    validate_outreach_attachments,
)
from .services.autonomy_service import AutonomyService
from .services.commands import build_commands_catalog
from .services.console_ops import (
    build_group_matrix,
    get_config_schema_manager,
    load_full_core_config,
    reset_full_core_config,
    run_peek_context,
    run_turn_replay,
    save_full_core_config,
)
from .services.decision_replay import (
    export_decision_snapshots,
    get_decision_snapshot_detail,
    label_decision_snapshot_op,
    query_decision_snapshots,
)
from .services.graph_review import bind_graph_review, group_scope
from .services.release_info import runtime_build
from .store import CoreSessionStore, TokenUsageStore
from .store.participation_archive import read_archive

logger = logging.getLogger("chat_dynamics.api")

WEB_DIST_DIR = Path(__file__).resolve().parent / "web_dist"

__all__ = ["ASTRBOT_PLUGIN_NAME", "CoreWebHost", "WEB_DIST_DIR", "astrbot_plugin_page_url", "astrbot_route_for"]


class CoreWebHost:
    """Hosts unified `/api/dynamics/*` routes on AstrBot (`/api/plug/<plugin>/...`) and standalone dev."""

    def __init__(
        self,
        *,
        handle: ExtensionHandle,
        scheduler: CoreDialogueScheduler,
        store: CoreSessionStore,
        web_dist: Path | None = None,
        context: Any = None,
        token_store: TokenUsageStore | None = None,
    ) -> None:
        self.handle = handle
        self.hub: DynamicsHub = handle.hub
        self.scheduler = scheduler
        self.store = store
        self.token_store = token_store if token_store is not None else TokenUsageStore(store)
        self.context = context
        self.web_dist = Path(web_dist) if web_dist is not None else WEB_DIST_DIR
        self._mounted_astrbot_keys: set[tuple[str, str]] = set()
        self._unsub_route_listener: Callable[[], None] | None = None
        self.autonomy = AutonomyService(self.scheduler, handle=self.handle)
        self.scheduler.autonomy_service = self.autonomy
        self._register_routes()

    def _register_routes(self) -> None:
        from .services.operations_api import bind_operations
        from .services.profile_copy import bind as bind_profile_copy

        bind_profile_copy(self)
        bind_graph_review(self)
        from .services.snapshot_privacy import export_full

        self.handle.register_api("POST", "/api/dynamics/core/decision-snapshots/export-content",
                                 lambda body=None, **_: export_full(self, body), summary="单会话确认导出带原文的决策快照")
        bind_operations(self)
        self.handle.register_official_tab(
            "core", "群间核心", icon="activity", order=10, api_prefix="/api/dynamics/core"
        )
        self.handle.register_api("GET", "/api/dynamics/capabilities", self.get_capabilities, summary="查询已注册插件、面板标签与静态挂载")
        self.handle.register_api("GET", "/api/dynamics/slots", self.get_slots, summary="查询可替换策略插槽与健康状态")
        self.handle.register_api("POST", "/api/dynamics/slots", self.post_slots, summary="切换策略插槽生效提供者")

        self.handle.register_api("GET", "/api/dynamics/core/overview", self.get_overview, summary="群间核心调度总览")
        self.handle.register_api("GET", "/api/dynamics/core/sessions", self.get_sessions, summary="查询活跃会话列表")
        self.handle.register_api("GET", "/api/dynamics/core/session", self.get_session, summary="查询单个会话详情与对话图")
        self.handle.register_api("POST", "/api/dynamics/core/session/cooldown", self.post_cooldown, summary="设置或解除会话冷却")
        self.handle.register_api("POST", "/api/dynamics/core/session/reset", self.post_reset, summary="重置会话状态与对话图")
        self.handle.register_api("POST", "/api/dynamics/core/session/flush", self.post_flush, summary="手动触发会话碎发队列出队")
        self.handle.register_api("POST", "/api/dynamics/core/session/toggle", self.post_session_toggle, summary="一键开关指定群接管状态")
        self.handle.register_api("GET", "/api/dynamics/core/group_profiles", self.get_group_profiles, summary="读取按群差异化调度画像")
        self.handle.register_api("POST", "/api/dynamics/core/group_profile", self.post_group_profile, summary="保存或清除单群调度画像")
        self.handle.register_api("POST", "/api/dynamics/core/group_profile/copy", self.post_group_profile_copy, summary="复制单群调度画像到其他群")
        self.handle.register_api("POST", "/api/dynamics/core/shadow_go_live", self.post_shadow_go_live, summary="观察模式一键转正上线")
        self.handle.register_api("GET", "/api/dynamics/core/presets", self.get_presets, summary="读取推荐调度预设列表")
        self.handle.register_api("POST", "/api/dynamics/core/preset/apply", self.post_preset_apply, summary="应用推荐调度预设")
        self.handle.register_api("GET", "/api/dynamics/core/decisions", self.get_decisions, summary="查询参与决策与轮次轨迹日志")
        self.handle.register_api("GET", "/api/dynamics/core/decision-snapshots", self.get_decision_snapshots, summary="查询可复现决策快照列表")
        self.handle.register_api("GET", "/api/dynamics/core/decision-snapshot", self.get_decision_snapshot, summary="查询单条决策快照完整上下文")
        self.handle.register_api("POST", "/api/dynamics/core/decision-snapshots/label", self.post_decision_snapshot_label, summary="对决策快照进行沉默/接话标注")
        self.handle.register_api("GET", "/api/dynamics/core/decision-snapshots/export", self.get_decision_snapshots_export, summary="导出已标注或筛选后的决策快照")
        self.handle.register_api("GET", "/api/dynamics/core/graph", self.get_graph, summary="查询会话对话图与话题聚类")
        self.handle.register_api("GET", "/api/dynamics/core/matrix", self.get_matrix, summary="查询多群运行状态总控矩阵")
        self.handle.register_api("POST", "/api/dynamics/core/replay", self.post_replay, summary="决策与分段节奏 A/B 回放沙盒")
        self.handle.register_api("POST", "/api/dynamics/core/peek_context", self.post_peek_context, summary="透视回复上下文注入块与 Token 占比")
        self.handle.register_api("POST", "/api/dynamics/core/dry_run", self.post_dry_run, summary="参与决策与分段节奏干跑沙盒")
        self.handle.register_api("GET", "/api/dynamics/core/providers", self.get_providers, summary="查询宿主可用 Chat/Decision/Rerank/Embedding/STT 模型")
        self.handle.register_api("GET", "/api/dynamics/core/health", self.get_health, summary="查询运行时健康状态与并发预算详情")
        self.handle.register_api("GET", "/api/dynamics/core/audit", self.get_audit, summary="查询后台管理操作审计日志")
        self.handle.register_api("POST", "/api/dynamics/core/audit", self.post_audit, summary="写入后台管理操作审计记录")
        self.handle.register_api("GET", "/api/dynamics/core/tokens", self.get_tokens, summary="查询全系列 Token 用量统计与趋势")
        self.handle.register_api("POST", "/api/dynamics/core/tokens/reset", self.post_tokens_reset, summary="清空历史 Token 用量统计")
        self.handle.register_api("GET", "/api/dynamics/core/commands", self.get_commands, summary="查询已注册群聊指令与 LLM 工具一览")
        self.handle.register_api("POST", "/api/dynamics/core/outreach/dispatch", self.post_outreach_dispatch, summary="通过核心冷却与配额安全投递主动外联")
        self.handle.register_api("GET", "/api/dynamics/core/config", self.get_config, summary="读取群间核心生效配置")
        self.handle.register_api("POST", "/api/dynamics/core/config", self.post_config, summary="更新并保存群间核心配置")
        self.handle.register_api("POST", "/api/dynamics/core/config/reset", self.post_config_reset, summary="重置群间核心配置为默认值")
        self.handle.register_api("GET", "/api/dynamics/core/config/export", self.get_config_export, summary="导出群间核心配置与群画像备份")
        self.handle.register_api("POST", "/api/dynamics/core/config/import", self.post_config_import, summary="导入并恢复群间核心配置备份")
        register_autonomy_routes(self)

    # ---- SDK Unified Endpoints ----

    def get_capabilities(self, **_kwargs: Any) -> dict[str, Any]:
        return self.hub.get_capabilities_payload()

    def get_slots(self, **_kwargs: Any) -> dict[str, Any]:
        return self.hub.get_slots_payload()

    def post_slots(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        slot_id = payload.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise ValueError("'slot_id' must be a non-empty string.")
        if "active" not in payload:
            raise ValueError("'active' is required.")
        with self.hub.slots.selection_change(), self.store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            result = self.hub.update_slot(slot_id.strip(), payload["active"])
            self.store.save_slot_selection(slot_id.strip(), result["slot"]["active"])
            self.record_audit("admin", "slots", "update_slot", {"slot_id": slot_id.strip(), "active": result["slot"]["active"]})
        return result

    def record_audit(self, actor: str, domain: str, action: str, detail: Any = None) -> dict[str, Any]:
        return self.store.record_audit(actor=actor, domain=domain, action=action, detail=detail)

    # ---- Core Endpoints ----

    def get_overview(self, **_kwargs: Any) -> dict[str, Any]:
        return {**self.scheduler.overview_snapshot(), **self.token_store.today_summary(), "build": runtime_build()}

    def get_sessions(self, **_kwargs: Any) -> dict[str, Any]:
        items = self.scheduler.list_sessions()
        return {"items": items, "total": len(items)}

    def get_session(self, query: dict[str, Any] | None = None, umo: str = "", **_kwargs: Any) -> dict[str, Any]:
        key = str(umo or (query or {}).get("umo") or "").strip()
        if not key:
            raise ValueError("Query parameter 'umo' is required.")
        return self.scheduler.get_session_detail(key)

    async def post_cooldown(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        try:
            seconds = float(payload.get("seconds", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("'seconds' must be a number.") from exc
        if not math.isfinite(seconds) or seconds < 0 or seconds > 86400:
            raise ValueError("'seconds' must be between 0 and 86400.")
        return {"session": await self.scheduler.set_cooldown(umo, seconds)}

    async def post_reset(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        await self.scheduler.reset_session(umo)
        self.record_audit("admin", "core", "reset_session", {"umo": umo})
        return {"ok": True, "umo": umo}

    async def post_flush(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' is required.")
        user_id = str(payload.get("user_id") or "").strip()
        flushed = await self.scheduler.debounce.flush_session(umo, user_id=user_id)
        return {"ok": True, "umo": umo, "flushed_slots": flushed}

    def post_session_toggle(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        enabled = _coerce_bool(payload.get("enabled", True), True)
        res = toggle_group_scope(self.scheduler, str(payload.get("group_id") or ""), enabled, umo=str(payload.get("umo") or ""))
        self.record_audit("admin", "core", "toggle_group", {"group_id": res["group_id"], "enabled": res["enabled"]})
        return res

    def get_group_profiles(self, **_kwargs: Any) -> dict[str, Any]:
        profiles = load_group_profiles(self.scheduler)
        return {"profiles": profiles, "total": len(profiles)}

    def post_group_profile(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        clear = _coerce_bool(payload.get("clear", False), False)
        raw_ck = payload.get("clear_keys")
        clear_keys = [str(k).strip() for k in raw_ck if str(k).strip()] if isinstance(raw_ck, list) else None
        res = save_group_profile(
            self.scheduler,
            str(payload.get("group_id") or ""),
            umo=str(payload.get("umo") or ""), presence_knob=payload.get("presence_knob"),
            debounce_seconds=payload.get("debounce_seconds"),
            shadow_mode=payload.get("shadow_mode"),
            clear=clear,
            clear_keys=clear_keys,
        )
        self.record_audit("admin", "core", "clear_group_profile" if clear else "save_group_profile", {"group_id": res["group_id"]})
        return res

    def post_group_profile_copy(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = copy_group_profile(
            self.scheduler,
            str(payload.get("source_group_id") or ""),
            payload.get("target_group_ids") if isinstance(payload.get("target_group_ids"), list) else [],
        )
        self.record_audit("admin", "core", "copy_group_profile", {"source": res["source_group_id"], "targets": res["copied_to"]})
        return res

    def post_shadow_go_live(self, **_kwargs: Any) -> dict[str, Any]:
        res = shadow_go_live(self.scheduler)
        self.record_audit("admin", "core", "shadow_go_live", {"shadow_mode": False})
        return res

    def get_presets(self, **_kwargs: Any) -> dict[str, Any]:
        return {"items": list_presets()}

    def post_preset_apply(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = apply_preset(self.scheduler, str(payload.get("preset_id") or ""))
        self.record_audit("admin", "core", "apply_preset", {"preset_id": res["preset_id"]})
        return res

    def get_decisions(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        return build_decision_feed(
            self.scheduler,
            umo=str(q.get("umo") or "").strip(),
            action=str(q.get("action") or "").strip(),
            limit=limit,
        )

    def get_decision_snapshots(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        return query_decision_snapshots(
            self.scheduler,
            umo=str(q.get("umo") or "").strip(),
            action=str(q.get("action") or "").strip(),
            label=str(q.get("label") or "").strip(),
            limit=limit,
        )

    def get_decision_snapshot(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        did = q.get("decision_id") if q.get("decision_id") is not None else q.get("id")
        return get_decision_snapshot_detail(self.scheduler, did)

    def post_decision_snapshot_label(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        res = label_decision_snapshot_op(self.scheduler, payload)
        snap = res["snapshot"]
        self.record_audit("admin", "core", "label_decision_snapshot", {"decision_id": snap["decision_id"], "label": snap["label"]})
        return res

    def get_decision_snapshots_export(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 500))
        except (TypeError, ValueError):
            limit = 500
        if _coerce_bool(q.get("anonymous_only", False), False):
            scope, = group_scope(str(q.get("umo") or "").strip())
            return read_archive(self.store, scope, action=str(q.get("action") or "").strip(),
                                label=str(q.get("label") or "").strip(), limit=max(1, min(limit, 2000)))
        return export_decision_snapshots(
            self.scheduler,
            umo=str(q.get("umo") or "").strip(),
            action=str(q.get("action") or "").strip(),
            label=str(q.get("label") or "").strip(),
            labeled_only=_coerce_bool(q.get("labeled_only", False), False),
            limit=limit,
        )

    def get_graph(self, query: dict[str, Any] | None = None, umo: str = "", **_kwargs: Any) -> dict[str, Any]:
        key = str(umo or (query or {}).get("umo") or "").strip()
        if not key:
            raise ValueError("Query parameter 'umo' is required.")
        return build_session_graph(self.scheduler, key)

    def get_matrix(self, **_kwargs: Any) -> dict[str, Any]:
        return build_group_matrix(self.scheduler)

    async def post_replay(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_turn_replay(self.scheduler, body if isinstance(body, dict) else {})

    async def post_peek_context(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_peek_context(self.scheduler, body if isinstance(body, dict) else {})

    async def post_dry_run(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return await run_dry_run(self.scheduler, body if isinstance(body, dict) else {})

    def get_providers(self, **_kwargs: Any) -> dict[str, Any]:
        return list_host_providers(self.context)

    def get_health(self, **_kwargs: Any) -> dict[str, Any]:
        return build_health_snapshot(self.scheduler)

    def get_audit(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        try:
            limit = int(q.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        items = self.store.list_audit(domain=str(q.get("domain") or "").strip(), limit=limit)
        return {"items": items, "total": len(items)}

    def post_audit(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        entry = self.record_audit(
            actor=str(payload.get("actor") or "admin"),
            domain=str(payload.get("domain") or "core"),
            action=str(payload.get("action") or ""),
            detail=payload.get("detail"),
        )
        return {"ok": True, "entry": entry}

    def get_tokens(self, query: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        q = query or {}
        caps = self.hub.get_capabilities_payload().get("plugins", [])
        titles = {str(p["plugin_id"]): str(p.get("title") or p["plugin_id"]) for p in caps}
        return self.token_store.query_stats(
            range_key=str(q.get("range") or "24h").strip(),
            plugin_id=str(q.get("plugin_id") or "").strip(),
            umo=str(q.get("umo") or "").strip(),
            plugin_titles=titles,
        )

    def post_tokens_reset(self, **_kwargs: Any) -> dict[str, Any]:
        deleted = self.token_store.reset()
        self.record_audit("admin", "core", "reset_tokens", {"deleted": deleted})
        return {"ok": True, "deleted": deleted}

    def get_commands(self, **_kwargs: Any) -> dict[str, Any]:
        return build_commands_catalog(self.hub, self.context)

    async def post_outreach_dispatch(
        self, body: dict[str, Any] | None = None, *, before_segment: Any = None,
        before_group_segment: Any = None, **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("'umo' 不能为空。")
        attachments = validate_outreach_attachments(self.scheduler, payload.get("attachments"))
        # Only an in-process SDK call can supply this callback. Never take it from the wire.
        guard: dict[str, Any] = {}
        if callable(before_segment):
            async def still_current() -> bool:
                if not await before_segment():
                    return False
                session = self.scheduler._sessions.get(umo)
                if (not session or not session.is_private or session.group_id or self.scheduler._segment_sender is None
                        or session.cooldown_until > time.time()):
                    return False
                if session.persona_id != (payload.get("persona_id") or ""):
                    return False
                return self.scheduler.config.is_scope_enabled("", is_private=True) and not self.scheduler.is_shadow_mode_for("")

            guard["before_segment"] = still_current
        elif callable(before_group_segment):
            # Keep group subscriptions separate from private follow-up admission.
            # Core also rechecks takeover and shadow mode using the full UMO.
            gid = str(payload.get("group_id") or "")

            async def group_current() -> bool:
                if not gid or not await before_group_segment():
                    return False
                session = self.scheduler._sessions.get(umo)
                return bool(session and not session.is_private and session.group_id == gid
                            and session.umo == umo and self.scheduler._segment_sender is not None)

            guard["before_segment"] = group_current
        reason = str(payload.get("reason") or "manual_outreach")
        audit = {"umo": umo}
        if reason.startswith("world_highlight:") and payload.get("business_id"):
            audit["business_id"] = str(payload["business_id"])[:128]
            guard["metadata"] = {"business_id": audit["business_id"]}
        from .services.platform_send import DeliveryUncertain

        try:
            res = await self.scheduler.send_proactive_outreach(
                umo=umo,
                text=str(payload.get("text") or ""),
                group_id=str(payload.get("group_id") or ""),
                persona_id=str(payload.get("persona_id") or ""),
                reason=reason,
                attachments=attachments,
                **guard,
            )
        except DeliveryUncertain:
            self.record_audit("admin", "core", "outreach_dispatch", {**audit, "sent": None, "reason": "uncertain"})
            raise
        self.record_audit("admin", "core", "outreach_dispatch", {**audit, "sent": res["sent"], "reason": res["reason"]})
        return res

    def get_config(self, **_kwargs: Any) -> dict[str, Any]:
        mgr = get_config_schema_manager()
        full_cfg = load_full_core_config(self.scheduler)
        return {
            **mgr.to_api_payload(full_cfg),
            "schema": load_conf_schema(),
            "group_profiles": load_group_profiles(self.scheduler),
            "warnings": compute_config_warnings(self.scheduler.config, full_cfg),
        }

    def post_config(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        raw = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        updated = save_full_core_config(
            self.scheduler, raw,
            audit=lambda: self.record_audit("admin", "core", "update_config", {"keys": sorted(raw.keys())}),
        )
        mgr = get_config_schema_manager()
        return {
            **mgr.to_api_payload(updated),
            "warnings": compute_config_warnings(self.scheduler.config, updated),
        }

    def post_config_reset(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        group_id = str(payload.get("group_id") or "").strip() or None
        include_profiles = _coerce_bool(payload.get("include_profiles", False), False)
        res = reset_full_core_config(
            self.scheduler, group_id=group_id, include_profiles=include_profiles,
            audit=lambda: self.record_audit("admin", "core", "reset_config", {
                "group_id": group_id or "all", "include_profiles": include_profiles,
            }),
        )
        return res

    def get_config_export(self, **_kwargs: Any) -> dict[str, Any]:
        base = export_core_config(self.scheduler)
        base["config"] = load_full_core_config(self.scheduler)
        return base

    def post_config_import(self, body: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        if isinstance(payload.get("config"), dict):
            self.model_center.protect(payload["config"])
        def audit():
            count = len(self.store.get_kv("group_profiles", {}))
            self.record_audit("admin", "core", "import_config", {"profile_count": count})

        res = import_core_config(self.scheduler, payload, audit=audit)
        res.update(get_config_schema_manager().to_api_payload(load_full_core_config(self.scheduler)))
        return res

    # ---- HTTP Dispatch & Standalone Static Serving ----

    async def dispatch_http(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch an HTTP API request through `hub.panel` with clean status mapping."""
        route = self.hub.panel.resolve_route(method, path)
        if route is None:
            return 404, {"error": f"Route not found: {method.upper()} {path}"}
        try:
            sig = inspect.signature(route.handler)
            kwargs: dict[str, Any] = {}
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_varkw or "body" in sig.parameters:
                kwargs["body"] = body or {}
            if has_varkw or "query" in sig.parameters:
                kwargs["query"] = query or {}
            res = route.handler(**kwargs)
            if inspect.isawaitable(res):
                res = await res
            return 200, res if isinstance(res, dict) else {"data": res}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except KeyError as exc:
            return 404, {"error": str(exc).strip("'\"")}
        except Exception as exc:
            logger.exception("Unhandled error in %s %s", method.upper(), path)
            return 500, {"error": f"{type(exc).__name__}: {sanitize_error_text(str(exc))}"}

    def resolve_static_asset(self, url_path: str) -> tuple[Path, str] | None:
        """Resolve static file from registered mounts or Core SPA (`web_dist/`) for standalone/dev hosts."""
        clean = "/" + (url_path or "").strip().lstrip("/")
        mounts = self.hub.panel.list_static_mounts()
        for prefix in sorted(mounts, key=len, reverse=True):
            if clean == prefix or clean.startswith(prefix + "/"):
                rel = clean[len(prefix) :].lstrip("/") or "index.html"
                file_path = safe_resolve_file(Path(mounts[prefix]), rel)
                if file_path is not None:
                    mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
                    return file_path, mime
                return None

        if clean.startswith("/static/dynamics/") or (url_path or "").startswith("plugin-page://"):
            return None
        if not self.web_dist.exists():
            return None
        rel = clean.lstrip("/") or "index.html"
        target = safe_resolve_file(self.web_dist, rel)
        if target is None and "." not in Path(rel).name:
            target = safe_resolve_file(self.web_dist, "index.html")
        if target is None:
            return None
        mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return target, mime

    @staticmethod
    def _wrap_json(status: int, data: dict[str, Any]) -> Any:
        return wrap_json(status, data)

    def mount_on_astrbot(self, context: Any) -> bool:
        """Mount exact-match routes on AstrBot's `/api/plug/<plugin_name>/...` router via `add_route_listener`."""
        return mount_core_routes_on_astrbot(self, context)

    def unmount(self) -> None:
        if self._unsub_route_listener is not None:
            self._unsub_route_listener()
            self._unsub_route_listener = None
        self.hub.panel.set_static_url_builder(None)
        self._mounted_astrbot_keys.clear()
