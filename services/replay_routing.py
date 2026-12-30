"""Rebuild explicit replay targets without mutating snapshots or consulting a live conversation graph."""

from __future__ import annotations

from typing import Any

from ..models import RoutingResult
from .graph_identity import ALL, explicit_direction, quote_author


def bot_identity(snapshot: dict, session: Any) -> str:
    """Prefer the original bot over a possibly different account currently serving this room."""
    decision = snapshot.get("decision_json") or {}
    graph = decision.get("graph") or {}
    if graph.get("bot_id"):
        return str(graph["bot_id"])
    if snapshot.get("explicit_reply_to_bot") and snapshot.get("reply_to_sender_id"):
        return str(snapshot["reply_to_sender_id"])
    mentions = snapshot.get("mentioned_ids") or []
    if snapshot.get("explicit_mention") and len(mentions) == 1:
        return str(mentions[0])
    bots = {str(row["user_id"]) for row in snapshot.get("history_window") or ()
            if isinstance(row, dict) and row.get("is_bot") and row.get("user_id")}
    if len(bots) == 1:
        return bots.pop()
    route = decision.get("routing") or {}
    targets = route.get("addressee_ids") or ()
    if route.get("bot_is_addressee") and len(targets) == 1 and targets[0] != snapshot.get("user_id"):
        return str(targets[0])
    # Older snapshots may have no bot turn. "bot" is the sandbox's symbolic target.
    return str(getattr(session, "bot_id", "") or "bot")


def normalize_anchors(meta: dict, bot: str, mentioned: bool, replied: bool) -> None:
    """Restore platform fields absent from early snapshots and synthetic input."""
    ids = list(dict.fromkeys(str(u).strip() for u in meta.get("mentioned_ids") or () if str(u).strip()))
    if any(uid.casefold() in ALL for uid in ids):
        meta["at_all"] = True
        ids = [uid for uid in ids if uid.casefold() not in ALL]
    if mentioned and not ids:
        ids.append(bot)
    elif mentioned and bot not in ids:
        # Some early snapshots identify a mixed mention but not which participant was the bot.
        meta["_unresolved_bot_mention"] = True
    meta["mentioned_ids"] = ids
    if replied and not quote_author(meta):
        meta["reply_to_sender_id"] = meta["reply_sender_id"] = bot


def override_anchors(meta: dict, overrides: dict, bot: str) -> tuple[dict, bool]:
    """Return a detached draft and whether the audience actually changed."""
    draft = dict(meta)
    ids = list(meta["mentioned_ids"])
    if "override_explicit_mention" in overrides:
        if overrides["override_explicit_mention"]:
            if bot not in ids and not meta.get("_unresolved_bot_mention"):
                ids.append(bot)
        else:
            if meta.get("_unresolved_bot_mention"):
                raise ValueError("该旧快照无法从多位被提及成员中确认机器人 ID，不能单独移除机器人。")
            ids = [uid for uid in ids if uid != bot]
    draft["mentioned_ids"] = ids

    old = quote_author(meta)
    author = overrides.get("override_reply_to_sender_id", old)
    if author == "bot" and "override_reply_to_sender_id" in overrides and old != author:
        author = bot
    if overrides.get("override_explicit_reply_to_bot") is True:
        author = bot
    elif (overrides.get("override_explicit_reply_to_bot") is False and author == bot
          and (bot in meta["mentioned_ids"] or not (meta["mentioned_ids"] or meta.get("at_all")))):
        # A peer mention already suppresses the direct-reply flag. Its false value is a no-op.
        author = ""
    removed = not author and "override_reply_to_sender_id" in overrides
    changed = old != author or (removed and bool(meta.get("reply_to_id")))
    if changed:
        # The old message ID and display name cannot identify a different speaker.
        draft.pop("reply_to_id", None)
        draft["reply_to_sender_name"] = draft["reply_sender_name"] = ""
    draft["reply_to_sender_id"] = draft["reply_sender_id"] = author
    if "override_reply_to_sender_name" in overrides:
        draft["reply_to_sender_name"] = draft["reply_sender_name"] = overrides["override_reply_to_sender_name"]
    if "override_reply_to_text" in overrides:
        draft["reply_to_text"] = draft["reply_text"] = overrides["override_reply_to_text"]
    if not author and (removed or changed):
        draft["reply_to_sender_name"] = draft["reply_sender_name"] = ""
        draft["reply_to_text"] = draft["reply_text"] = ""
    return draft, changed or ids != meta["mentioned_ids"]


def replay_direction(
    meta: dict, stored: dict | None, *, bot: str, names: tuple[str, ...], text: str, rebuild: bool,
) -> RoutingResult:
    unresolved = meta.pop("_unresolved_bot_mention", False)
    if stored and not rebuild:
        fields = {k: stored[k] for k in RoutingResult().to_dict() if k in stored}
        fields["addressee_ids"] = tuple(fields.get("addressee_ids") or ())
        route = RoutingResult(**fields)
        # Diagnostics are stored outside the public route. Restore only the evidence used by the peer gate.
        recipient = stored.get("recipient")
        if route.reason in {"recipient_answer", "recipient_exchange"} and isinstance(recipient, dict):
            evidence = recipient.get("evidence")
            if isinstance(evidence, list) and evidence:
                route.trace["recipient"] = {"evidence": list(evidence)}
        return route
    route = explicit_direction(
        mentions=meta["mentioned_ids"], at_all=bool(meta.get("at_all")), author=quote_author(meta),
        has_ref=bool(meta.get("reply_to_id")), bot=bot, text=text, names=names,
    ) or RoutingResult(reason="rule_ambient")
    if unresolved:
        route.explicit_mention = route.bot_is_addressee = True
        route.explicit_reply_to_bot = quote_author(meta) == bot
    if stored:
        # Topic evidence is independent of recipient evidence. Never restore an old follow-up.
        route.topic_id = str(stored.get("topic_id") or "")
        route.topic_confidence = float(stored.get("topic_confidence") or 0.0)
    return route
