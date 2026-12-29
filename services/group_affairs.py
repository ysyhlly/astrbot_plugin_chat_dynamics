"""Group affairs in the scheduler's Core SQLiteStore. No platform access."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import time
from time import monotonic
from unicodedata import category, normalize

from ..scope import actual_group, scope_keys
from . import group_affairs_input as inputs
from . import group_affairs_rules as rules

log = logging.getLogger(__name__)
_RETRY_DELAY = 30
_REMINDER_WINDOW = 3600
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS group_affairs(
        scope TEXT, id INTEGER, body TEXT NOT NULL, due REAL, claimed INTEGER DEFAULT 0,
        PRIMARY KEY(scope,id))""",
    "CREATE INDEX IF NOT EXISTS ga_due ON group_affairs(claimed,due)",
    """CREATE TABLE IF NOT EXISTS ga_requests(
        scope TEXT, actor TEXT, token TEXT, stamp REAL, PRIMARY KEY(scope,actor,token))""",
    "CREATE INDEX IF NOT EXISTS ga_stamp ON ga_requests(stamp)",
)


def _allowed(scheduler, gid, umo):
    if not gid or not umo or re.search(r"(^|:)(friendmessage|private|directmessage)(:|$)", umo, re.I):
        return False
    if umo.count(":") != 2 or "*" in umo or actual_group(umo) != gid or not scope_keys(gid, umo):
        return False

    def call(fn, **kw):
        if "umo" in inspect.signature(fn).parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in inspect.signature(fn).parameters.values()
        ):
            kw["umo"] = umo
        return fn(gid, **kw)

    return call(scheduler.config.is_scope_enabled, is_private=False) and not call(scheduler.is_shadow_mode_for)


async def _persona(scheduler, umo):
    resolver = getattr(scheduler, "affairs_persona", None)
    if resolver:
        value = resolver(umo)
        value = await value if inspect.isawaitable(value) else value
        return str(value or "")
    session = getattr(scheduler, "_sessions", {}).get(umo)
    if session is not None:
        return str(session.persona_id or "default")
    getter = getattr(scheduler.store, "get_session", None)
    saved = await scheduler.store.arun(lambda: getter(umo)) if getter else None
    return str((saved or {}).get("persona_id") or "default")


def _scope(umo, gid, persona):
    return json.dumps([umo, gid, persona], ensure_ascii=False)


def _exists(store):
    return store.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_affairs'")


def _apply(conn, scope, user, admin, text, now):
    action, _, rest = text.partition(" ")
    rest = rest.strip()
    if action == "帮助":
        return rules.HELP
    if action == "列表":
        if rest and not re.fullmatch("[1-9][0-9]{0,5}", rest):
            raise rules.Invalid("列表 [页码]")
        page = int(rest or 1)
        rows = conn.execute(
            "SELECT id,body FROM group_affairs WHERE scope=? ORDER BY id DESC LIMIT 11 OFFSET ?",
            (scope, (page - 1) * 10),
        ).fetchall()
        lines = [rules.line(r["id"], rules.summary(json.loads(r["body"]), now)) for r in rows[:10]]
        if len(rows) > 10:
            lines.append(f"下一页 /群事务 列表 {page + 1}")
        return "\n".join(lines) or "本页暂无群事务。"
    if action in ("创建", "发起", "新建"):
        a = rules.create(rest, user, now)
        key = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM group_affairs WHERE scope=?", (scope,)).fetchone()[0]
        conn.execute("INSERT INTO group_affairs(scope,id,body,due) VALUES(?,?,?,0)", (scope, key, json.dumps(a)))
        message = "已创建。"
    else:
        token, _, arg = rest.partition(" ")
        if not re.fullmatch(r"#?[1-9]\d{0,9}", token):
            raise rules.Invalid(rules.HELP)
        key = int(token.lstrip("#"))
        row = conn.execute("SELECT body,claimed FROM group_affairs WHERE scope=? AND id=?", (scope, key)).fetchone()
        if not row:
            raise rules.Invalid("未找到该事务。")
        a = json.loads(row["body"])
        if action == "查看":
            if arg and not re.fullmatch("[1-9][0-9]?", arg):
                raise rules.Invalid("查看 编号 [页码]")
            return rules.detail(key, a, user, now, int(arg or 1))
        message = rules.mutate(a, user, admin, action, arg.strip(), now, row["claimed"])
    due = a["due"] if a["reminders"] else 0
    conn.execute(
        """UPDATE group_affairs SET body=?,due=?,claimed=CASE WHEN ? THEN 0 ELSE claimed END
                    WHERE scope=? AND id=?""",
        (json.dumps(a, ensure_ascii=False), due, action == "改期", scope, key),
    )
    if action in ("取消提醒", "提醒我"):
        return message
    return message + "\n" + rules.detail(key, a, user, now)


def _execute(store, scope, user, admin, text, msg_id, now):
    with store.transaction() as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("DELETE FROM ga_requests WHERE stamp<?", (now - 7 * 86400,))
        token = "id:" + msg_id if msg_id else "body:" + hashlib.sha256(text.encode()).hexdigest()
        if conn.execute(
            "SELECT 1 FROM ga_requests WHERE scope=? AND actor=? AND token=? AND stamp>=?",
            (scope, user, token, now - (7 * 86400 if msg_id else 8)),
        ).fetchone():
            return None
        total, personal = conn.execute(
            "SELECT COUNT(*),SUM(actor=?) FROM ga_requests WHERE scope=? AND stamp>?", (user, scope, now - 60)
        ).fetchone()
        limited = total >= 60 or (personal or 0) >= 15
        if limited and not re.fullmatch(r"取消提醒 +#?[1-9][0-9]{0,9}", text):
            return None
        conn.execute("INSERT OR REPLACE INTO ga_requests VALUES(?,?,?,?)", (scope, user, token, now))
        try:
            if any(category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text) or re.search(
                r"[@<>]|\[CQ:|&#", normalize("NFKC", text), re.I
            ):
                raise rules.Invalid("请使用单行纯文本，勿带 @ 或消息代码。")
            reply = _apply(conn, scope, user, admin, text, now)
            return None if limited else reply
        except rules.Invalid as exc:
            return None if limited else str(exc)


async def handle_affairs(scheduler, event, text: str, *, command: bool = False) -> str | None:
    if len(text) > 400:
        return None
    request = rules.normalize(text, command)
    if request is None:
        return None
    gid = str(event.get_group_id() or "").strip()
    user = str(event.get_sender_id() or "").strip()
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if (
        not user
        or user == str(getattr(event, "get_self_id", lambda: "")())
        or not _allowed(scheduler, gid, umo)
        or not inputs.direct(event, text.strip(), command, getattr(scheduler.config, "bot_names", ()), "群事务")
    ):
        return None
    persona = await _persona(scheduler, umo)
    if not persona or not _allowed(scheduler, gid, umo):
        return None
    if request.startswith("提醒我 ") and not await _consent(scheduler, umo, [user]):
        return "你已关闭主动消息，未订阅提醒。"
    obj = getattr(event, "message_obj", None)
    msg_id = str(inputs._field(obj, "message_id") or getattr(event, "message_id", "") or "").strip()
    admin = inputs.admin(event)
    scope = _scope(umo, gid, persona)
    return await scheduler.store.arun(
        lambda: _execute(scheduler.store, scope, user, admin, request, msg_id, time.time())
    )


async def affairs_summary(
    scheduler, *, umo: str, group_id: str, persona_id: str, limit: int = 20, offset: int = 0
) -> dict:
    """Read-only scoped panel data. Caller must authenticate the panel viewer."""
    empty = {"total": 0, "items": []}
    if not _allowed(scheduler, group_id, umo) or not persona_id or persona_id != await _persona(scheduler, umo):
        return empty
    scope = _scope(umo, group_id, persona_id)
    store = scheduler.store

    def read():
        if not _exists(store):
            return empty
        total = store.fetchone("SELECT COUNT(*) AS n FROM group_affairs WHERE scope=?", (scope,))["n"]
        rows = store.fetchall(
            "SELECT id,body FROM group_affairs WHERE scope=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (scope, max(1, min(limit, 100)), max(0, offset)),
        )
        return {
            "total": total,
            "items": [{"id": r["id"], **rules.summary(json.loads(r["body"]), time.time())} for r in rows],
        }

    result = await store.arun(read)
    return result if persona_id == await _persona(scheduler, umo) and _allowed(scheduler, group_id, umo) else empty


async def _consent(scheduler, umo, users):
    try:
        from ..sdk.member_preferences import get_preferences
    except ImportError:
        return False
    for user in users:
        prefs = get_preferences(umo, user, hub=getattr(scheduler, "hub", None))
        if inspect.isawaitable(prefs):
            prefs = await prefs
        if isinstance(prefs, dict) and prefs.get("proactive", True) is True:
            return True
    return False


def _retryable(result):
    # Legacy preflight rejections contain only sent/reason. Unknown receipts,
    # partial sends and generic no_delivery failures must retain the claim.
    if not isinstance(result, dict) or result.get("sent") is not False:
        return False
    if result.get("dispatch_started", False) is not False:
        return False
    receipts = {"segments", "attachments", "platform_msg_ids"}
    if result.keys() - receipts - {"sent", "reason", "dispatch_started"}:
        return False
    if any(result[key] != [] for key in receipts if key in result):
        return False
    if result.get("reason") in {"no_delivery", "budget_busy"}:
        return result.get("dispatch_started") is False
    return result.get("reason") in (
        "delivery_interrupted", "cooldown_active", "hourly_quota_exceeded",
        "sender_unavailable", "scope_disabled", "shadow_mode",
    )


async def _deliver(scheduler, row, now, started):
    scope, key = row["scope"], row["id"]
    umo, gid, persona = json.loads(scope)
    a = json.loads(row["body"])
    if a.get("retry_at", 0) > now:
        return
    store = scheduler.store
    deadline = row["due"] + _REMINDER_WINDOW

    async def admitted():
        if not _allowed(scheduler, gid, umo) or persona != await _persona(scheduler, umo):
            return False
        fresh = await store.afetchone("SELECT body,due FROM group_affairs WHERE scope=? AND id=?", (scope, key))
        if not fresh or fresh["due"] != row["due"]:
            return False
        current = json.loads(fresh["body"])
        if current["version"] != a["version"] or current["status"] != "进行中":
            return False
        if not await _consent(scheduler, umo, current["reminders"]):
            return False
        unchanged = await store.afetchone(
            "SELECT 1 FROM group_affairs WHERE scope=? AND id=? AND body=?", (scope, key, fresh["body"])
        )
        return bool(unchanged) and _allowed(scheduler, gid, umo) and now + int(monotonic() - started) <= deadline

    if not await admitted():
        return
    if not await store.aexecute(
        "UPDATE group_affairs SET claimed=1 WHERE scope=? AND id=? AND body=? AND claimed=0", (scope, key, row["body"])
    ):
        return
    result = await scheduler.send_proactive_outreach(
        umo=umo,
        group_id=gid,
        persona_id=persona,
        text=f"群事务 #{key} {a['kind']}「{a['title']}」时间到了。",
        reason="group_affairs",
        before_segment=admitted,
    )
    if _retryable(result):
        retry_at = now
        if result["reason"] != "hourly_quota_exceeded":
            retry_at += int(monotonic() - started) + _RETRY_DELAY
        if retry_at > deadline:
            return
        # Persist the backoff without changing the event's original due time.
        # A stale tick cannot re-claim the previous body after this update.
        await store.aexecute(
            """UPDATE group_affairs SET claimed=0,body=json_set(body,'$.retry_at',?)
               WHERE scope=? AND id=? AND claimed=1 AND due=?
                 AND json_extract(body,'$.version')=? AND json_extract(body,'$.status')='进行中'
                 AND json_array_length(body,'$.reminders')>0""",
            (retry_at, scope, key, row["due"], a["version"]),
        )


async def tick_affairs(scheduler, now: float) -> None:
    started = monotonic()
    store = scheduler.store
    if not await store.arun(lambda: _exists(store)):
        return
    rows = await store.afetchall(
        """SELECT scope,id,body,due FROM group_affairs
        WHERE claimed=0 AND due>0 AND due BETWEEN ? AND ? ORDER BY due""",
        (now - _REMINDER_WINDOW, now),
    )
    for row in rows:
        try:
            await _deliver(scheduler, row, now, started)
        except Exception:
            log.warning("Group affair reminder unavailable or delivery uncertain, id=%s", row["id"])
