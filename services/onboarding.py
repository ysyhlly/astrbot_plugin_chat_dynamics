"""Plan small auditable changes from the live provider inventory. No model calls."""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from .. import scope
from . import host_providers as hp
from .admin_ops import compute_config_warnings
from .console_ops import load_full_core_config, save_full_core_config
from .host_knowledge import local_provider
from .jev_adapter import resolve_decision_provider
from .media_platforms import platform_capabilities

_PROFILES = (
    ("light", "点名才回", "一个聊天模型即可。只响应直接招呼，关闭额外的语义判断和话题模型。"),
    ("standard", "自然群聊", "用聊天模型判断是否接话，优先使用可用的重排服务。旁听判断也会消耗额度。"),
    ("enhanced", "独立决策", "使用独立的抉择与重排服务，支持多人讨论归属。"),
    ("local", "本地对话", "固定本机聊天模型，关闭核心文本调用的远端兜底。其他插件的外部服务需另行核对。"),
)
_LABELS = {
    "presence_knob": "参与程度", "participation_backend": "接话判断", "routing_backend": "讨论归属",
    "decision_provider": "抉择模型", "decision_llm_provider": "普通判断模型", "discussion_llm_provider": "讨论判断模型",
    "reply_provider": "回复模型", "rerank_provider": "重排服务", "conversation_router_enabled": "话题归属模型",
    "semantic_completion_enabled": "语义完句判断", "takeover_groups": "指定群", "shadow_mode": "仅观察",
    "core_local_text": "核心文本仅限本机", "media_input_mode": "跨媒体资料", "media_video_vision": "本地视频帧描述",
}
_BACKUP = "launch_undo_v1"


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]


def inventory(context):
    pools = hp.collect_host_providers(context)
    result = {}
    for pool in ("chat", "decision", "rerank", "embedding", "stt"):
        items = []
        for entry in pools.get(pool, []):
            pid = entry["id"]
            if not pid or "://" in pid or len(pid) > 256 or not pid.isprintable():
                continue
            provider = hp._find_provider_instance(context, pid)
            if pool == "decision":
                selected, model = resolve_decision_provider(context, pid)
                if not model or selected != pid:
                    continue
            if pool == "rerank" and not callable(getattr(provider, "rerank", None)):
                continue
            try:
                local = bool(provider and local_provider(provider))
            except Exception:
                local = False
            items.append({"id": pid, "model": str(entry.get("model") or "")[:180], "local": local})
        result[pool] = items
    return result


def diagnostics(scheduler, context=None, pools=None):
    """Count readiness and availability separately from circuit health."""
    cfg = scheduler.config
    tuning = scheduler.runtime_tuning
    if pools is None:
        pools = inventory(context)
    ids = {k: {row["id"] for row in items} for k, items in pools.items()}
    issues = []

    def warn(code, message, level="warning"):
        issues.append({"code": code, "message": message, "level": level})

    if not ids["chat"]:
        warn("no_chat", "未发现启用的聊天模型，请先在 AstrBot 的模型提供商页面启用。")
    elif cfg.reply_provider and cfg.reply_provider not in ids["chat"]:
        warn("missing_reply", "指定的回复模型当前不可用，请重新选择。")
    if cfg.participation_backend == "jev":
        if not ids["decision"]:
            warn("missing_jev", "没有可用的抉择模型，接话将退回保守规则。可选择点名才回或自然群聊。")
        elif cfg.decision_provider and cfg.decision_provider not in ids["decision"]:
            warn("stale_jev", "指定的抉择模型未加载，将尝试宿主当前可用的抉择模型。")
    elif getattr(scheduler.decider, "decision_llm_provider", "") not in ids["chat"] | {""}:
        warn("missing_judge", "参与决策所选的聊天模型未加载。")
    if tuning.get("discussion_llm_provider") and tuning["discussion_llm_provider"] not in ids["chat"]:
        warn("missing_discussion", "讨论判断模型未加载。")
    if cfg.routing_backend == "rerank" and scheduler.router.enabled and cfg.rerank_provider not in ids["rerank"]:
        warn("missing_rerank", "当前未绑定可用的重排服务，部分讨论归属只能沿用规则。")
    if tuning.get("core_local_text"):
        local_ids = {r["id"] for r in pools["chat"] if r["local"]}
        if cfg.reply_provider not in local_ids:
            warn("missing_local", "本机文本路由不可用，已阻止远端兜底。")
    if tuning.get("media_input_mode", "off") != "off":
        if tuning.get("media_privacy_strict", True) or not tuning.get("media_understand_reply_enabled", False):
            warn("media_blocked", "现有媒体隐私或理解开关限制了附件读取，未替你更改。", "info")
        if tuning.get("media_input_mode") == "host" and not ids["stt"]:
            warn("missing_stt", "未检测到语音转写服务，只能使用宿主已提供的文字。", "info")
    return issues


def _select(entries, asked, current, title, *, required=True):
    available = {row["id"] for row in entries}
    chosen = str(asked or "").strip()
    if chosen and chosen not in available:
        raise ValueError(f"所选{title}已不可用，请重新检测。")
    if chosen:
        return chosen
    if current in available:
        return current
    if len(available) == 1:
        return next(iter(available))
    if required:
        raise ValueError(f"请先在 AstrBot 启用{title}。" if not available else f"检测到多个{title}，请明确选择。")
    return ""


def overview(host):
    sched = host.scheduler
    pools = inventory(host.context)
    cfg = load_full_core_config(sched)
    count = {k: len(v) for k, v in pools.items()}
    options = []
    for name, title, hint in _PROFILES:
        missing = []
        if not count["chat"]:
            missing.append("聊天模型")
        if name == "enhanced":
            missing.extend(label for k, label in (("decision", "抉择模型"), ("rerank", "重排服务")) if not count[k])
        if name == "local" and not any(r["local"] for r in pools["chat"]):
            missing.append("本机聊天模型")
        options.append(dict(id=name, title=title, hint=hint, missing=missing))
    issues = compute_config_warnings(sched.config) + diagnostics(sched, pools=pools)
    backup = sched.store.get_kv(_BACKUP, {})
    return {
        "profiles": options, "pools": pools, "warnings": issues, "platforms": platform_capabilities(host.context),
        "new_install": not cfg["takeover_all"] and not cfg["takeover_groups"] and not cfg["private_chat_enabled"],
        "selected": {k: cfg[k] for k in _LABELS if k in cfg},
        "previous": {"title": backup.get("title"), "at": backup.get("at"), "revision": backup.get("revision")} if backup else None,
        "recommended": "enhanced" if count["decision"] and count["rerank"] else ("standard" if count["embedding"] else "light"),
    }


def plan(host, payload: dict):
    if not isinstance(payload, dict):
        raise ValueError("需要配置方案。")
    mode = payload.get("mode")
    names = {r[0]: r[1] for r in _PROFILES}
    if not isinstance(mode, str) or mode not in names:
        raise ValueError("请先选择接入方式。")
    sched = host.scheduler
    current = load_full_core_config(sched)
    pools = inventory(host.context)
    local = mode == "local"
    candidates = [p for p in pools["chat"] if not local or p["local"]]
    chat = _select(candidates, payload.get("chat"), current.get("reply_provider"), "本机聊天模型" if local else "聊天模型")
    advanced, light = mode == "enhanced", mode == "light"
    judge = _select(pools["decision"], payload.get("decision"), current.get("decision_provider"), "抉择模型") if advanced else ""
    rank = ""
    if mode in ("standard", "enhanced"):
        rank = _select(pools["rerank"], payload.get("rerank"), current.get("rerank_provider"), "重排服务", required=advanced)
    patch = dict(
        presence_knob="ghost" if light else "sensible",
        participation_backend="jev" if advanced else "llm", reply_provider=chat,
        routing_backend="rerank" if rank else "llm", conversation_router_enabled=not light,
        semantic_completion_enabled=not light, core_local_text=local,
    )
    if not advanced:
        patch["decision_llm_provider"] = chat
    if judge:
        patch["decision_provider"] = judge
    if rank:
        patch["rerank_provider"] = rank
    else:
        patch["discussion_llm_provider"] = chat
    group = payload.get("group") or ""
    if not isinstance(group, str) or group != group.strip() or (group and (
        len(group) > 160 or not group.isprintable() or re.search(r"[\s*<>]", group)
        or (":" in group and not re.fullmatch(r"[^:]+:GroupMessage:[^:]+", group)))):
        raise ValueError("仅支持一个群号或完整的平台实例:GroupMessage:群号，不能使用通配符。")
    if group:
        gid = scope.actual_group(group) or group
        if scope.matches(current.get("exclude_groups", ()), gid, group if ":" in group else ""):
            raise ValueError("该群在排除名单内，向导不会解除排除。")
        if not current["takeover_all"]:
            patch["takeover_groups"] = list(dict.fromkeys([*current["takeover_groups"], group]))
    if "shadow" in payload:
        if type(payload["shadow"]) is not bool:
            raise ValueError("观察开关应为布尔值。")
        patch["shadow_mode"] = payload["shadow"]
    before = {k: current[k] for k in patch}
    changes = [{"key": k, "label": _LABELS[k], "before": before[k], "after": v} for k, v in patch.items() if before[k] != v]
    revision = _digest([mode, current, patch, pools, sched.get_group_profiles()])
    notes = ["只调整列出的核心参数，已有群画像仍按优先级生效。"]
    if not group and not current["takeover_groups"] and not current["takeover_all"] and not current["private_chat_enabled"]:
        notes.append("尚未选择接管范围，保存后也不会在群里发言。")
    if not current["enable"]:
        notes.append("核心总开关已关闭，向导不会自动打开。")
    if local:
        notes.append("仅约束核心聊天、判断和文本兜底，不改变私聊、扩展、联网工具或语音服务的独立配置。")
    if "shadow_mode" in patch and current["shadow_mode"] and not patch["shadow_mode"]:
        notes.append("关闭全局观察将允许所有已接管且未单独设置观察的会话发言。")
    if not light and not advanced:
        notes.append("旁听判断会调用聊天模型，请留意额外用量。")
    return {"title": names[mode], "changes": changes, "notes": notes, "revision": revision}


def commit(host, payload: dict, *, undo=False) -> dict[str, Any]:
    """Only use a server-recomputed diff. A stale browser must not overwrite another admin's update."""
    if not isinstance(payload, dict) or payload.get("confirm") is not True:
        raise ValueError("需要明确确认。")
    sched = host.scheduler
    old = load_full_core_config(sched)
    if undo:
        backup = sched.store.get_kv(_BACKUP, {})
        if (not backup or backup.get("revision") != payload.get("revision")
                or any(old.get(k) != v for k, v in backup["applied"].items())):
            raise ValueError("接入参数已有变化，不能覆盖后续修改。")
        patch = backup["before"]
    else:
        draft = plan(host, payload)
        if not draft["revision"] == payload.get("revision"):
            raise ValueError("模型或设置已有变化，请重新预览。")
        patch = {item["key"]: item["after"] for item in draft["changes"]}
        if not patch:
            raise ValueError("与当前设置相同，无需应用。")
        backup = dict(title=draft["title"], at=time.time(), revision=draft["revision"],
                      before={k: old[k] for k in patch}, applied=patch)
    try:
        with sched.store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            result = save_full_core_config(sched, patch)
            if any(result.get(k) != v for k, v in patch.items()):
                raise ValueError("配置验证失败，未应用。")
            sched.store.set_kv(_BACKUP, {} if undo else backup)
            host.record_audit("admin", "core", "launch_undo" if undo else "launch_apply", {"keys": sorted(patch)})
    except Exception:
        from ..models import CoreConfig
        from .tuning_sync import sync_runtime_tuning
        sched.apply_config(CoreConfig.from_mapping(old), persist=False)
        sync_runtime_tuning(sched, old)
        raise
    return overview(host)
