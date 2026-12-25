"""Local, versioned group references. No model, network or delivery calls."""

from __future__ import annotations

import hmac
import inspect
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from time import time
from unicodedata import category, normalize

from ..scope import actual_group, can_participate
from .group_affairs_input import _field, admin, direct

TZ = timezone(timedelta(hours=8))
KINDS = ("群公告", "群规", "FAQ", "解决方案")
HELP = """本群资料 · /群资料 后接
查询 群规第二条（也可用分类、完整标题或 #编号）
投稿 分类|标题|正文|出处|长期或YYYY-MM-DD
分类可用群公告、群规、FAQ、解决方案。群规请按条发布，标题如第二条。
管理员可用 待审核 [页码]、历史 #编号 [版本]（只显示状态，原文请到管理后台审阅）
发布 分类|标题|正文|出处|有效期 确认
修订 #编号 v版本 分类|标题|正文|出处|有效期 确认
审核 #编号 v版本 通过或驳回 确认
停用 #编号 v版本 确认"""
SCHEMA = """CREATE TABLE IF NOT EXISTS group_handbook (
    scope TEXT NOT NULL, id INTEGER NOT NULL, version INTEGER NOT NULL,
    kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL,
    expires REAL, state TEXT NOT NULL, action TEXT NOT NULL, stamp REAL NOT NULL,
    actor TEXT NOT NULL, message_id TEXT,
    PRIMARY KEY(scope,id,version), UNIQUE(scope,actor,message_id))"""
LATEST = """SELECT h.* FROM group_handbook h WHERE h.scope=?
    AND h.version=(SELECT MAX(v.version) FROM group_handbook v
                    WHERE v.scope=h.scope AND v.id=h.id)"""
NUMBER = r"#?([1-9][0-9]{0,9})"
ARTICLE = r"第([零〇一二三四五六七八九十两0-9]{1,5})条"
_REVIEW_KEY = secrets.token_bytes(32)
_REVIEW_TTL = 600


def _allowed(scheduler, gid, umo):
    return bool(
        gid
        and umo.count(":") == 2
        and "*" not in umo
        and actual_group(umo) == gid
        and can_participate(scheduler, gid, umo)
    )


async def _persona(scheduler, umo):
    if not callable(getattr(scheduler, "affairs_persona", None)):
        return ""
    return str(await scheduler.affairs_persona(umo) or "").strip()


def _scope(umo, gid, persona):
    return json.dumps([umo, gid, persona], ensure_ascii=False)


def _review_code(store, scope, row, choice, issued):
    # A copied command is only valid in the issuing process and store. Neither
    # the partition key nor the draft needs to appear in a public message.
    snapshot = [row[k] for k in ("id", "version", "stamp", "kind", "title", "body", "source", "expires")]
    target = [id(store), scope, snapshot, choice, issued]
    tag = hmac.digest(_REVIEW_KEY, json.dumps(target).encode(), "sha256").hex()[:32]
    return f"{issued}.{tag}"


def _review_choice(store, scope, row, detail, now):
    if detail in ("通过", "驳回"):  # Legacy commands typed directly in the room.
        return detail
    match = re.fullmatch(r"(通过|驳回) 范围([0-9]{1,12}\.[a-f0-9]{32})", detail or "")
    if match:
        choice, code = match.groups()
        issued = int(code.partition(".")[0])
        if 0 <= now - issued < _REVIEW_TTL and hmac.compare_digest(
            code, _review_code(store, scope, row, choice, issued)
        ):
            return choice
    raise ValueError("请指定通过或驳回。若审核范围不符或已过期，请在后台重新审阅。")


def _natural(text):
    if m := re.fullmatch(
        r"(?:please +)?(?:show(?: me)?|look up|what (?:are|is)) +(?:the +)?(?:group +)?"
        r"(rules?|announcements?|faq|solutions?)(?: +(.{1,48}?))?[?.!]?", text, re.I
    ):
        kind = {"rule": "群规", "announcement": "群公告", "faq": "FAQ", "solution": "解决方案"}[
            m[1].lower().rstrip("s")
        ]
        title = (m[2] or "").strip()
        if kind == "群规" and re.fullmatch(r"#?[0-9]{1,5}", title):
            title = f"第{title.lstrip('#')}条"
        return f"{kind} {title}".strip()
    m = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我)?(查一下|查查|查询|看看|查|看一下)?(?:本群的?)?"
        r"(群规(?:第[零〇一二三四五六七八九十两0-9]{1,5}条)?|群公告|FAQ|解决方案)"
        r"(是什么|是啥|有哪些|怎么说的|写了什么|说了什么|是什么内容)?[？?。]?",
        text,
        re.I,
    )
    if m and (m[1] or m[3] or text.endswith(("？", "?"))):
        return m[2]
    m = re.fullmatch(r"(?:请)?(?:查一下|查询|查查)(FAQ|解决方案)[ ：:]+(.{1,48}?)[？?]?", text, re.I)
    return f"{m[1]} {m[2]}" if m else None


def _key(s):
    s = s.strip().casefold()
    if m := re.fullmatch(ARTICLE, s):
        n = m[1].replace("两", "二")
        if n.isdecimal():
            return f"第{int(n)}条"
        if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九]", n):
            digits = "零一二三四五六七八九"
            a, sep, b = n.partition("十")
            value = (digits.index(a or "一") * 10 + digits.index(b)) if sep else digits.index(a)
            return f"第{value}条"
    return s


def _date(stamp):
    return (datetime.fromtimestamp(stamp, TZ) - timedelta(days=1)).date().isoformat() if stamp else "长期"


def _stamp(row):
    return datetime.fromtimestamp(row["stamp"], TZ).strftime("%Y-%m-%d %H:%M")


def _state(row, now):
    if row["state"] == "已确认" and row["expires"] and row["expires"] <= now:
        return "已过期"
    return row["state"]


def _name(row):
    return f"#{row['id']} v{row['version']} {row['kind']} · {row['title']}"


def _cite(row):
    return (
        f"【管理员已确认】{_name(row)}\n「{row['body']}」\n出处：{row['source']}\n"
        f"有效时间：{_stamp(row)} 起，{_date(row['expires'])}（北京时间，日期含当天）"
    )


def _lookup(store, scope, query, now, command):
    if not query:
        return HELP if command else None
    kind = next(
        (k for k in KINDS if query.casefold() == k.casefold() or query.casefold().startswith(k.casefold() + " ")), None
    )
    if query.startswith("群规") and re.fullmatch(ARTICLE, query[2:]):
        kind = "群规"
    title = query[len(kind) :].strip() if kind else query
    number = re.fullmatch(NUMBER, query) if command else None
    sql = LATEST + " AND state='已确认' AND (expires IS NULL OR expires>?)"
    params = [scope, now]
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if number:
        sql += " AND id=?"
        params.append(int(number[1]))
    sql += " ORDER BY stamp DESC,id DESC"
    if title and not number:
        target = _key(title)
        rows = []
        # Stream once under the store lock, keeping at most eight matching snapshots.
        with store.transaction() as conn:
            for item in conn.execute(sql, params):
                name = item["title"]
                if kind == "群规" and name.startswith("群规第"):
                    name = name[2:]
                if _key(name) == target:
                    rows.append(item)
                    if len(rows) == 8:
                        break
    else:
        rows = store.fetchall(sql + " LIMIT 8", params)
    if not rows:
        return None
    if len(rows) > 2 or (len(rows) > 1 and title):
        return "已确认资料，请用 /群资料 查询 #编号\n" + "\n".join(
            f"{_name(r)} · 出处：{r['source']} · 有效时间：{_stamp(r)} 起，{_date(r['expires'])}" for r in rows[:8]
        )
    return "\n\n".join(map(_cite, rows))


def _fields(arg, now):
    parts = [p.strip() for p in arg.split("|")]
    if len(parts) != 5 or not all(parts):
        raise ValueError("请填写 分类|标题|正文|出处|长期或YYYY-MM-DD")
    kind, title, body, source, date = parts
    if kind not in KINDS or len(title) > 48 or len(body) > 600 or len(source) > 100:
        raise ValueError("请检查分类。标题、正文、出处分别最多 48、600、100 字。")
    if any(p.startswith(("/", "／")) for p in parts):
        raise ValueError("资料字段不能以命令开头。")
    expiry = None
    if date != "长期":
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                raise ValueError
            expiry = (datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=TZ) + timedelta(days=1)).timestamp()
            if expiry <= now:
                raise ValueError
        except (ValueError, OverflowError, OSError):
            raise ValueError("有效期应为长期或尚未过期的 YYYY-MM-DD。") from None
    return kind, title, body, source, expiry


def _review(store, scope, action, arg):
    # Even an administrator's chat command replies to the whole room.
    columns = "id,version,state,action,stamp"
    if action == "待审核":
        if arg and not re.fullmatch("[1-9][0-9]{0,5}", arg):
            return "待审核 [页码]"
        rows = store.fetchall(
            LATEST.replace("h.*", columns) + " AND state='待审核' ORDER BY id LIMIT 10 OFFSET ?",
            (scope, (int(arg or 1) - 1) * 10),
        )
    else:
        m = re.fullmatch(NUMBER + r"(?: v?([1-9][0-9]{0,9}))?", arg)
        if not m:
            return "历史 #编号 [版本]"
        sql = f"SELECT {columns} FROM group_handbook WHERE scope=? AND id=?"
        params = [scope, int(m[1])]
        if m[2]:
            sql += " AND version=?"
            params.append(int(m[2]))
        rows = store.fetchall(sql + " ORDER BY version DESC LIMIT 12", params)
    if not rows:
        return "本页暂无待审核投稿。" if action == "待审核" else "未找到该版本。"
    return "仅列版本记录，原文请到管理员后台审阅。\n" + "\n".join(
        f"#{r['id']} v{r['version']} {_stamp(r)} {r['action']} · {r['state']}" for r in rows
    )


def _write(store, scope, actor, mid, action, arg, now):
    with store.transaction() as conn:
        conn.execute(SCHEMA)
        if (
            mid
            and conn.execute(
                "SELECT 1 FROM group_handbook WHERE scope=? AND actor=? AND message_id=?", (scope, actor, mid)
            ).fetchone()
        ):
            return "该消息已处理。"
        state = "已确认"
        if action in ("投稿", "发布"):
            fields = _fields(arg, now)
            if action == "投稿":
                if conn.execute(LATEST + " AND state='待审核' AND actor=? LIMIT 1 OFFSET 4", (scope, actor)).fetchone():
                    return "你已有 5 条待审核投稿。"
                state = "待审核"
            key = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM group_handbook WHERE scope=?", (scope,)).fetchone()[0]
            version = 1
        else:
            m = re.fullmatch(NUMBER + r" v([1-9][0-9]{0,9})(?: (.+))?", arg)
            if not m:
                return HELP
            key, version, detail = int(m[1]), int(m[2]), m[3]
            row = conn.execute(LATEST + " AND h.id=?", (scope, key)).fetchone()
            if not row or row["version"] != version:
                return "资料不存在或版本已变化，请核对历史。"
            version += 1
            fields = tuple(row[k] for k in ("kind", "title", "body", "source", "expires"))
            if action == "审核":
                detail = _review_choice(store, scope, row, detail, now)
                if row["state"] != "待审核":
                    return "仅可审核待审核投稿，请指定通过或驳回。"
                if detail == "通过" and row["expires"] and row["expires"] <= now:
                    return "投稿已过期，无法通过。"
                state = "已确认" if detail == "通过" else "已驳回"
                action += detail
            elif row["state"] not in ("已确认", "已撤回"):
                return "请先审核投稿。"
            elif action == "修订":
                fields = _fields(detail or "", now)
            elif detail or row["state"] == "已撤回":
                return "仅可停用未撤回的资料，格式为 停用 #编号 v版本 确认"
            else:
                state = "已撤回"
        conn.execute(
            "INSERT INTO group_handbook VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (scope, key, version, *fields, state, action, now, actor, mid or None),
        )
        return f"#{key} v{version} {action}成功 · {state}"


def _exists(store):
    return store.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_handbook'")


async def handle_handbook(scheduler, event, text: str, *, command: bool = False) -> str | None:
    if len(text) > 900 or any(category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text):
        return None
    text = text.strip()
    query = None if command else _natural(text)
    if not command and not query:
        return None
    gid = str(event.get_group_id() or "").strip()
    actor = str(event.get_sender_id() or "").strip()
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if (
        not actor
        or actor == str(getattr(event, "get_self_id", lambda: "")())
        or not _allowed(scheduler, gid, umo)
        or not direct(event, text, command, getattr(scheduler.config, "bot_names", ()), "群资料")
    ):
        return None
    persona = await _persona(scheduler, umo)
    if not persona or not _allowed(scheduler, gid, umo):
        return None
    scope = _scope(umo, gid, persona)
    store = scheduler.store
    if re.search(r"[@<>]|\[CQ:|&#", normalize("NFKC", text), re.I):
        return "请使用纯文本，勿带提及或消息代码。" if command else None
    action, _, arg = text.partition(" ") if command else ("查询", "", query)
    arg = arg.strip()
    action = {"lookup": "查询", "help": "帮助"}.get(action.lower(), action)
    if action in ("", "帮助"):
        return HELP
    if action == "查询":
        result = await store.arun(lambda: _lookup(store, scope, arg, time(), command) if _exists(store) else None)
        if persona != await _persona(scheduler, umo) or not _allowed(scheduler, gid, umo):
            return None
        return result
    if action not in ("投稿", "发布", "审核", "修订", "停用", "撤回", "待审核", "历史"):
        return HELP
    if action != "投稿":
        if not admin(event):
            return "仅管理员可操作。"
        if action in ("待审核", "历史"):
            return await store.arun(lambda: _review(store, scope, action, arg) if _exists(store) else "暂无资料。")
        if not arg.endswith(" 确认"):
            return "请核对内容后在命令末尾加上「 确认」。"
        arg = arg[:-3].strip()
    mid = str(_field(getattr(event, "message_obj", None), "message_id") or getattr(event, "message_id", "") or "")
    try:
        return await store.arun(lambda: _write(store, scope, actor, mid, action, arg, time()))
    except ValueError as exc:
        return str(exc)


async def handbook_summary(scheduler, *, umo: str, group_id: str, persona_id: str) -> dict:
    """Authenticated panel caller supplies the current session, never a group alias."""
    empty = dict(total=0, active=0, expired=0, withdrawn=0, pending=0, rejected=0, items=[])
    if (
        not persona_id
        or not _allowed(scheduler, group_id, umo)
        or persona_id != await _persona(scheduler, umo)
        or not _allowed(scheduler, group_id, umo)
    ):
        return empty
    store = scheduler.store
    scope = _scope(umo, group_id, persona_id)

    def read():
        if not _exists(store):
            return empty
        now = time()
        counts = {
            "已确认": "active",
            "已过期": "expired",
            "已撤回": "withdrawn",
            "待审核": "pending",
            "已驳回": "rejected",
        }
        stats = LATEST.replace("h.*", "h.state,h.expires")
        for row in store.fetchall(
            "SELECT CASE WHEN state='已确认' AND expires<=? THEN '已过期' ELSE state END AS status,"
            " COUNT(*) AS n FROM (" + stats + ") GROUP BY 1", (now, scope),
        ):
            empty["total"] += row["n"]
            empty[counts[row["status"]]] = row["n"]
        for row in store.fetchall(
            LATEST.replace("h.*", "h.id,h.version,h.kind,h.title,h.expires,h.state")
            + " AND state='已确认' AND (expires IS NULL OR expires>?) ORDER BY stamp DESC,id DESC LIMIT 20",
            (scope, now),
        ):
            empty["items"].append(dict(
                id=row["id"], version=row["version"], kind=row["kind"], title=row["title"],
                status="已确认", expires_at=row["expires"], expires_on=_date(row["expires"]),
            ))
        return empty

    result = await store.arun(read)
    if persona_id != await _persona(scheduler, umo) or not _allowed(scheduler, group_id, umo):
        return dict(total=0, active=0, expired=0, withdrawn=0, pending=0, rejected=0, items=[])
    return result


def _review_page(store, scope, mode, page, key, version):
    if not _exists(store):
        return {"items": [], "more": False}
    now = time()
    params = [scope]
    columns = "id,version,kind,title,state,action,expires,stamp"
    if version:
        columns += ",body,source"
    if mode == "history":
        sql = f"SELECT {columns} FROM group_handbook WHERE scope=?"
    else:
        sql = LATEST.replace("h.*", columns)
        if mode == "pending":
            sql += " AND state='待审核'"
        else:
            sql += " AND state='已确认' AND (expires IS NULL OR expires>?)"
            params.append(now)
    if key:
        sql += " AND id=?"
        params.append(key)
    if version:
        sql += " AND version=?"
        params.append(version)
    rows = store.fetchall(sql + " ORDER BY stamp DESC,id DESC,version DESC LIMIT 11 OFFSET ?",
                          (*params, 0 if version else (page - 1) * 10))
    items = []
    for row in rows[:10]:
        item = {k: row[k] for k in ("id", "version", "kind", "title", "action")}
        item.update(status=_state(row, now), expires_on=_date(row["expires"]), stamp=_stamp(row))
        if version:
            item.update(body=row["body"], source=row["source"])
            if mode == "pending":
                item["review_codes"] = {
                    choice: _review_code(store, scope, row, choice, int(now)) for choice in ("通过", "驳回")
                }
        items.append(item)
    return {"items": items, "more": len(rows) > 10}


def bind_handbook(host):
    """Dashboard transport authenticates the viewer. Private snapshots need a trusted request guard."""
    scheduler = host.scheduler

    async def review(body=None, **_kwargs):
        if not isinstance(body, dict):
            raise ValueError("请指定群会话。")
        umo, persona, mode = (body.get(k) for k in ("umo", "persona_id", "mode"))
        if not isinstance(umo, str) or len(umo) > 1024 or not persona or mode not in ("active", "pending", "history"):
            raise ValueError("请核对会话和资料范围。")
        gid = actual_group(umo)
        page, key, version = body.get("page", 1), body.get("id"), body.get("version")
        for value in (page, key, version):
            if value is not None and (type(value) is not int or not 1 <= value < 10**10):
                raise ValueError("页码、编号和版本须为正整数。")
        if not page or page > 999999 or (version and not key):
            raise ValueError("请核对页码、编号和版本。")

        async def check():
            if not _allowed(scheduler, gid, umo) or persona != await _persona(scheduler, umo):
                raise ValueError("群会话不可用或人格已变更。")
            if mode != "active":
                guard = getattr(host, "authorize_handbook_review", None)
                allowed = guard(umo) if callable(guard) else False
                if inspect.isawaitable(allowed):
                    allowed = await allowed
                if allowed is not True:
                    raise ValueError("需要后台管理员审阅权限。")
            if not _allowed(scheduler, gid, umo):
                raise ValueError("群会话不可用。")

        await check()
        scope = _scope(umo, gid, persona)
        result = await scheduler.store.arun(lambda: _review_page(scheduler.store, scope, mode, page, key, version))
        await check()
        return dict(umo=umo, group_id=gid, persona_id=persona, mode=mode, page=page, **result)

    host.handle.register_api("POST", "/api/dynamics/core/handbook/review", review, summary="按权限审阅群资料")
