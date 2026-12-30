"""Common draft, last-moment checks, receipt and quota handling for openers and postscripts."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any

from .. import defaults as d
from ..sdk import estimate_tokens
from ..sdk.expression import wrong_voice
from . import autonomy_feedback, autonomy_life, autonomy_receipts
from .autonomy_decision import build_speak_prompt, clean_draft, opening_terms
from .autonomy_gate import candidate_groups, intent_allows_group, local_day
from .autonomy_opening import OPENING_SOURCES, REWRITABLE, SINGLE_MESSAGE, limited
from .budget import BackgroundPreemptedError, BudgetBusyError
from .growth_context import valid_offer

logger = logging.getLogger("chat_dynamics.autonomy.delivery")
_INTENTS = "/api/dynamics/world/autonomy/intents"
_CUES = "/api/dynamics/memory/autonomy/candidates"


def new_intent(pid: str, group: dict[str, Any], thought: str, *, now: float, post: dict[str, Any] | None = None,
               defer_minutes: int = 0) -> dict[str, Any]:
    gid, umo = group["group_id"], group["umo"]
    source = "postscript" if post else "spontaneous"
    ref = str((post or {}).get("bot_msg_id") or (post or {}).get("reply_ts") or "")
    stamp = ref if post else str(int(now // 3600))
    key = hashlib.sha256(f"{pid}|{umo}|{stamp}|{thought}".encode()).hexdigest()[:24]
    return {
        "persona_id": pid, "kind": "postscript" if post else "musing", "source": source,
        "source_ref": f"reply:{ref}" if post else "", "topic": thought[:80], "draft_text": thought[:500],
        "audience_scope": f"group:{gid}", "target_umos": [umo], "heat": 0.8 if post else 0.5,
        "dedupe_key": f"{source}:{key}",
        "ttl_seconds": 900 if post else (max(7200, defer_minutes * 60 + 3600) if defer_minutes else 1800),
    }


async def check_cue(service: Any, pid: str, umo: str, intent: dict[str, Any]) -> int:
    """Re-read pending, non-private and non-hidden memory cues before using them."""
    ref = str(intent.get("source_ref") or "")
    if not ref.startswith("followup:") or not ref[9:].isdigit():
        return 0
    cue_id = int(ref[9:])
    res = await service._call("GET", _CUES, params={"persona_id": pid, "umo": umo, "cue_id": cue_id, "limit": 1})
    for cue in (res or {}).get("items", []):
        if (cue.get("umo") == umo and cue.get("source_ref") == ref and cue.get("persona_id") in (pid, "")
                and str(cue.get("summary") or "").strip() == str(intent.get("draft_text") or "").strip()):
            facts = cue.get("event") or {}
            if "cue_facts" in intent and facts != intent["cue_facts"]:
                return 0
            intent["cue_facts"] = facts
            return cue_id
    return 0


def recent_texts(service: Any, pid: str, umo: str, now: float) -> tuple[list[str], list[str], list[str]]:
    rows = service.store.fetchall(
        "SELECT c.umo,c.draft_text,o.outcome FROM autonomy_cycles c LEFT JOIN autonomy_outcomes o "
        "ON c.cycle_id=o.cycle_id AND c.umo=o.umo WHERE c.persona_id=? AND c.mode='live' AND c.action='speak' "
        "AND c.created_at>=? ORDER BY c.created_at DESC LIMIT 48", (pid, now - 86400),
    )
    # Only this room's messages go to the drafting model. The rest stay local for deduplication.
    own = [r for r in rows if r["umo"] == umo]
    unanswered = [r["draft_text"] for r in own if r["outcome"] in {"pending", "ignored", "negative"}]
    return [r["draft_text"] for r in own], [r["draft_text"] for r in rows], unanswered


def repeated_topic(text: str, unanswered: list[str]) -> bool:
    terms = opening_terms(text)
    for old in unanswered:
        other = opening_terms(old)
        common = terms & other
        if common and (len(common) >= 2 or common == terms or common == other):
            return True
    return False


async def draft_and_send(service: Any, *, pid: str, mode: str, group: dict[str, Any], ws: dict[str, Any],
                         cycle_id: str, now: float, started_mono: float, decision: dict[str, Any],
                         target: dict[str, Any] | None = None, post: dict[str, Any] | None = None,
                         trigger: str = "scheduled") -> dict[str, Any]:
    gid, umo = group["group_id"], group["umo"]
    thought = str((post or {}).get("seed") or decision.get("new_thought") or "").strip()
    intent = target if target is not None else new_intent(pid, group, thought, now=now, post=post)
    iid = str(intent.get("intent_id") or "")
    prefix = "postscript_" if post else ""
    report = {"action": "stay", "umo": umo, "intent_id": iid, "decision_json": decision,
              "llm_calls": 0, "tokens_in": 0, "tokens_out": 0}

    def finish(reason: str, **kw: Any) -> dict[str, Any]:
        return {**report, "intent_id": iid, "reason": reason, **kw}

    def elapsed_time() -> float:
        return now + max(0.0, time.monotonic() - started_mono)

    def current() -> bool:
        if mode != service.mode() or mode == "off":
            return False
        if intent.get("source") == "life_action":
            if not autonomy_life.sharing(service) or umo in autonomy_life.excluded(
                service, pid, (intent.get("payload") or {}).get("operation", ""), elapsed_time()
            ):
                return False
        if service._last_activity(umo) > float(group.get("last_activity") or 0.0):
            return False
        session = service.scheduler._sessions.get(umo)
        if session is not None and int(getattr(session, "turn_count", 0) or 0) > int(group.get("turn_count") or 0):
            return False
        if post and elapsed_time() - float(post["reply_ts"]) > d.DEFAULT_AUTONOMY_POSTSCRIPT_TTL_SECONDS:
            return False
        if float(intent.get("expires_at") or 0.0) and float(intent["expires_at"]) <= elapsed_time():
            return False
        if any(key[0] == umo and active for key, active in getattr(service.scheduler, "_active_deliveries", {}).items()):
            return False
        return True

    async def mutate(action: str, **extra: Any) -> dict[str, Any]:
        res = await service._call("POST", _INTENTS, body={
            "action": action, "persona_id": pid, "intent_id": iid, "claimed_by": cycle_id,
            "for_autonomy": True, **extra,
        })
        return res if isinstance(res, dict) else {}

    if not current() or not intent_allows_group(intent, umo=umo, group_id=gid):
        return finish("context_changed")
    if iid and service.repo.delivered_intents([iid]):
        return finish("already_sent")
    if not await valid_offer(service, pid, umo, intent):
        return finish("source_unavailable")
    cue = 0
    if intent.get("source") == "memory":
        cue = await check_cue(service, pid, umo, intent)
        if not cue:
            return finish("cue_unavailable")
    if mode == "shadow" and not service.tuning.get("autonomy_shadow_generate_text", True):
        return finish(prefix + "shadow_candidate", action="speak",
                      decision_json={**decision, "shadow": True, "text_skipped": True})
    own, previous, unanswered = recent_texts(service, pid, umo, now)
    single = intent.get("source") in SINGLE_MESSAGE and not post
    seed = str(intent.get("draft_text") or intent.get("topic") or "")
    if single and repeated_topic(seed, unanswered):
        return finish("unanswered_topic")
    lines = service._recent_lines(umo)
    if post:
        previous.append(thought)
    previous.extend(line[4:] for line in lines if line.startswith("[我] "))
    source = str(intent.get("source") or "")
    strategy = autonomy_feedback.expression_strategy(service.store, pid, umo, source, now)
    if strategy:
        decision = {**decision, "expression_strategy": strategy}
        report["decision_json"] = decision
    speaking = dict(
        state=ws.get("autonomy") or {}, clock=ws.get("clock") or {}, character=ws.get("character"),
        intent=intent, thought=thought, group_id=gid, recent_lines=lines,
        idle_minutes=group.get("idle_minutes", 0), prior_openers=own, strategy=strategy,
    )
    reading = intent.get("source") == "reading" and not post
    for attempt in range(2):
        system, user = build_speak_prompt(**speaking, retry=bool(attempt))
        cost = estimate_tokens(system + user)
        report["llm_calls"] += 1
        report["tokens_in"] += cost
        try:
            raw = await service._call_llm(prompt=user, system=system, provider_id=service._provider_id(speak=True),
                                          umo=umo, timeout=d.DEFAULT_AUTONOMY_LLM_TIMEOUT)
        except BudgetBusyError as exc:
            if isinstance(exc, BackgroundPreemptedError):
                return finish("foreground_preempted")
            return finish("budget_busy", llm_calls=report["llm_calls"] - 1, tokens_in=report["tokens_in"] - cost)
        except Exception as exc:
            logger.info("Autonomy draft failed for %s: %s", pid, type(exc).__name__)
            return finish(prefix + "provider_error")
        report["tokens_out"] += estimate_tokens(raw)
        text, error = clean_draft(raw, intent=intent, prior=previous, context=lines, character=ws.get("character"))
        rewrite = (reading and error in REWRITABLE) or (error == "voice_mismatch" and iid and not post)
        if attempt or not rewrite:
            break
        # No retry for deliberate silence, duplicates, unsafe output or a changed room.
        # Never supply the rejected draft to the next request or send it as a fallback.
        if not current():
            return finish("context_changed")
        available = await service._list_intents(pid)
        live = next((i for i in available if i.get("intent_id") == iid), None)
        fields = ("source", "source_ref", "draft_text", "topic", "reading", "status", "next_consider_after",
                  "target_umos", "target_umo", "audience_scope", "expires_at")
        if not live or not intent_allows_group(live, umo=umo, group_id=gid) or any(
            live.get(k) != intent.get(k) for k in fields
        ):
            return finish("source_changed")
        if not current():
            return finish("context_changed")
        decision = {**decision, "opening_retry": error}
        report["decision_json"] = decision
    if error:
        return finish(prefix + error)
    if single and repeated_topic(text, unanswered):
        return finish("unanswered_topic")
    if reading:
        info = intent.get("reading") or {}
        basis = seed + " " + str(intent.get("topic") or "")
        if not limited(info) or (info.get("source_kind") == "ebook" and info.get("watch_mode") in {"book_chapter", "book_excerpt", "full_text"}):
            basis += " " + str(info.get("digest") or "")[:180]
        if not opening_terms(basis).intersection(opening_terms(text)):
            return finish("off_topic")
    if not current():
        return finish("context_changed")
    if mode == "shadow":
        return finish(prefix + "shadow_candidate", action="speak", draft_text=text,
                      decision_json={**decision, "shadow": True})

    # Only take a live lease after generation. A skip, a shadow sample or a failed
    # model call cannot leave a follow-up that gets sent by a different future cycle.
    fresh = await service._get_world_state(pid)
    if not fresh or str(fresh.get("persona_id") or pid) != pid:
        return finish("world_unavailable")
    if cue and not await check_cue(service, pid, umo, intent):
        return finish("cue_unavailable")
    clock = dict(fresh.get("clock") or {})
    if not iid:
        created = await mutate("create", **intent)
        saved = ((created.get("data") or {}).get("intent") or {})
        iid = str(saved.get("intent_id") or "")
        if not iid:
            return finish(prefix + "intent_failed")
        intent = {**intent, **saved}
    if not current() or not intent_allows_group(intent, umo=umo, group_id=gid):
        if target is None and intent.get("status") == "pending":
            await mutate("drop", reason="context_changed")
        return finish("context_changed")
    # Create may return a previous intent via its dedupe key, including a postscript.
    if service.repo.delivered_intents([iid]):
        return finish("already_sent")
    claim = await mutate("claim", umo=umo, group_id=gid)
    if not claim.get("ok"):
        return finish(prefix + "claim_failed")
    claimed = ((claim.get("data") or {}).get("intent") or {})
    if any(claimed.get(key) != intent.get(key) for key in ("draft_text", "source_ref", "audience_scope", "target_umos")
           if key in claimed):
        await mutate("release")
        return finish("source_changed")

    def can_send() -> bool:
        if not current() or service.mode() != "live" or service.repo.delivered_intents([iid]):
            return False
        rows = candidate_groups(service.scheduler, service.repo, pid, tuning=service.tuning,
                                now=elapsed_time(), clock=clock, allow_active=bool(post))
        return any(g["umo"] == umo and g["group_id"] == gid for g in rows)

    if not can_send():
        if target is None:
            await mutate("drop", reason="context_changed")
        else:
            await mutate("release")
        return finish("context_changed")

    async def valid_source() -> bool:
        checked = await mutate("check", umo=umo, group_id=gid)
        if not checked.get("ok"):
            return False
        row = ((checked.get("data") or {}).get("intent") or {})
        if reading and (not row.get("reading") or row.get("source") != "reading" or row.get("persona_id") != pid
                        or row.get("intent_id") != iid or row.get("claimed_by") != cycle_id
                        or row.get("status") != "claimed" or row.get("payload") != intent.get("payload")):
            return False
        if not intent_allows_group(row, umo=umo, group_id=gid):
            return False
        if any(row.get(key) != intent.get(key) for key in ("draft_text", "source_ref", "reading") if key in intent):
            return False
        if not await valid_offer(service, pid, umo, row):
            return False
        return not cue or bool(await check_cue(service, pid, umo, intent))

    async def before_segment() -> bool:
        # Budget waits, pacing, moderation and new messages can all invalidate a draft.
        if not current() or elapsed_time() - now > d.DEFAULT_AUTONOMY_POSTSCRIPT_TTL_SECONDS:
            return False
        if not (reading or cue) and not await valid_source():
            return False
        current_ws = await service._get_world_state(pid)
        if not current_ws or str(current_ws.get("persona_id") or pid) != pid:
            return False
        if wrong_voice(text, current_ws.get("character")):
            return False
        clock.update(current_ws.get("clock") or {})
        # Recheck subscriptions and memory visibility after the asynchronous World refresh.
        if (reading or cue) and not await valid_source():
            return False
        if not can_send():
            return False
        receipts[umo, pid] = pending
        return True

    metadata = {"autonomy_intent_id": iid, "cycle_id": cycle_id, "autonomy": True,
                "autonomy_trigger": "postscript" if post else trigger}
    if single:
        # Core uses this existing flag to cap pacing and merge custom fragments.
        metadata["reading_opener"] = True
    if post:
        metadata["postscript"] = True
    if cue:
        metadata["followup_cue_id"] = cue
    pending: dict[tuple[str, str], float] = {}
    receipts = getattr(service, "pending_stops", {})
    recorded = False
    actual = ""

    async def persist_receipt(result):
        nonlocal decision, recorded, actual
        sent_at = float(result.get("sent_at") or now)
        timezone = str(clock.get("timezone") or "Asia/Shanghai")
        ids = list(result.get("platform_msg_ids") or [])[:12]
        stale = result.get("stale_receipt")
        actual = "" if stale else "\n".join(seg for seg in result.get("segments") or [] if seg) or text
        decision = {**decision, "receipt_count": len(ids)}
        detail = {"platform_msg_ids": ids, "day": local_day(timezone, sent_at), "timezone": timezone,
                  "persona_id": pid, "bot_id": str(result.get("bot_id") or "")}
        if stale:
            decision = {"stale_receipt": True, "receipt_count": len(ids)}
        elif source == "goal":
            decision["work_sent"] = True
            detail["work_revision"] = (intent.get("payload") or {}).get("work_revision")
        elif source == "life_action":
            decision.update(life_event=intent.get("source_ref"), life_operation=(intent.get("payload") or {}).get("operation"))
            if decision["life_operation"] in autonomy_life.NAMES:
                detail["life_operation"] = decision["life_operation"]
        elif source in OPENING_SOURCES and ids and not post:
            detail.update(opening_source=source, form=autonomy_feedback.opening_form(actual))
        autonomy_receipts.record_delivery(service, cycle_id, umo, iid, sent_at,
                                          detail=detail, decision=decision, draft_text=actual)
        recorded = True
        if stale:
            service.repo.finish_outcome(cycle_id, "stale", now=sent_at)
        elif pending:
            await autonomy_feedback.consume_stop(service, cycle_id, pid, pending, ids, sent_at)

    try:
        result = await service.scheduler.send_proactive_outreach(
            umo=umo, text=text, group_id=gid, persona_id=pid,
            reason=f"autonomy:{intent.get('kind') or 'musing'}", metadata=metadata, before_segment=before_segment, on_receipt=persist_receipt,
        )
    except BudgetBusyError as exc:
        if isinstance(exc, BackgroundPreemptedError):
            await mutate("drop", reason="delivery_uncertain")
            return finish("delivery_uncertain")
        await mutate("drop" if target is None else "release", reason="budget_busy")
        return finish("budget_busy")
    except Exception as exc:
        # A transport exception may be after delivery. Don't release for automatic re-send.
        logger.warning("Autonomy delivery uncertain, cycle %s: %s", cycle_id, type(exc).__name__)
        await mutate("drop", reason="delivery_uncertain")
        return finish("delivery_uncertain")
    finally:
        if receipts.get((umo, pid)) is pending:
            receipts.pop((umo, pid), None)
    if not isinstance(result, dict) or not result.get("sent"):
        why = str((result or {}).get("reason") or "unknown")[:60]
        if target is None:
            await mutate("drop", reason=why)
        else:
            await mutate("release", failed=why not in {
                "delivery_interrupted", "cooldown_active", "shadow_mode", "account_unavailable",
                "ambient_cooldown", "ambient_rate_limit", "ghost_mode",
            })
        return finish(prefix + "send_blocked:" + why, draft_text=text)

    if not recorded:
        await persist_receipt(result)
    sent_at = float(result.get("sent_at") or now)
    marked = await autonomy_receipts.mark_sent(service, pid, cycle_id, iid, umo, sent_at)
    if not marked:
        logger.warning("Autonomy sent but intent not settled: %s", cycle_id)
    if result.get("stale_receipt"):
        return finish("stale_receipt", action="speak", decision_json={**decision, "intent_settled": marked})
    await service._adjust_state(pid, {"social_drive": -6.0 if post else -10.0, "boredom": -3.0 if post else -6.0}, sent_at)
    return finish("postscript" if post else decision.get("reason") or "sent", action="speak", draft_text=actual,
                  decision_json={**decision, "intent_settled": marked})
