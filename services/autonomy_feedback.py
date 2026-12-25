"""Attribution for proactive group messages. No chat text is copied into the outcome journal."""

from __future__ import annotations

import re
from typing import Any

from . import autonomy_receipts
from .autonomy_decision import normalize_utterance
from .autonomy_gate import local_day
from .turn_input import standalone_stop


def _refusal(text: str, names=()) -> bool:
    # Only an independent request can change future sharing. The normal ingress
    # can still interrupt an ongoing reply for a compound request.
    return standalone_stop(text, names) or bool(re.fullmatch(
        r"(?:麻烦|请你?)?(?:别|不要)(?:再)?(?:分享(?:这个|这件事)?|烦我|打扰|来)了?[！!。啊呀\s]*",
        str(text or "").strip(),
    ))


def _other_recipient(mentions: list, bot: str, explicit: bool) -> bool:
    targets = {str(x) for x in mentions or [] if x}
    return bool(targets and (targets != {bot} if bot else not explicit or len(targets) > 1))


def _send_day(row: dict, detail: dict) -> str:
    # The scheduler charged this day at delivery. A later quote can cross midnight
    # or arrive after the persona's timezone was edited.
    return str(detail.get("day") or local_day(str(detail.get("timezone") or "Asia/Shanghai"), row["sent_at"]))


async def _refuse(service: Any, row: dict, detail: dict, *, now: float, work_persona: str = "") -> bool:
    changed = service.repo.record_refusal(
        row, now=now, day=_send_day(row, detail), limit=int(service.tuning.get("autonomy_ignore_streak_limit", 2)),
        evidence=detail, work_persona=work_persona,
    )
    if changed and work_persona:
        await autonomy_receipts.settle_stop(service, work_persona, row)
    return changed


async def stop_on_quote(service: Any, event: Any) -> None:
    """Apply an exact live receipt before a standalone stop skips the decision snapshot."""
    meta = event.metadata or {}
    reply_to = str(meta.get("reply_to_id") or "")
    if (not reply_to or not event.group_id or event.is_bot or meta.get("is_private")
            or meta.get("at_all") or not event.sender_id
            or str(event.sender_id) in {str(x) for x in service.tuning.get("peer_bot_ids") or ()}):
        return
    names = getattr(getattr(service.scheduler, "config", None), "bot_names", ()) or ()
    if not _refusal(event.text, (*names, *(meta.get("mentioned_ids") or ()))):
        return
    from . import growth_context as gc
    pid = event.persona_id or "default"
    if gc.rooms(service, pid).get(event.umo) != event.group_id:
        return
    records = service.store.fetchall(
        "SELECT o.*,c.decision_json FROM autonomy_outcomes o LEFT JOIN autonomy_cycles c USING(cycle_id) "
        "WHERE o.umo=? AND o.sent_at BETWEEN ? AND ? AND json_valid(o.detail_json) "
        "AND ((c.persona_id=? AND c.umo=o.umo AND c.mode='live' AND c.action='speak') "
        "OR (c.cycle_id IS NULL AND json_extract(o.detail_json,'$.persona_id')=?)) "
        "AND EXISTS(SELECT 1 FROM json_each(o.detail_json,'$.platform_msg_ids') WHERE CAST(value AS TEXT)=?) "
        "ORDER BY o.sent_at DESC LIMIT 1", (event.umo, event.timestamp-30*86400, event.timestamp, pid, pid, reply_to))
    for row in records:
        detail = service.store.loads_json(row["detail_json"], {})
        bot = str(detail.get("bot_id") or "")
        author = str(meta.get("reply_to_sender_id") or meta.get("reply_sender_id") or "")
        if (str(event.sender_id) in {"bot", bot} or (bot and author and author != bot)
                or _other_recipient(meta.get("mentioned_ids"), bot, getattr(event, "mentions_bot", False))
                or not _refusal(event.text, (*names, bot))):
            return
        decision = service.store.loads_json(row.get("decision_json"), {}) or {}
        work = decision.get("work_sent", detail.get("work_sent")) is True
        detail.update(signal="quoted_id", delay_seconds=round(event.timestamp - row["sent_at"], 1))
        await _refuse(service, row, detail, now=event.timestamp, work_persona=pid if work else "")
        return


def _topic_match(left: str, right: str) -> bool:
    """A near-term mention still needs a content anchor in the proactive message."""
    a, b = normalize_utterance(left), normalize_utterance(right)
    if min(len(a), len(b)) < 3:
        return False
    simple = {"我觉得", "你觉得", "怎么了", "有没有", "是不是", "不知道", "你们都", "要不要", "什么事", "好像是"}
    return any(a[i:i+3] not in simple and a[i:i+3] in b for i in range(len(a) - 2))


def attribute(store: Any, row: dict[str, Any], cycle: dict[str, Any], *, peer_bots: set[str], anchors: list | None = None) -> dict[str, Any]:
    detail = store.loads_json(row.get("detail_json"), {}) or {}
    sent_at = float(row["sent_at"])
    end = float(row["window_ends_at"])
    ids = {str(mid) for mid in detail.get("platform_msg_ids", []) if mid}
    text = str(cycle.get("draft_text") or "")
    originals = {normalize_utterance(t) for t in [text, *text.splitlines()] if t.strip()}
    users = store.fetchall(
        "SELECT user_id,msg_id,created_at,reply_to_id,reply_to_text,reply_to_sender_id,explicit_reply_to_bot,explicit_mention,"
        "trigger_text,mentioned_ids_json FROM decision_snapshots WHERE umo=? AND created_at>? AND created_at<=? "
        "ORDER BY created_at,decision_id",
        (row["umo"], sent_at, end),
    )
    # Decision snapshots sample low-priority chatter. Include the complete decision log
    # when deciding whether a mention was the first response after the opener.
    first = True
    matched = None
    excluded = {"", "bot", str(detail.get("bot_id") or ""), *peer_bots}
    first_log = store.fetchone(
        "SELECT msg_id,created_at FROM decision_log WHERE umo=? AND created_at>? AND created_at<=? "
        "AND user_id NOT IN (SELECT value FROM json_each(?)) ORDER BY created_at,id LIMIT 1",
        (row["umo"], sent_at, end, store.dumps_json(sorted(excluded))),
    )
    for msg in users:
        uid = str(msg["user_id"] or "")
        if uid in excluded:
            continue
        mid = str(msg.get("reply_to_id") or "")
        quoted = normalize_utterance(msg.get("reply_to_text") or "")
        delay = float(msg["created_at"]) - sent_at
        match = ""
        if mid and mid in ids:
            match = "quoted_id"
        elif (not ids or not mid) and msg["explicit_reply_to_bot"] and quoted and quoted in originals:
            match = "quoted_text"
        elif (first and delay <= 120 and msg["explicit_mention"] and not mid and not quoted
              and (not first_log or first_log["msg_id"] == msg["msg_id"] or first_log["created_at"] > msg["created_at"])
              and len(store.loads_json(msg["mentioned_ids_json"], []) or []) <= 1
              and _topic_match(text, str(msg.get("trigger_text") or ""))):
            match = "direct_topic"
        first = False
        if match:
            bot = str(detail.get("bot_id") or "")
            if ((bot and msg["reply_to_sender_id"] and msg["reply_to_sender_id"] != bot)
                    or _other_recipient(store.loads_json(msg["mentioned_ids_json"], []), bot, msg["explicit_mention"])):
                continue
            negative = _refusal(str(msg["trigger_text"] or ""), (detail.get("bot_id"),))
            result = {**detail, "signal": match, "delay_seconds": round(delay, 1),
                      "outcome": "negative" if negative else "replied"}
            # A later attributed stop takes precedence even for ordinary openers.
            if negative:
                return result
            matched = matched or result
            if anchors is not None and len(anchors) < 4 and msg["msg_id"]:
                anchors.append({"message_id": str(msg["msg_id"]), "sender_id": uid, "timestamp": msg["created_at"]})
    if matched:
        return matched
    # Both are unconfirmed for the World receipt and the daily safety streak.
    # The signal determines whether we have evidence for social learning.
    return {**detail, "signal": "no_activity" if first and not first_log else "no_direct_response", "outcome": "ignored"}


async def resolve_due(service: Any, now: float) -> None:
    await autonomy_receipts.reconcile(service)
    repo = service.repo
    peers = {str(x) for x in service.tuning.get("peer_bot_ids") or ()}
    for row in repo.due_outcomes(now):
        cycle_id = str(row["cycle_id"])
        cyc = repo.get_cycle(cycle_id) or {}
        if not cyc:
            saved = service.store.loads_json(row.get("detail_json"), {})
            if saved.get("work_sent") is True and saved.get("persona_id"):
                cyc = {"mode": "live", "action": "speak", "persona_id": saved["persona_id"],
                       "decision": {"work_sent": True}}
        umo = str(row["umo"])
        anchors: list = []
        work = (cyc.get("mode") == "live" and cyc.get("action") == "speak"
                and (cyc.get("decision") or {}).get("work_sent"))
        detail = service.store.loads_json(row.get("detail_json"), {})
        staged = detail.get("pending_feedback") if work else None
        if staged:
            outcome = staged["outcome"]
            detail.update(signal=staged["signal"], delay_seconds=staged.get("delay_seconds"))
        else:
            detail = attribute(service.store, row, cyc, peer_bots=peers, anchors=anchors if work else None)
            outcome = detail.pop("outcome")
        if outcome == "negative":
            pid = str(cyc.get("persona_id") or detail.get("persona_id") or "")
            if await _refuse(service, row, detail, now=now, work_persona=pid if work else ""):
                await service._adjust_state(pid, {"social_drive": -10.0, "boredom": 1.0}, now)
            continue
        if work and not staged:
            from . import growth_context as gc
            from .agency_context import materials
            refs = []
            if (outcome == "replied" and service.tuning.get("autonomy_agency_enabled") and gc.enabled(service)
                    and umo in gc.rooms(service, cyc["persona_id"])):
                for anchor in anchors:
                    packet = await materials(service, cyc["persona_id"], umo, "response", response=anchor)
                    refs.extend(packet.get("refs", []))
            staged = {"outcome": outcome, "signal": detail["signal"], "delay_seconds": detail.get("delay_seconds"),
                      "refs": refs[:4]}
            if not repo.stage_feedback(cycle_id, staged):
                continue
        if work:
            if not await autonomy_receipts.settle_feedback(service, cyc["persona_id"], row, detail, staged):
                continue
            detail["feedback_settled"] = True
        with service.store.transaction():
            if not repo.finish_outcome(cycle_id, outcome, now=now, detail=detail):
                continue
            # Settle only the send day's quota. Late resolution never clears a newer day's streak.
            day = _send_day(row, detail)
            q = repo.quota(umo, day)
            if outcome == "replied":
                # An older positive window can close after an immediate stop.
                streak = q["ignore_streak"] if repo.refused_on(umo, day) else 0
                delta = {"social_drive": -5.0, "boredom": -4.0}
            else:
                streak = int(q.get("ignore_streak") or 0) + 1
                delta = {} if detail.get("signal") == "no_activity" else {"social_drive": -2.0}
            repo.bump_quota(umo, day, now=now, ignore_streak=streak)
            service.store.execute("UPDATE autonomy_group_profile SET updated_at=0 WHERE umo=?", (umo,))
        if delta:
            await service._adjust_state(str(cyc.get("persona_id") or ""), delta, now)
