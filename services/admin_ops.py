"""Admin operations, presets, per-group profiles, dry-run sandbox, and diagnostics for Core UI."""

from __future__ import annotations

import ipaddress
import json
import math
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import scope
from ..defaults import DEFAULT_DEBOUNCE_SECONDS
from ..models import CoreConfig, DecisionInput, GroupChatMode, RoomTelemetrics, RoutingResult
from ..sdk.config_schema import _coerce_bool
from .host_adapter import collect_host_providers
from .platform_send import receipt_health
from .recipient_route import recipient_summary
from .scheduler import CoreDialogueScheduler
from .threadlm_route import status as threadlm_status

_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "_conf_schema.json"
_ALLOWED_OUTREACH_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_MAX_OUTREACH_ATTACHMENTS = 5

CORE_PRESETS: dict[str, dict[str, Any]] = {
    "quiet": {
        "preset_id": "quiet", "title": "静默旁听",
        "description": "仅在明确 @ 或直接引用回复时开口，适合刚接入新群观察节奏。",
        "config": {"presence_knob": "ghost", "shadow_mode": False, "debounce_seconds": 4.5},
    },
    "balanced": {
        "preset_id": "balanced", "title": "懂事平衡（推荐）",
        "description": "按场合与对话图自然参与，兼顾存在感与群聊礼仪。",
        "config": {"presence_knob": "sensible", "shadow_mode": False, "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS},
    },
    "lively": {
        "preset_id": "lively", "title": "活跃接梗",
        "description": "更积极地参与公开话题、接梗与互动，缩短防抖等待。",
        "config": {"presence_knob": "lively", "shadow_mode": False, "debounce_seconds": 2.5},
    },
    "shadow": {
        "preset_id": "shadow", "title": "仅观察演练",
        "description": "保持完整对话图与参与决策日志记录，但不发送任何回复。",
        "config": {"shadow_mode": True},
    },
}


def load_conf_schema() -> dict[str, Any]:
    try:
        return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def compute_config_warnings(cfg: CoreConfig, full: dict | None = None) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    if full and full.get("debounce_max_cap", 10) < max(full.get("debounce_seconds", 2), full.get("debounce_extended_cooldown", 5)):
        warnings.append({"code": "debounce_cap", "level": "info",
                         "message": f"基础或补充等待超过合并上限，本批最长等待 {full['debounce_max_cap']:g} 秒。"})
    if not cfg.enable:
        warnings.append({"code": "disabled", "level": "warning", "message": "群间核心当前已关闭，不会处理任何群聊消息。"})
    if cfg.enable and not cfg.takeover_all and not cfg.takeover_groups:
        warnings.append({"code": "empty_scope", "level": "warning", "message": "未开启全部群且指定群列表为空，当前不接管任何群聊。"})
    if cfg.shadow_mode:
        warnings.append({"code": "shadow_mode", "level": "info", "message": "当前处于仅观察模式：会记录对话图与决策日志，但不会发送回复。"})
    overlap = sorted(set(cfg.takeover_groups) & set(cfg.exclude_groups))
    if overlap:
        warnings.append({"code": "group_overlap", "level": "warning", "message": f"群 {', '.join(overlap)} 同时在白名单与排除列表中，排除列表将优先生效。"})
    return warnings


def list_presets() -> list[dict[str, Any]]:
    return [dict(v) for v in CORE_PRESETS.values()]


def apply_preset(scheduler: CoreDialogueScheduler, preset_id: str) -> dict[str, Any]:
    pid = str(preset_id or "").strip().lower()
    preset = CORE_PRESETS.get(pid)
    if preset is None:
        raise KeyError(f"未知预设：{pid}")
    merged = {**scheduler.config.to_dict(), **preset["config"]}
    updated = scheduler.apply_config(CoreConfig.from_mapping(merged), persist=True)
    return {"preset_id": pid, "title": preset["title"], "config": updated.to_dict()}


def _allowed_outreach_roots(scheduler: CoreDialogueScheduler) -> list[Path]:
    roots: list[Path] = []
    db_path = getattr(scheduler.store, "db_path", None)
    if db_path is not None and str(db_path) != ":memory:":
        parent = Path(db_path).resolve().parent
        roots.append(parent)
        if parent.parent.name.lower() in {"data", "plugin_data"}:
            roots.append(parent.parent)
    cwd_data = (Path.cwd() / "data").resolve()
    if cwd_data.exists() and cwd_data not in roots:
        roots.append(cwd_data)
    return roots


def _validate_public_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("附件 URL 仅支持公网 http/https 地址。")
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "0.0.0.0"} or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"禁止访问本地或内网附件地址：{host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
        if host.startswith(("0x", "0o")) or host.isdigit():
            try:
                ip = ipaddress.ip_address(int(host, 0))
            except ValueError:
                pass
    if ip is not None and not ip.is_global:
        raise ValueError(f"禁止访问私有或保留 IP 附件地址：{host}")
    return raw_url


def validate_outreach_attachments(
    scheduler: CoreDialogueScheduler, attachments: Any
) -> list[dict[str, Any]] | None:
    """Validate outreach image attachments: cap count, sandbox file_path, and block SSRF URLs."""
    if attachments is None:
        return None
    if not isinstance(attachments, list):
        raise ValueError("'attachments' 必须为列表。")
    dict_items = [item for item in attachments if isinstance(item, dict)]
    if len(dict_items) > _MAX_OUTREACH_ATTACHMENTS:
        raise ValueError(f"单次主动外联最多附带 {_MAX_OUTREACH_ATTACHMENTS} 个附件。")
    roots = _allowed_outreach_roots(scheduler)
    cleaned: list[dict[str, Any]] = []
    for raw in dict_items:
        item = dict(raw)
        fp = str(item.get("file_path") or "").strip()
        url = str(item.get("url") or "").strip()
        if not fp and not url:
            raise ValueError("附件必须包含有效的 'file_path' 或 'url'。")
        if fp:
            try:
                target = Path(fp).resolve()
            except OSError as exc:
                raise ValueError("附件文件路径无效。") from exc
            if target.suffix.lower() not in _ALLOWED_OUTREACH_IMAGE_EXTS:
                raise ValueError(f"不支持的附件图片格式：{target.suffix or '(无扩展名)'}")
            if not any(_is_within_root(target, root) for root in roots):
                raise ValueError("附件文件路径超出允许的数据目录范围。")
            if not target.is_file():
                raise ValueError("附件图片文件不存在。")
            item["file_path"] = str(target)
        if url:
            item["url"] = _validate_public_url(url)
        cleaned.append(item)
    return cleaned


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root.resolve())
        return True
    except ValueError:
        return False


def toggle_group_scope(scheduler: CoreDialogueScheduler, group_id: str, enabled: bool, *, umo: str = "") -> dict[str, Any]:
    gid = scope.write_key(scheduler, group_id, umo)
    cfg = scheduler.config.to_dict()
    takeover = [g for g in cfg["takeover_groups"] if g != gid]
    exclude = [g for g in cfg["exclude_groups"] if g != gid]
    if enabled:
        if scope.matches(exclude, gid, ""):
            return {"group_id": gid, "enabled": False, "config": cfg}
        if not cfg["takeover_all"] and not scope.matches(takeover, gid, ""):
            takeover.append(gid)
    else:
        exclude.append(gid)
    cfg["takeover_groups"] = takeover
    cfg["exclude_groups"] = exclude
    updated = scheduler.apply_config(CoreConfig.from_mapping(cfg), persist=True)
    return {"group_id": gid, "enabled": updated.is_scope_enabled(gid), "config": updated.to_dict()}


def shadow_go_live(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    cfg = scheduler.config.to_dict()
    cfg["shadow_mode"] = False
    cfg["enable"] = True
    updated = scheduler.apply_config(CoreConfig.from_mapping(cfg), persist=True)
    return {"ok": True, "shadow_mode": updated.shadow_mode, "config": updated.to_dict()}


def load_group_profiles(scheduler: CoreDialogueScheduler) -> dict[str, dict[str, Any]]:
    return dict(scheduler.get_group_profiles())


def _save_group_profiles(scheduler: CoreDialogueScheduler, profiles: dict[str, dict[str, Any]]) -> None:
    scheduler.store.set_kv("group_profiles", profiles)
    scheduler.invalidate_group_profiles()


def save_group_profile(
    scheduler: CoreDialogueScheduler,
    group_id: str,
    *,
    umo: str = "", presence_knob: str | None = None,
    debounce_seconds: float | None = None,
    shadow_mode: bool | None = None,
    clear: bool = False,
    clear_keys: list[str] | None = None,
) -> dict[str, Any]:
    gid = scope.write_key(scheduler, group_id, umo)
    profiles = load_group_profiles(scheduler)
    if clear:
        profiles.pop(gid, None)
        _save_group_profiles(scheduler, profiles)
        return {"group_id": gid, "profile": None, "profiles": profiles}

    entry = dict(profiles.get(gid) or {})
    if clear_keys:
        for k in clear_keys:
            entry.pop(k, None)
        if not any(k != "updated_at" for k in entry) and all(v is None for v in (presence_knob, debounce_seconds, shadow_mode)):
            profiles.pop(gid, None)
            _save_group_profiles(scheduler, profiles)
            return {"group_id": gid, "profile": None, "profiles": profiles}
    if presence_knob is not None:
        val = str(presence_knob).strip().lower()
        if val not in {"ghost", "sensible", "lively"}:
            raise ValueError("'presence_knob' 必须为 ghost / sensible / lively。")
        entry["presence_knob"] = val
    if debounce_seconds is not None:
        try:
            sec = float(debounce_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("'debounce_seconds' 必须为数字。") from exc
        if not math.isfinite(sec) or not 0.2 <= sec <= 15.0:
            raise ValueError("'debounce_seconds' 必须在 0.2 到 15.0 秒之间。")
        entry["debounce_seconds"] = sec
    if shadow_mode is not None:
        entry["shadow_mode"] = _coerce_bool(shadow_mode, False)
    entry["updated_at"] = time.time()
    profiles[gid] = entry
    _save_group_profiles(scheduler, profiles)
    return {"group_id": gid, "profile": entry, "profiles": profiles}


def copy_group_profile(
    scheduler: CoreDialogueScheduler,
    source_group_id: str,
    target_group_ids: list[str],
) -> dict[str, Any]:
    src = str(source_group_id or "").strip()
    if not src:
        raise ValueError("'source_group_id' 不能为空。")
    if not isinstance(target_group_ids, list):
        raise ValueError("'target_group_ids' 必须是群号列表。")
    targets = [str(g).strip() for g in target_group_ids if str(g).strip() and str(g).strip() != src]
    if not targets:
        raise ValueError("请至少提供一个不同的目标群号。")
    profiles = load_group_profiles(scheduler)
    for key in [src, *targets]:
        scope.write_key(scheduler, key)
    source_profile = profiles.get(src)
    if not isinstance(source_profile, dict):
        raise KeyError(f"来源群 '{src}' 没有可复制的调度画像。")
    now = time.time()
    copied: list[str] = []
    for gid in dict.fromkeys(targets):
        profiles[gid] = {**source_profile, "updated_at": now}
        copied.append(gid)
    _save_group_profiles(scheduler, profiles)
    return {"source_group_id": src, "copied_to": copied, "profiles": profiles}


def reset_core_config(scheduler: CoreDialogueScheduler, *, include_profiles: bool = False) -> dict[str, Any]:
    updated = scheduler.apply_config(CoreConfig(), persist=True)
    if include_profiles:
        _save_group_profiles(scheduler, {})
    return {
        "ok": True,
        "config": updated.to_dict(),
        "group_profiles": load_group_profiles(scheduler),
        "warnings": compute_config_warnings(updated),
    }


def export_core_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    return {
        "version": "2.0",
        "exported_at": time.time(),
        "config": scheduler.config.to_dict(),
        "group_profiles": load_group_profiles(scheduler),
        "slot_selections": scheduler.store.load_slot_selections(),
    }


def import_core_config(scheduler: CoreDialogueScheduler, payload: dict[str, Any], *, audit=None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("导入数据必须是 JSON 对象。")
    raw_cfg = payload.get("config")
    raw_profiles = payload.get("group_profiles")
    raw_slots = payload.get("slot_selections")
    if raw_cfg is None and raw_profiles is None and raw_slots is None:
        raise ValueError("导入 JSON 中缺少 'config'、'group_profiles' 或 'slot_selections'。")
    if "config" in payload and not isinstance(raw_cfg, dict):
        raise ValueError("'config' 必须是对象。")

    validated_profiles: dict[str, dict[str, Any]] | None = None
    if "group_profiles" in payload:
        if not isinstance(raw_profiles, dict):
            raise ValueError("'group_profiles' 必须是对象。")
        validated_profiles = {}
        now = time.time()
        for gid, prof in raw_profiles.items():
            clean_gid = gid.strip() if isinstance(gid, str) else ""
            if not clean_gid or clean_gid in validated_profiles or not isinstance(prof, dict):
                raise ValueError("群画像需要非空且唯一的群号，每项内容必须为对象。")
            scope.write_key(scheduler, clean_gid)
            entry: dict[str, Any] = {}
            if set(prof) - {"presence_knob", "debounce_seconds", "shadow_mode", "updated_at"}:
                raise ValueError(f"群 '{clean_gid}' 含未知的画像字段。")
            if any(prof[key] is None for key in prof if key != "updated_at"):
                raise ValueError(f"群 '{clean_gid}' 的画像配置不能为 null。")
            if "presence_knob" in prof and prof["presence_knob"] is not None:
                val = str(prof["presence_knob"]).strip().lower()
                if val not in {"ghost", "sensible", "lively"}:
                    raise ValueError(f"群 '{clean_gid}' 的 presence_knob 无效：{val}")
                entry["presence_knob"] = val
            if "debounce_seconds" in prof and prof["debounce_seconds"] is not None:
                try:
                    if isinstance(prof["debounce_seconds"], bool):
                        raise ValueError
                    sec = float(prof["debounce_seconds"])
                except (OverflowError, TypeError, ValueError) as exc:
                    raise ValueError(f"群 '{clean_gid}' 的 debounce_seconds 必须为数字。") from exc
                if not math.isfinite(sec) or not 0.2 <= sec <= 15.0:
                    raise ValueError(f"群 '{clean_gid}' 的 debounce_seconds 超出范围 [0.2, 15.0]。")
                entry["debounce_seconds"] = sec
            if "shadow_mode" in prof and prof["shadow_mode"] is not None:
                flag = prof["shadow_mode"]
                if str(flag).strip().lower() not in {"1", "0", "true", "false", "on", "off", "yes", "no"}:
                    raise ValueError(f"群 '{clean_gid}' 的 shadow_mode 必须为布尔值。")
                entry["shadow_mode"] = _coerce_bool(flag, False)
            if not entry:
                raise ValueError(f"群 '{clean_gid}' 未提供任何画像配置。")
            validated_profiles[clean_gid] = {**entry, "updated_at": now}

    validated_slots: dict[str, str | list[str]] | None = None
    if "slot_selections" in payload:
        if not isinstance(raw_slots, dict):
            raise ValueError("'slot_selections' 必须是对象。")
        validated_slots = {}
        for sid, active in raw_slots.items():
            clean_sid = str(sid or "").strip()
            if not clean_sid or clean_sid in validated_slots or clean_sid not in scheduler.hub.slots._specs:
                raise ValueError(f"未知策略插槽：{clean_sid}")
            spec = scheduler.hub.slots._specs[clean_sid]
            if spec.mode == "single":
                if not isinstance(active, str) or not active.strip():
                    raise ValueError(f"单选插槽 '{clean_sid}' 的配置值必须为字符串。")
                validated_slots[clean_sid] = active.strip()
            else:
                if not isinstance(active, list) or not all(isinstance(p, str) and p.strip() for p in active):
                    raise ValueError(f"多选插槽 '{clean_sid}' 的配置值必须为字符串列表。")
                validated_slots[clean_sid] = list(dict.fromkeys(p.strip() for p in active if p.strip()))

    from .console_ops import commit_core_settings

    commit_core_settings(scheduler, patch=raw_cfg, profiles=validated_profiles, selections=validated_slots, audit=audit)
    updated_cfg = scheduler.config
    pending = {sid: scheduler.hub.slots.slot_snapshot(sid)["pending"] for sid in validated_slots or {}}

    return {
        "ok": True,
        "config": updated_cfg.to_dict(),
        "group_profiles": load_group_profiles(scheduler),
        "slot_selections": scheduler.store.load_slot_selections(),
        "pending_slots": {sid: providers for sid, providers in pending.items() if providers},
        "warnings": compute_config_warnings(updated_cfg),
    }


def build_decision_feed(scheduler: CoreDialogueScheduler, *, umo: str = "", action: str = "", limit: int = 50) -> dict[str, Any]:
    items = scheduler.store.recent_decisions(umo=umo, action=action, limit=limit)
    total = len(items)
    replied = sum(1 for item in items if item.get("should_reply"))
    reasons = Counter(str(item.get("reason") or "unknown") for item in items)
    backends = Counter(str(item.get("backend") or "unknown") for item in items)
    return {
        "items": items,
        "total": total,
        "summary": {
            "total": total,
            "replied": replied,
            "ignored": total - replied,
            "reply_rate": round(replied / total, 3) if total else 0.0,
            "by_reason": dict(reasons),
            "by_backend": dict(backends),
        },
    }


def build_session_graph(scheduler: CoreDialogueScheduler, umo: str) -> dict[str, Any]:
    sess = scheduler._sessions.get(umo)
    if sess is None:
        raise KeyError(f"未找到会话：{umo}")
    nodes = sess.dag.get_recent_nodes(80)
    node_ids = {n.msg_id for n in nodes}
    edges: list[dict[str, str]] = []
    node_rows: list[dict[str, Any]] = []
    show_text = bool(scheduler.runtime_tuning.get("console_show_message_content", False))
    for n in nodes:
        summary = n.to_summary()
        if not show_text:
            summary["text"] = f"[正文已隐藏 · {len(n.text)}字]"
        node_rows.append(
            {
                **summary,
                **recipient_summary(sess, n),
                "parent_ids": sorted(n.parent_ids & node_ids),
                "child_ids": sorted(n.child_ids & node_ids),
            }
        )
        for pid, kind in n.edge_kinds.items():
            if pid in node_ids:
                edges.append({"source": pid, "target": n.msg_id, "kind": kind})
    topics = [
        {
            **t.to_dict(),
            "label": t.label if show_text else f"话题 #{t.topic_id[:6]}",
            "message_ids": [m for m in t.message_ids if m in node_ids],
            "state": sess.dag.threads.state_for(t.topic_id, time.time()),
        }
        for t in sorted(sess.dag.topics.values(), key=lambda x: x.updated_at, reverse=True)
    ]
    return {
        "umo": umo,
        "group_id": sess.group_id,
        "vibe_mode": scheduler.vibe.get_mode(umo).value,
        "telemetrics": scheduler.vibe.get_telemetrics(umo).to_dict(),
        "rate_series": scheduler.vibe.get_rate_series(umo, buckets=12),
        "nodes": node_rows,
        "edges": edges,
        "topics": topics,
    }


async def run_dry_run(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluate `chat.decider` (+ `chat.pacer` preview) without mutating any session or sending output."""
    text = str(payload.get("text") or "").strip()
    if not text:
        raise ValueError("测试消息 'text' 不能为空。")
    umo = str(payload.get("umo") or "dry_run:preview").strip()
    user_id = str(payload.get("user_id") or "tester").strip()
    presence = str(payload.get("presence_knob") or scheduler.config.presence_knob).strip().lower()
    if presence not in {"ghost", "sensible", "lively"}:
        presence = scheduler.config.presence_knob
    explicit_mention = bool(payload.get("explicit_mention", False))
    explicit_reply_to_bot = bool(payload.get("explicit_reply_to_bot", False))
    raw_mode = str(payload.get("vibe_mode") or "").strip().lower()
    try:
        mode = GroupChatMode(raw_mode) if raw_mode else scheduler.vibe.get_mode(umo)
    except ValueError:
        mode = GroupChatMode.CHILL_FADE

    sess = scheduler._sessions.get(umo)
    tm = scheduler.vibe.get_telemetrics(umo) if sess is not None else RoomTelemetrics()
    history = [
        {"id": n.msg_id, "user_id": n.user_id, "text": n.text[:240]}
        for n in (sess.dag.get_recent_nodes(8) if sess is not None else ())
    ]
    routing = RoutingResult(
        bot_is_addressee=explicit_mention or explicit_reply_to_bot,
        explicit_mention=explicit_mention,
        explicit_reply_to_bot=explicit_reply_to_bot,
        addressee_confidence=1.0 if (explicit_mention or explicit_reply_to_bot) else 0.0,
        reason="dry_run_explicit" if (explicit_mention or explicit_reply_to_bot) else "dry_run_ambient",
    )
    inp = DecisionInput(
        umo=umo, group_id=sess.group_id if sess is not None else "dry_run", user_id=user_id, sender_name=user_id,
        text=text, msg_id="dry_run_msg", persona_id=sess.persona_id if sess is not None else "",
        vibe_mode=mode, telemetrics=tm, routing=routing, recent_history=history,
        explicit_mention=explicit_mention, explicit_reply_to_bot=explicit_reply_to_bot,
        presence_knob=presence, bot_names=tuple(scheduler.config.bot_names),
    )
    decision = await scheduler._invoke_decider(inp, "dry_run_msg")
    paced_preview = None
    if decision.should_reply:
        sample = str(payload.get("sample_reply") or "收到啦，这边帮你看了一下，没问题的话我们就按这个思路推进。").strip()
        plan = await scheduler._invoke_pacer(text=sample, mode=mode, input_text=text, mpm=tm.mpm)
        paced_preview = plan.to_dict()
    return {
        "decision": decision.to_dict(),
        "routing": routing.to_dict(),
        "vibe_mode": mode.value,
        "paced_preview": paced_preview,
    }


def list_host_providers(context: Any) -> dict[str, list[dict[str, str]]]:
    """Introspect AstrBot Context for available Chat, Decision, Rerank, Embedding, and STT providers."""
    return collect_host_providers(context)


def build_health_snapshot(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    sessions = scheduler.list_sessions()
    vibe_counts = Counter(s["vibe_mode"] for s in sessions)
    cooling = sum(1 for s in sessions if s["cooldown_remaining"] > 0)
    caps = scheduler.hub.get_capabilities_payload()
    slots = scheduler.hub.get_slots_payload()["slots"]
    open_slot_circuits = [
        {"slot_id": sl["slot_id"], "provider_id": c["provider_id"], "last_error": c["last_error"]}
        for sl in slots
        for c in sl["candidates"]
        if c["circuit_open"]
    ]
    return {
        "healthy": not open_slot_circuits and not scheduler.budget.snapshot()["open_circuits"],
        "budget": scheduler.budget.snapshot(),
        "gateway": scheduler.hub.llm.stats(),
        "sessions": {
            "total": len(sessions),
            "cooling": cooling,
            "active_debounce_slots": scheduler.debounce.active_slot_count(),
            "pending_fragments": scheduler.debounce.pending_fragment_count(),
            "vibe_breakdown": dict(vibe_counts),
        },
        "plugins": caps["plugins"],
        "open_slot_circuits": open_slot_circuits,
        "warnings": compute_config_warnings(scheduler.config) + getattr(scheduler, "launch_warnings", lambda: [])(),
    }


def build_session_summary(scheduler: CoreDialogueScheduler, sess: Any) -> dict[str, Any]:
    now = time.time()
    tm = scheduler.vibe.get_telemetrics(sess.umo, now=now)
    return {
        "umo": sess.umo, "group_id": sess.group_id, "is_private": sess.is_private,
        "persona_id": sess.persona_id, "vibe_mode": scheduler.vibe.get_mode(sess.umo, now=now).value,
        "mpm": tm.mpm, "unique_speakers": tm.unique_speakers,
        "cooldown_remaining": round(max(0.0, sess.cooldown_until - now), 1),
        **scope.describe(scheduler, sess.group_id, sess.umo, sess.is_private),
        "pending_debounce": scheduler.debounce.pending_fragment_count(sess.umo),
        "rate_series": scheduler.vibe.get_rate_series(sess.umo, buckets=12, now=now),
        "turn_count": sess.turn_count, "reply_count": sess.reply_count,
        "active_topics": len(sess.dag.topics), "node_count": len(sess.dag.nodes),
        "last_activity": sess.last_activity,
        "last_decision": sess.last_decision.to_dict() if sess.last_decision else None,
    }


def build_session_detail(scheduler: CoreDialogueScheduler, umo: str) -> dict[str, Any]:
    if (sess := scheduler._sessions.get(umo)) is None:
        raise KeyError(f"Unknown session '{umo}'.")
    show_text = bool(scheduler.runtime_tuning.get("console_show_message_content", False))
    nodes = []
    for n in sess.dag.get_recent_nodes(30):
        row = n.to_summary()
        if not show_text:
            row["text"] = f"[正文已隐藏 · {len(n.text)}字]"
        nodes.append(row)
    return {
        **build_session_summary(scheduler, sess),
        "telemetrics": scheduler.vibe.get_telemetrics(umo).to_dict(),
        "recent_nodes": nodes,
        "topics": [
            {**t.to_dict(), "label": t.label if show_text else f"话题 #{t.topic_id[:6]}"}
            for t in sess.dag.topics.values()
        ],
        "recent_decisions": scheduler.store.recent_decisions(umo=umo, limit=20),
    }


def build_overview_snapshot(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    now = time.time()
    cooling = sum(1 for s in scheduler._sessions.values() if s.cooldown_until > now)
    return {
        "enabled": scheduler.config.enable, "shadow_mode": scheduler.config.shadow_mode,
        "presence_knob": scheduler.config.presence_knob,
        "participation_backend": scheduler.config.participation_backend,
        "routing_backend": scheduler.config.routing_backend,
        "recipient_routing": recipient_summary(scheduler), "threadlm": threadlm_status(scheduler),
        "debounce_seconds": scheduler.config.debounce_seconds,
        "uptime_seconds": round(max(0.0, now - scheduler._started_at), 1),
        "active_sessions": len(scheduler._sessions), "cooling_sessions": cooling,
        "active_debounce_slots": scheduler.debounce.active_slot_count(),
        "pending_fragments": scheduler.debounce.pending_fragment_count(),
        "budget": scheduler.budget.snapshot(), "gateway": scheduler.hub.llm.stats(),
        "latency": scheduler.latency_tracker.summary(), "qq_receipts": receipt_health(),
        "recent_decisions": scheduler.store.recent_decisions(limit=15),
    }
