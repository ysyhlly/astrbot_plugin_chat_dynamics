"""Preview effective policy changes, then compare and write all scopes in one transaction."""

from __future__ import annotations

import hashlib
import json
import math
import time

from .. import scope

_FIELDS = ("shadow_mode", "presence_knob", "debounce_seconds")


def _form(obj):
    if not isinstance(obj, dict) or set(obj) - set(_FIELDS):
        raise ValueError("草稿字段不正确。")
    result = {k: v for k, v in obj.items() if v is not None and v != ""}
    if "shadow_mode" in result and type(result["shadow_mode"]) is not bool:
        raise ValueError("请重新选择发言模式。")
    if "presence_knob" in result and result["presence_knob"] not in ("ghost", "sensible", "lively"):
        raise ValueError("请选择有效的参与程度。")
    if "debounce_seconds" in result:
        sec = result["debounce_seconds"]
        if type(sec) not in (float, int) or not math.isfinite(sec) or not 0.2 <= sec <= 15:
            raise ValueError("等待时间应在 0.2 至 15 秒之间。")
    return result


def _effective(scheduler, profiles, key):
    gid = scope.actual_group(key) or key
    override = scope.profile(profiles, gid, key)[0]
    cfg = scheduler.config
    return {**{k: override.get(k, getattr(cfg, k)) for k in _FIELDS},
            "enabled": scope.takeover(cfg, gid, False, key)[0]}


def plan(scheduler, payload, *, apply=False):
    src, targets = payload.get("source_group_id"), payload.get("target_group_ids")
    if not isinstance(src, str) or not isinstance(targets, list) or not 1 <= len(targets) <= 500:
        raise ValueError("请选择来源和 1 至 500 个目标会话。")
    if any(not isinstance(k, str) or not k.strip() or k != k.strip() or len(k) > 512 for k in [src, *targets]):
        raise ValueError("会话标识无效。")
    if src in targets or len(set(targets)) != len(targets):
        raise ValueError("复制范围不能重复或包含来源会话。")
    for key in [src, *targets]:
        scope.write_key(scheduler, key)
    if any(scope.actual_group(k) == "*" or k == "*" for k in targets):
        raise ValueError("请选择具体的目标会话。")
    with scheduler.store.transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        before = scheduler.store.get_kv("group_profiles", {})
        existing = before.get(src) or {}
        draft = "source_draft" in payload
        if draft:
            match = {k: existing[k] for k in _FIELDS if k in existing}
            if match != _form(payload.get("source_baseline")):
                raise ValueError("来源策略已变化，请重新打开编辑器。")
            values = _form(payload["source_draft"])
        else:
            values = _form({k: existing[k] for k in _FIELDS if k in existing})
        if not values:
            raise ValueError("没有可复制的独立策略，请先设置至少一个覆盖项。")
        changed = [src, *targets] if draft else targets
        after = {**before, **dict.fromkeys(changed, values)}
        rows = []
        for key in changed:
            prev, new = (_effective(scheduler, profiles, key) for profiles in (before, after))
            rows.append({"key": key, "before": prev, "after": new,
                         "go_live": prev["shadow_mode"] and not new["shadow_mode"]})
        signature = {"source": src, "targets": targets, "draft": draft, "version": existing,
                     "target_versions": [before.get(k) for k in targets], "values": values, "rows": rows}
        stamp = hashlib.sha256(json.dumps(signature, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        if not apply:
            return {"rows": rows, "expected": stamp, "draft": draft, "stored_at": existing.get("updated_at")}
        if payload.get("expected") != stamp:
            raise ValueError("来源、目标或继承设置已变化，未复制，请重新预览。")
        if any(r["go_live"] for r in rows) and payload.get("allow_live") is not True:
            raise ValueError("有会话将从仅观察切换至正式发言，需要另行确认。")
        now = time.time()
        scheduler.store.set_kv("group_profiles", {**before, **{k: {**values, "updated_at": now} for k in changed}})
        scheduler.invalidate_group_profiles()
        return {"source_group_id": src, "copied_to": targets, "saved_source": draft}


def bind(host):
    def preview(body=None, **_):
        return plan(host.scheduler, body if isinstance(body, dict) else {})

    def commit(body=None, **_):
        result = plan(host.scheduler, body if isinstance(body, dict) else {}, apply=True)
        host.record_audit("admin", "core", "copy_group_profile", result)
        return result

    for name, fn, label in [("preview", preview, "预览复制后的实际策略"), ("apply", commit, "核验版本并复制群策略")]:
        host.handle.register_api("POST", "/api/dynamics/core/group_profile/copy/" + name, fn, summary=label)
