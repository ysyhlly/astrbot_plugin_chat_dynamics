"""On-demand local participation review. No generated verdicts or additional retention."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..scope import actual_group, memory_access_lists, private_key, takeover
from ..sdk.member_preferences import excluded_users
from ..store.session_store import ALLOWED_DECISION_LABELS

_PATH = "/api/dynamics/core/quality-sample"
_MEMORY = "/api/dynamics/memory"
_ZONE = timezone(timedelta(hours=8))
_ERRORS = ("should_have_replied", "should_not_reply", "wrong_target")
_SPEAK = {"reply", "acknowledge", "clarify", "close"}
_SILENT = {"ignore", "wait", "ambient_self_skip"}
_BLOCKED = {"closure_skip", "closure_invalid", "no_public_motive", "ambient_self_skip", "conversation_finished",
            "unsupported_punctuation_claim", "ambient_delivery_overlap"}


def _speaks(action, decision):
    """None excludes unfinished, simulated and failed turns from both sets of labels."""
    if "delivery_status" in decision:
        status = decision["delivery_status"]
        if status == "silent":
            return False
        if status == "sent" and action in _SPEAK:
            return True
        return None
    # Earlier captures recorded the decision only. Respect explicit terminal gates first.
    reason = str(decision.get("reason") or "")
    if (reason.startswith("reply_error:") or decision.get("generated") is False
            or str(decision.get("backend") or "").endswith(":shadow")):
        return None
    if reason in _BLOCKED or decision.get("should_reply") is False:
        return False
    return action in _SPEAK


def _display_action(row):
    # The existing panel renders action=reply as spoken even if speaks=false.
    return "ignore" if row["action"] == "reply" and not row["speaks"] else row["action"]


def _room(host, umo):
    gid = actual_group(umo)
    if (not gid or private_key(umo) or re.search(r"[\s*\x00-\x1f]", umo)
            or set(umo.lower().split(":")) & {"friend", "private", "friendmessage", "privatemessage", "directmessage"}):
        return False
    live = getattr(host.scheduler, "_sessions", {}).get(umo)
    if live and (live.is_private or live.group_id != gid):
        return False
    bound = host.store.fetchone("SELECT group_id FROM sessions WHERE umo=?", (umo,))
    if bound and bound["group_id"] != gid:
        return False
    return takeover(host.scheduler.config, gid, False, umo)[0]


async def _visibility(host, rooms):
    if not rooms:
        return {}
    panel = host.handle.panel
    privacy = _MEMORY + "/chronicle/privacy"
    config = _MEMORY + "/config"
    result = {}
    try:
        installed = panel.resolve_route("GET", privacy) or panel.resolve_route("GET", config)
        cfg = (await panel.dispatch("GET", config))["config"] if installed else {}
        denied, allowed = memory_access_lists(cfg)
        for umo in rooms:
            hidden = set()
            if installed:
                data = await panel.dispatch("GET", privacy, params={"umo": umo})
                if data["umo"] != umo:
                    raise ValueError
                hidden = {str(i["target_id"]) for i in data["items"] if i["target_type"] == "member"}
            result[umo] = (hidden, denied, allowed)
    except Exception:
        raise ValueError("无法核验记忆隐私设置，请稍后重试。") from None
    return result


def _visible(row, policy):
    umo = row["umo"]
    hidden, denied, allowed = policy
    try:
        decision = json.loads(row["decision_json"])
        route = decision.get("routing", {})
        history = json.loads(row["history_window_json"])
        mentions = json.loads(row["mentioned_ids_json"])
        targets = route.get("addressee_ids", [])
        if not all(isinstance(v, list) for v in (history, mentions, targets)):
            return False
        members = [row["user_id"], row["reply_to_sender_id"], *mentions, *targets]
        members.extend(h.get("user_id") or h.get("sender_id") for h in history)
        speakers = (decision.get("graph") or {}).get("speaker_ids", [])
        if not isinstance(speakers, list):
            return False
        # Older merged turns carry display names only. Their contributors cannot be verified.
        if not speakers and (hidden or denied or allowed is not None) and re.match(r"^\[.*?\]: .*\n\[.*?\]: ", row["trigger_text"], re.S):
            return False
        members.extend(speakers)
        if any(v is not None and type(v) not in (str, int) for v in members):
            return False
    except (AttributeError, ValueError, TypeError, RecursionError):
        return False
    if not row["user_id"].strip() or decision.get("is_private"):
        return False
    platform = umo.split(":")[0]
    for uid in {str(v).strip() for v in members if v}:
        keys = {umo, actual_group(umo), uid, f"{platform}:{uid}"}
        if uid in hidden or denied & keys or (allowed is not None and not allowed & keys):
            return False
    row["direct"] = bool(row["explicit_mention"] or row["explicit_reply_to_bot"])
    row["speaks"] = _speaks(row["action"], decision)
    if row["speaks"] is None:
        return False
    if row["speaks"]:
        other = not row["direct"] and (row["reply_to_sender_id"] or mentions or
                                       (targets and route.get("bot_is_addressee") is False))
        row["stratum"] = "target" if other else "direct" if row["direct"] else "interject"
    else:
        row["stratum"] = "miss" if row["direct"] or route.get("bot_is_addressee") is True else "silence"
    return True


def _rank(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _pick(rows, day, limit):
    # Each round grants one seat per active UMO. Prefer unseen, scarce strata.
    buckets = defaultdict(list)
    population = Counter()
    taken = Counter()
    for r in rows:
        key = (r["umo"], r["stratum"])
        population[key[1]] += 1
        buckets[key].append((_rank(day, *key, r["decision_id"]), r))
    for bucket in buckets.values():
        bucket.sort(reverse=True)
    selected = []
    while buckets and len(selected) < limit:
        used = set()
        while len(selected) < limit:
            options = (k for k in buckets if k[0] not in used)
            key = min(options, default=None, key=lambda k: (taken[k[1]], population[k[1]], buckets[k][-1][0]))
            if key is None:
                break
            used.add(key[0])
            taken[key[1]] += 1
            selected.append(buckets[key].pop()[1])
            if not buckets[key]:
                del buckets[key]
    return selected


def _stats(rows):
    counts = Counter(r["label"] for r in rows)
    labels = {k: counts[k] for k in ALLOWED_DECISION_LABELS}
    reviewed = sum(labels.values())
    errors = sum(labels[k] for k in _ERRORS)
    return {"total": len(rows), "reviewed": reviewed, "errors": errors, "label_counts": labels,
            "coverage": reviewed / len(rows) if rows else None,
            "error_rate": errors / reviewed if reviewed else None}


async def _pool(host, q):
    raw = q.get("date") or datetime.now(_ZONE).date().isoformat()
    try:
        day = date.fromisoformat(raw)
        limit = int(q.get("limit", 12))
        if day.isoformat() != raw or not 1 <= limit <= 50:
            raise ValueError
        start = datetime(day.year, day.month, day.day, tzinfo=_ZONE).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        raise ValueError("请选择有效日期和 1 至 50 的抽查数。") from None
    umo = q.get("umo", "")
    if not isinstance(umo, str) or (umo and not _room(host, umo)):
        raise ValueError("仅支持已接管群聊。")
    rows = host.store.fetchall("""
        SELECT s.decision_id,s.umo,s.msg_id,s.user_id,s.reply_to_sender_id,s.explicit_mention,
               s.explicit_reply_to_bot,s.mentioned_ids_json,s.history_window_json,s.decision_json,
               s.action,s.trigger_text,s.created_at,s.label,a.label AS archived
        FROM decision_snapshots s LEFT JOIN participation_archive a
          ON a.decision_id=s.decision_id AND a.umo=s.umo
        WHERE s.created_at>=? AND s.created_at<? AND (?='' OR s.umo=?)
        ORDER BY s.decision_id DESC
    """, (start, start + 86400, umo, umo))
    rooms = {u for u in {r["umo"] for r in rows} if _room(host, u)}
    policies = await _visibility(host, rooms)
    if umo and not _room(host, umo):
        raise ValueError("仅支持已接管群聊。")
    for u, (hidden, _, _) in policies.items():
        hidden.update(excluded_users(u, hub=host.hub))
    rooms = {u for u in policies if _room(host, u)}
    unique = {}
    for r in rows:
        u = r["umo"]
        if u not in rooms or r["action"] not in _SPEAK | _SILENT:
            continue
        if not _visible(r, policies[u]) or (r["label"] or "") != (r["archived"] or ""):
            continue
        key = (u, r["msg_id"].strip() or (r["user_id"], r["created_at"], r["trigger_text"]))
        # Preserve an existing human verdict across duplicate captures.
        if key not in unique or (r["label"] and not unique[key]["label"]):
            unique[key] = r
    pool = list(unique.values())
    return raw, pool, _pick(pool, raw, limit)


async def quality_sample(host: Any, query: dict | None = None) -> dict:
    day, pool, sample = await _pool(host, query or {})
    show = host.scheduler.runtime_tuning.get("console_show_message_content") is True
    items = []
    for r in sample:
        item = {k: r[k] for k in ("decision_id", "stratum", "label", "direct", "speaks")}
        item["action"] = _display_action(r)
        item["room"] = _rank(day, r["umo"])[:6]
        item["time"] = datetime.fromtimestamp(r["created_at"], _ZONE).strftime("%H:%M")
        if show:
            item["text"] = r["trigger_text"][:240]
        items.append(item)
    return {"date": day, "items": items, "sample": _stats(sample), "population": _stats(pool),
            "show_content": show, "warning": "新快照按投递结果抽查，旧快照按已记录的决策判断。分层样本的错误率仅针对已人工标注项，不能代表全群。"}


async def _label(host, body):
    if (not isinstance(body, dict) or body.get("confirmed") is not True or not body.get("date")
            or type(body.get("decision_id")) is not int or body.get("label") not in ALLOWED_DECISION_LABELS):
        raise ValueError("请选择抽查项并人工确认标签。")
    _, _, sample = await _pool(host, body)
    did, label = body["decision_id"], body["label"]
    r = next((v for v in sample if v["decision_id"] == did), None)
    if (not r or r["label"] or ("action" in body and body["action"] != _display_action(r))
            or (label in {"good_reply", "wrong_target", "should_not_reply"}) != r["speaks"]):
        raise ValueError("抽查项或标签不适用，请刷新。")
    # No await inside the write lock. Reuse the audited replay handler but never return its raw snapshot.
    with host.store.transaction() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = host.store.fetchone("SELECT * FROM decision_snapshots WHERE decision_id=?", (did,))
        if (not current or not _room(host, r["umo"]) or current["label_note"]
                or any(current[k] != r[k] for k in current.keys() & r.keys())):
            raise ValueError("快照已变更，请刷新。")
        host.post_decision_snapshot_label(body={"decision_id": did, "label": label})
    return {"ok": True, "decision_id": did, "label": label}


def bind_quality(host: Any) -> None:
    async def read(query=None, params=None, **_):
        return await quality_sample(host, query or params)

    async def write(body=None, **_):
        return await _label(host, body)

    host.handle.register_api("GET", _PATH, read, summary="每日群聊参与分层抽查")
    host.handle.register_api("POST", _PATH + "/label", write, summary="确认抽查参与标签")
