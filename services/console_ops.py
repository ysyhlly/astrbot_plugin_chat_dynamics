"""Full-schema config engine, Multi-Group Matrix, Turn Replay A/B Workbench, and Prompt X-Ray."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .. import scope
from ..models import CoreConfig, GroupChatMode, PacedPlan, PacedSegment, RoomTelemetrics
from ..sdk import ConfigSchemaManager, ReplyContext, ReplyDraft, ReplySentEvent
from .admin_ops import compute_config_warnings, load_group_profiles, validate_outreach_attachments
from .autonomy_config import autonomy_save
from .budget import BudgetBusyError
from .decision_replay import run_turn_replay as run_turn_replay
from .outreach_quota import OutreachReservation, hourly_quota_left
from .platform_send import DeliveryUncertain
from .scheduler import CoreDialogueScheduler
from .tuning_sync import deliver_paced_segments
from .tuning_sync import sync_runtime_tuning as _sync_runtime_tuning
from .turn_lifecycle import SessionStamp

_SCHEMA_FILE = Path(__file__).resolve().parent.parent / "config_schema.json"
_CACHED_MGR: ConfigSchemaManager | None = None
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_BLOCK_HEADER_RE = re.compile(r"^\[([^\]]+)\]\n([\s\S]*)$")

_TAG_META: dict[str, tuple[str, str]] = {
    "memory": ("memory", "长期记忆召回"),
    "dynamics_memory": ("memory", "长期记忆召回"),
    "member_impression": ("memory", "成员印象与熟识度"),
    "expression_feedback": ("learning", "表达经验与纠偏反馈"),
    "followup_cue": ("memory", "自然回访线索"),
    "shared_moment": ("memory", "多人共同话题"),
    "past_exchange": ("memory", "与当前成员的对话"),
    "learning": ("learning", "社交与表达学习"),
    "dynamics_learning": ("learning", "社交与表达学习"),
    "chronicle": ("chronicle", "群聊史记与文化"),
    "world": ("world", "世界状态与角色时钟"),
    "dynamics_world": ("world", "世界状态与角色时钟"),
    "world_now": ("world", "当下时空与角色状态"),
    "world_cues": ("world", "世界情境线索"),
    "world_card": ("world", "角色设定卡"),
    "world_horizons": ("horizons", "见闻阅读与兴趣"),
    "worldbook": ("world", "世界书词条注入"),
    "horizons": ("horizons", "见闻阅读与兴趣"),
    "visual": ("visual", "视觉工坊与表情策略"),
    "visual_media": ("visual", "视觉工坊与表情策略"),
    "visual_stickers": ("visual", "表情包候选与策略"),
    "steam_playing": ("steam", "Steam 实时游玩动态"),
    "dynamics_goal": ("core", "核心参与目标"),
    "dynamics_style": ("core", "回复风格提示词"),
}


def get_config_schema_manager() -> ConfigSchemaManager:
    global _CACHED_MGR
    if _CACHED_MGR is None:
        _CACHED_MGR = ConfigSchemaManager.from_file(_SCHEMA_FILE)
    return _CACHED_MGR


def _core_base_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    mgr = get_config_schema_manager()
    base = {**scheduler._base_config.to_dict(), **getattr(scheduler, "autonomy_base", {})}
    return mgr.normalize(base, allow_empty_secrets=True)


def load_full_core_config(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    """Load all ~142 schema-backed Core config keys merged with live CoreConfig and self-healing diff v2."""
    mgr = get_config_schema_manager()
    base = _core_base_config(scheduler)
    stored = scheduler.store.get_kv("full_config", {})
    raw_stored = stored if isinstance(stored, dict) else {}
    if raw_stored and raw_stored.get("_diff_version") != 2:
        # One-time self-heal of legacy full-schema dumps against AstrBot base_config.
        valid_keys = mgr.items_by_key
        pruned = {
            k: v
            for k, v in raw_stored.items()
            if k in valid_keys
            and v != base.get(k)
            and not (k in mgr.secret_keys and not str(v or "") and str(base.get(k) or ""))
        }
        scheduler.store.set_kv("full_config", {**pruned, "_diff_version": 2})
        raw_stored = pruned
    clean_stored = {k: v for k, v in raw_stored.items() if k != "_diff_version"}
    merged = {**base, **clean_stored, **scheduler.config.to_dict()}
    center = getattr(scheduler, "model_center", None)
    return mgr.normalize(center.effective(merged) if center else merged, existing=base, allow_empty_secrets=True)


def commit_core_settings(
    scheduler: CoreDialogueScheduler, *, patch: dict[str, Any] | None = None,
    reset_group: str | None = None, profiles: dict | None = None,
    selections: dict[str, str | list[str]] | None = None, audit: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Commit all three settings domains together, including an optional audit entry.

    No awaits between validation, saving and activation. SQLite savepoints alone
    do not make the writes atomic unless there is an explicit outer transaction.
    """
    mgr = get_config_schema_manager()
    center = getattr(scheduler, "model_center", None)
    previous = scheduler.config
    tuning = scheduler.runtime_tuning.copy()
    slots = scheduler.hub.slots
    try:
        with autonomy_save(scheduler) as sync, slots.selection_change() if selections else nullcontext(), scheduler.store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            current = load_full_core_config(scheduler)
            updated = current
            if reset_group is not None:
                updated = mgr.reset_group(current, reset_group or None)
            elif patch is not None:
                updated = mgr.merge_patch(current, patch)
            if patch is not None or reset_group is not None:
                native = center.persisted(updated) if center else updated
                diff = mgr.diff_from_base(native, _core_base_config(scheduler))
                sync(native, diff)
                scheduler.store.set_kv("full_config", {**diff, "_diff_version": 2})
            if profiles is not None:
                scheduler.store.set_kv("group_profiles", profiles)
            for sid, active in (selections or {}).items():
                scheduler.store.save_slot_selection(sid, active)
            if audit:
                audit()
            for sid, active in (selections or {}).items():
                slots.set_desired_active(sid, active)
            if patch is not None or reset_group is not None:
                scheduler.apply_config(CoreConfig.from_mapping(updated), persist=True)
                _sync_runtime_tuning(scheduler, updated)
    except Exception:
        if profiles is not None:
            scheduler.invalidate_group_profiles()
        if scheduler.config is not previous:
            # An activation or SQLite COMMIT failure may come after the live
            # objects were updated. Never restore from the failed write.
            scheduler.apply_config(previous, persist=False)
            _sync_runtime_tuning(scheduler, current)
            scheduler.runtime_tuning.clear()
            scheduler.runtime_tuning.update(tuning)
        raise
    if profiles is not None:
        scheduler.invalidate_group_profiles()
    return updated


def save_full_core_config(
    scheduler: CoreDialogueScheduler, patch: dict[str, Any], *, audit: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    return commit_core_settings(scheduler, patch=patch, audit=audit)


def reset_full_core_config(
    scheduler: CoreDialogueScheduler,
    *,
    group_id: str | None = None,
    include_profiles: bool = False,
    audit: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Reset one config group (by `group_id`) or all groups back to schema defaults."""
    mgr = get_config_schema_manager()
    if center := getattr(scheduler, "model_center", None):
        center.protect({}, resets=(i["key"] for g in mgr.groups if not group_id or g["id"] == group_id for i in g["items"]))
    updated = commit_core_settings(
        scheduler, reset_group=group_id or "", profiles={} if include_profiles and not group_id else None, audit=audit,
    )
    return {
        "ok": True,
        "group_id": group_id or "",
        **mgr.to_api_payload(updated),
        "group_profiles": load_group_profiles(scheduler),
        "warnings": compute_config_warnings(scheduler.config, updated),
    }


def build_group_matrix(scheduler: CoreDialogueScheduler) -> dict[str, Any]:
    """Multi-group status matrix combining live sessions, persisted sessions, and configured groups."""
    now = time.time()
    profiles = load_group_profiles(scheduler)
    cfg = scheduler.config
    live_sessions = scheduler._sessions
    stored = {}
    offset = 0
    while True:
        page = scheduler.store.list_sessions(limit=200, **({"offset": offset} if offset else {}))
        batch = page.get("items", [])
        stored.update({row["umo"]: row for row in batch if row.get("umo")})
        offset += len(batch)
        if not batch or offset >= page.get("total", offset):
            break
    sessions = {}
    covered = set()
    for umo in sorted(set(stored) | set(live_sessions)):
        live = live_sessions.get(umo)
        gid = live.group_id if live else str(stored[umo].get("group_id") or "")
        private = (live.is_private if live else not gid) or scope.private_key(umo)
        sessions[umo] = (gid, private)
        if not private:
            covered.update(scope.scope_keys(gid, umo))
    configured = set(cfg.takeover_groups) | set(cfg.exclude_groups) | set(profiles)
    covered.update(scope.actual_group(k) for k in configured if scope.actual_group(k))
    for key in sorted(configured - covered):
        if not scope.private_key(key) and not key.endswith(":*") and key not in sessions:
            sessions.setdefault(key, (scope.actual_group(key) or key, False))

    items: list[dict[str, Any]] = []
    for key, (gid, is_private) in sessions.items():
        live = live_sessions.get(key)
        persisted = stored.get(key)
        bound = live is not None or persisted is not None
        umo = key if bound or ":" in key else f"group:{gid}"
        effective = scope.describe(scheduler, gid, key if bound or ":" in key else "", is_private)
        tm = scheduler.vibe.get_telemetrics(umo, now=now) if live is not None else RoomTelemetrics()
        vibe = scheduler.vibe.get_mode(umo, now=now).value if live is not None else str((persisted or {}).get("vibe_mode") or GroupChatMode.CHILL_FADE.value)
        turns = int(live.turn_count if live is not None else (persisted or {}).get("turn_count", 0))
        replies = int(live.reply_count if live is not None else (persisted or {}).get("reply_count", 0))
        cooldown_until = float(live.cooldown_until if live is not None else (persisted or {}).get("cooldown_until", 0.0))
        cooldown_rem = round(max(0.0, cooldown_until - now), 1)
        rate_series = scheduler.vibe.get_rate_series(umo, buckets=12, now=now) if live is not None else [0] * 12

        items.append(
            {
                "group_id": gid,
                "umo": umo,
                "is_private": is_private,
                **effective, "bound": bound,
                "vibe_mode": vibe,
                "msg_per_min": tm.mpm,
                "turns": turns,
                "replies": replies,
                "reply_rate": round(replies / turns, 3) if turns > 0 else 0.0,
                "cooldown_remaining_s": cooldown_rem,
                "has_override": bool(effective["profile_override"]),
                "rate_series": rate_series,
                "live": live is not None,
            }
        )

    items.sort(key=lambda r: (not r["live"], not r["takeover_enabled"], -r["turns"], r["group_id"]))
    groups = [r for r in items if not r["is_private"]]
    return {
        "items": items,
        "total": len(items),
        "summary": {
            "total_groups": len(groups),
            "enabled_groups": sum(1 for r in groups if r["takeover_enabled"]),
            "active_sessions": sum(1 for r in items if r["live"]),
            "cooling_groups": sum(1 for r in groups if r["cooldown_remaining_s"] > 0),
        },
    }


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    words = len(_WORD_RE.findall(text))
    other = max(0, len(text) - cjk - words * 4)
    return max(1, int(round(cjk * 0.72 + words * 1.25 + other * 0.35)))


def _classify_block(raw_block: str, idx: int) -> tuple[str, str, str, str]:
    m = _BLOCK_HEADER_RE.match(raw_block.strip())
    tag = m.group(1).strip() if m else f"block_{idx}"
    content = m.group(2).strip() if m else raw_block.strip()
    low = tag.lower()
    if low in _TAG_META:
        source, title = _TAG_META[low]
        return source, tag, title, content
    for prefix, (src, ttl) in (
        ("memory", ("memory", "长期记忆召回")),
        ("learn", ("learning", "社交与表达学习")),
        ("chronicle", ("chronicle", "群聊史记与文化")),
        ("world", ("world", "世界与角色状态")),
        ("horizon", ("horizons", "见闻阅读与兴趣")),
        ("visual", ("visual", "视觉与表情策略")),
        ("sticker", ("visual", "表情包策略")),
        ("steam", ("steam", "Steam 游戏动态")),
        ("followup", ("memory", "自然回访线索")),
    ):
        if prefix in low:
            return src, tag, ttl, content
    return "extension", tag, tag, content


async def run_peek_context(scheduler: CoreDialogueScheduler, payload: dict[str, Any]) -> dict[str, Any]:
    """Execute real `before_reply_context` middleware pipeline and break down injected blocks & tokens."""
    umo = str(payload.get("umo") or "").strip()
    if not umo:
        raise ValueError("参数 'umo' 不能为空。")
    sess = scheduler._sessions.get(umo)
    stored = (scheduler.store.get_session(umo) or {}) if not sess else {}
    group_id = sess.group_id if sess else str(stored.get("group_id", scope.actual_group(umo)) or "")
    if payload.get("group_id") and str(payload["group_id"]).strip() != group_id:
        raise ValueError("UMO 与群号不匹配。")
    persona_id = str(payload.get("persona_id") or (sess.persona_id if sess else "")).strip()
    query = str(payload.get("query") or "大家最近在聊什么？").strip()
    sender_id = str(payload.get("sender_id") or "peek_admin").strip()
    sender_name = str(payload.get("sender_name") or "管理员透视").strip()
    history = [
        {"id": n.msg_id, "user_id": n.user_id, "text": n.text[:240]}
        for n in (sess.dag.get_recent_nodes(10) if sess else ())
    ]
    ctx = ReplyContext(
        umo=umo,
        group_id=group_id,
        persona_id=persona_id,
        trigger_text=query,
        sender_id=sender_id,
        sender_name=sender_name,
        history=history,
        extra={"peek_mode": True, "vibe_mode": scheduler.vibe.get_mode(umo).value if sess else "chill_fade"},
    )
    ctx = await scheduler.hub.bus.run_middleware("before_reply_context", ctx)

    parsed: list[dict[str, Any]] = []
    total_chars = 0
    total_tokens = 0
    for idx, raw_block in enumerate(ctx.system_blocks):
        if not raw_block or not raw_block.strip():
            continue
        source, tag, title, content = _classify_block(raw_block, idx)
        chars = len(content)
        est = _estimate_tokens(content)
        total_chars += chars
        total_tokens += est
        parsed.append(
            {
                "source": source,
                "tag": tag,
                "title": title,
                "content": content,
                "chars": chars,
                "est_tokens": est,
            }
        )

    for block in parsed:
        block["share_pct"] = round((block["est_tokens"] / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0

    return {
        "umo": umo,
        "group_id": group_id,
        "persona_id": persona_id,
        "query": query,
        "blocks": parsed,
        "block_count": len(parsed),
        "total_chars": total_chars,
        "total_est_tokens": total_tokens,
    }


async def dispatch_proactive_outreach(
    scheduler: CoreDialogueScheduler,
    *,
    umo: str,
    text: str,
    group_id: str = "",
    persona_id: str = "",
    reason: str = "proactive_outreach",
    attachments: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    before_segment: Callable[[], Awaitable[bool]] | None = None,
    on_receipt: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Safe proactive outreach delivery enforcing scope, cooldown, hourly quota, and pacing."""
    from .reply_output import public_text

    extra_meta = dict(metadata) if isinstance(metadata, dict) else {}
    # Capture the scheduler's intent before draft middleware can alter metadata.
    trigger = extra_meta.get("autonomy_trigger")
    if trigger is None and reason in {"autonomy:musing", "autonomy:discussion"}:
        trigger = "scheduled"  # Legacy opener metadata predates trigger attribution.
    automatic = extra_meta.get("autonomy") and reason.startswith("autonomy:") and trigger in ("scheduled", "postscript")
    continuation = bool(trigger == "postscript" or extra_meta.get("postscript") or extra_meta.get("followup_cue_id"))
    base_meta = {**extra_meta, "proactive": True, "reason": reason}
    clean = public_text(text).strip()
    if text and text.strip() and not clean:
        return {"sent": False, "reason": "non_public_draft"}
    clean_attachments = validate_outreach_attachments(scheduler, attachments) or []
    if not clean and not clean_attachments:
        raise ValueError("主动外联内容 'text' 不能为空。")
    existing_sess = scheduler._sessions.get(umo)
    persisted_sess = scheduler.store.get_session(umo) if existing_sess is None else None
    if existing_sess is not None:
        is_private, gid = existing_sess.is_private, existing_sess.group_id
    elif persisted_sess is not None:
        gid = str(persisted_sess.get("group_id") or "")
        is_private = not bool(gid)
    else:
        gid = scope.actual_group(umo)
        is_private = not gid
    if (group_id and group_id != gid) or (is_private and gid) or (not gid and not scope.private_key(umo) and not existing_sess and not persisted_sess):
        return {"sent": False, "reason": "scope_mismatch"}
    if not scheduler.config.is_scope_enabled(gid, is_private=is_private, umo=umo):
        return {"sent": False, "reason": "scope_disabled"}

    def autonomy_allowed() -> bool:
        allowed = scheduler.runtime_tuning.get("autonomy_groups")
        return not extra_meta.get("autonomy") or (not is_private and (not allowed or scope.matches(allowed, gid, umo)))

    if not autonomy_allowed():
        return {"sent": False, "reason": "scope_disabled"}
    if scheduler.is_shadow_mode_for(gid, umo=umo):
        return {"sent": False, "reason": "shadow_mode"}
    now = time.time()
    resolver = getattr(scheduler, "outreach_account", None) if extra_meta.get("autonomy") else None
    account = existing_sess.bot_id if existing_sess else "bot"
    if resolver:
        known = account if account != "bot" else ""
        account = resolver(umo, known)
        if not account or account == "bot" or (known and known != account):
            return {"sent": False, "reason": "account_unavailable"}
        if existing_sess and not known:
            existing_sess.bot_id = account
    sess = scheduler._get_or_create_session(umo, group_id=gid, is_private=is_private, persona_id=persona_id, bot_id=account)
    stamp = SessionStamp.capture(scheduler, sess)

    def same_origin() -> bool:
        return stamp.current(scheduler) and (not resolver or resolver(umo, account) == account)

    if existing_sess is None and persisted_sess is not None and sess.turn_count == int(persisted_sess.get("turn_count") or 0):
        # Creating a session to deliver an opener isn't an inbound chat event.
        sess.last_activity = float(persisted_sess.get("last_activity") or 0.0)
    if sess.cooldown_until > now:
        return {"sent": False, "reason": "cooldown_active"}
    if not hourly_quota_left(scheduler, umo, now):
        return {"sent": False, "reason": "hourly_quota_exceeded"}
    mode = scheduler.vibe.get_mode(umo, now=now)
    draft = ReplyDraft(umo=umo, group_id=gid, persona_id=persona_id or sess.persona_id, text=clean,
                       attachments=list(clean_attachments), metadata=base_meta)
    draft = await scheduler.hub.bus.run_middleware("after_reply_draft", draft)
    draft.text = scheduler.pacer.style_shaper.clean_media_placeholders(public_text(draft.text))
    if draft.suppress or (not draft.text.strip() and not draft.attachments):
        return {"sent": False, "reason": "suppressed_by_middleware"}
    single_opener = bool(extra_meta.get("reading_opener") and extra_meta.get("autonomy"))
    plan = (
        await scheduler._invoke_pacer(
            text=draft.text,
            mode=mode,
            input_text="",
            mpm=scheduler.vibe.get_telemetrics(umo, now=now).mpm,
            is_private=is_private,
            **({"max_fragments": 1} if single_opener else {}),
        )
        if draft.text.strip()
        else PacedPlan(segments=[PacedSegment(text="", delay_seconds=0.0)], mode=mode.value)
    )
    if single_opener and len(plan.segments) > 1:
        # Extensions can ignore max_fragments. Keep their revised text and opening delay,
        # without turning one thought into several deliveries or dropping the tail.
        first = plan.segments[0]
        merged = " ".join(part.text.strip() for part in plan.segments if part.text.strip())
        plan = PacedPlan(segments=[PacedSegment(text=merged, delay_seconds=first.delay_seconds)],
                         total_delay_seconds=first.delay_seconds, mode=plan.mode, backend=plan.backend)
    if extra_meta.get("autonomy") and extra_meta.get("followup_cue_id"):
        # The autonomous decision approved one specific follow-up. A draft middleware or a
        # custom pacer must not replace that question with a new commitment or another topic,
        # while normal StyleShaper normalization (e.g. stripping markdown) stays allowed.
        actual_text = "".join(seg.text for seg in plan.segments if seg.text)
        expected_raw = "".join(clean.split())
        expected_shaped = "".join(scheduler.pacer.style_shaper.adapt(clean, mode).split())
        actual_compact = "".join(actual_text.split())
        if not actual_compact or actual_compact not in {expected_raw, expected_shaped}:
            return {"sent": False, "reason": "followup_changed"}
    sent_segments: list[str] = []
    sent_attachments: list[dict[str, Any]] = []
    platform_ids: list[str] = []
    first_sent: list[float] = []
    if scheduler._segment_sender is None and (
        reason == "group_affairs" or extra_meta.get("autonomy") or reason.startswith("steam")
        or scheduler.runtime_tuning.get("proactive_quota_enabled", True)
    ):
        return {"sent": False, "reason": "sender_unavailable"}

    reservation = OutreachReservation(scheduler, umo)
    interrupted = dispatch_started = False
    release_ambient: Callable[[], None] | None = None
    blocked_reason = ""

    def _confirmed(timestamp: float) -> None:
        first_sent.append(timestamp)
        # This runs once even if pacing is cancelled after the first bubble.
        if automatic and (draft.persona_id or "default") == (stamp.persona_id or "default"):
            try:
                if same_origin():
                    scheduler.room_budget.record_bot_reply(umo, now=timestamp, is_ambient=not continuation)
            except Exception as exc:
                logging.getLogger(__name__).warning("Outreach rhythm update failed (%s)", type(exc).__name__)
        if release_ambient:
            release_ambient()
        reservation.finish(timestamp)

    async def _admitted() -> bool:
        nonlocal interrupted, dispatch_started, release_ambient, blocked_reason
        with reservation.rechecking():
            interrupted = before_segment is not None and not await before_segment()
        interrupted = (interrupted or not autonomy_allowed() or not same_origin() or sess.cooldown_until > time.time()
                       or not scheduler.config.is_scope_enabled(gid, is_private=is_private, umo=umo)
                       or scheduler.is_shadow_mode_for(gid, umo=umo))
        # Reserve once after asynchronous checks. Later bubbles belong to the admitted turn.
        if automatic and not continuation and not interrupted and not dispatch_started:
            if (draft.persona_id or "default") != (stamp.persona_id or "default"):
                interrupted = True
                return False
            budget = scheduler.room_budget
            budget.bind_split_session(umo, group_id=gid, bot_id=stamp.bot_id, persona_id=stamp.persona_id)
            profile = scope.profile(scheduler.get_group_profiles(), gid, umo)[0]
            presence = profile.get("presence_knob") or scheduler.config.presence_knob
            allowed, blocked_reason = budget.check_ambient_allowed(umo, presence_knob=presence)
            if not allowed:
                return False
            release_ambient = budget.reserve_ambient(umo)
        if not interrupted:
            dispatch_started = True
        return not interrupted

    async def _deliver() -> None:
        delivered_texts, _ = await deliver_paced_segments(
            scheduler, umo=umo, group_id=gid, plan=plan, attachments=draft.attachments,
            base_meta=base_meta, is_private=is_private, before_segment=_admitted,
            on_first_send=_confirmed, on_dispatch_cancelled=reservation.abandon,
            sent_attachments_out=sent_attachments, platform_msg_ids_out=platform_ids,
        )
        sent_segments.extend(delivered_texts)

    if not reservation.acquire():
        return {"sent": False, "reason": "hourly_quota_exceeded"}
    try:
        if before_segment is not None:
            await scheduler.budget.run("background", _deliver, provider_id="proactive", acquire_timeout=110.0)
        else:
            await scheduler.budget.run("background", _deliver, provider_id="proactive")
    except BudgetBusyError:
        if reason == "group_affairs" and not dispatch_started:
            return {"sent": False, "reason": "budget_busy", "dispatch_started": False}
        raise
    except DeliveryUncertain:
        # Do not count a success or let a second concurrent request reuse an
        # in-flight slot after an ambiguous OneBot timeout. A lease expires in an hour.
        reservation.abandon()
        raise
    finally:
        if release_ambient:
            release_ambient()
        reservation.finish()
    if not first_sent or not (sent_segments or sent_attachments):
        result = {"sent": False, "reason": blocked_reason or ("delivery_interrupted" if interrupted else "no_delivery")}
        if reason == "group_affairs":
            result["dispatch_started"] = dispatch_started
        return result
    sent_at = first_sent[0]
    actual = "\n".join(seg for seg in sent_segments if seg)
    bot_mid = platform_ids[0] if platform_ids else f"b_{uuid.uuid4().hex[:12]}"
    result = {"sent": True, "segments": sent_segments, "attachments": sent_attachments, "reason": reason,
              "sent_at": sent_at, "platform_msg_ids": platform_ids, "bot_id": stamp.bot_id}
    if not same_origin():
        return {**result, "stale_receipt": True}
    if on_receipt:
        await on_receipt(result)
    if not same_origin():
        return {**result, "stale_receipt": True}
    if base_meta.get("autonomy") and actual:
        async with sess.lock:
            if not same_origin():
                return {**result, "stale_receipt": True}
            # Only verified autonomous openers, never replies to an earlier promise or postscript.
            own_topic = bool(platform_ids and reason in {"autonomy:musing", "autonomy:discussion"}
                             and not (base_meta.get("postscript") or base_meta.get("followup_cue_id")))
            # Each QQ bubble can be quoted independently. Preserve the original source ID.
            for idx, mid in enumerate(platform_ids or [bot_mid]):
                segment = sent_segments[idx] if len(platform_ids) == len(sent_segments) else actual
                sess.dag.add_message(msg_id=mid, user_id=sess.bot_id, sender_name=sess.bot_id,
                                     text=segment, timestamp=sent_at, is_bot=True, metadata={
                                         "autonomy": True, "own_topic": own_topic,
                                         "opener_persona": draft.persona_id,
                                     })
            sess.last_reply_at = max(sess.last_reply_at, sent_at)
            sess.last_activity = max(sess.last_activity, sent_at)
            scheduler._persist_session_locked(sess, mode)
    await scheduler.hub.bus.emit(
        "after_reply_sent",
        ReplySentEvent(
            umo=umo, group_id=gid, reply_text=actual, segments=sent_segments,
            persona_id=draft.persona_id, timestamp=sent_at,
            metadata={**base_meta, "attachments": sent_attachments, "bot_msg_id": bot_mid,
                      "platform_msg_ids": platform_ids},
        ),
    )
    return result
