"""Pure group-affair command grammar and state transitions."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from unicodedata import normalize as unicode_normalize

TZ = timezone(timedelta(hours=8))
KINDS = "报名|活动|投票|接龙|待办|值日"
HELP = """用 /群事务 加以下指令
创建 报名 开黑 限5人 周五晚上八点
创建 投票 聚餐 [截止 明天 18:00] | 火锅 | 烧烤
创建 活动/接龙/待办/值日 标题 [日期 时间]
列表 [页码]、查看 编号 [页码]
报名/退出/认领/完成/轮换 编号、投票 编号 选项序号、接龙 编号 内容
取消/结束 编号、改期 编号 明天 20:00
提醒我 编号（到时在原群公开提醒一次）、取消提醒 编号"""
NUMBER = r"(?:[0-9]{1,2}|[一二两三四五六七八九十零]{1,3})"
DATE = r"(?:今天|今晚|明天|明晚|后天|(?:下|本)?(?:周|星期)[一二三四五六日天]|\d{4}-\d{1,2}-\d{1,2})"
WHEN = re.compile(
    rf"(?P<day>{DATE})\s*(?P<period>上午|早上|中午|下午|晚上|晚|凌晨|午夜|半夜)?\s*"
    rf"(?P<h>{NUMBER})(?:[:：](?P<m>[0-9]{{2}})|[点时](?P<minute>半|{NUMBER}分?)?)(?![\d分秒:：半点时零一二两三四五六七八九十])"
)
DEADLINE = re.compile(r"截止(?:时间|到|至)?(?:\s*[:：=]\s*|\s+|(?=" + DATE + r"))")


class Invalid(ValueError):
    pass


def number(s):
    if s.isdecimal():
        return int(s)
    s = s.replace("两", "二")
    digits = "零一二三四五六七八九"
    if "十" in s:
        a, _, b = s.partition("十")
        if a not in ("", "一", "二", "三", "四", "五") or (b and b not in list(digits)):
            raise Invalid("请用数字填写时间。")
        return (digits.index(a) if a else 1) * 10 + (digits.index(b) if b else 0)
    if len(s) != 1:
        raise Invalid("请用数字填写时间。")
    return digits.index(s)


def _clock(period, h, base, m):
    if not period:
        return h, 0
    if period in ("晚", "晚上", "午夜", "半夜") and h in (0, 12):
        return 0, 1
    if period == "凌晨" and h in (0, 12):
        return 0, 0
    if period == "中午" and h in (11, 12):
        return h, 0
    if period == "中午" and h in (1, 2):
        return h + 12, 0
    if period == "下午" and 1 <= h <= 12:
        return h + 12 if h < 12 else h, 0
    if period in ("晚上", "晚") and 6 <= h <= 11:
        return h + 12, 0
    if (period in ("上午", "早上") and 1 <= h <= 11) or (period == "凌晨" and 1 <= h <= 6):
        return h, 0
    if 1 <= h < 12:
        raise Invalid(
            f"时段不明确，请确认 {base:%Y-%m-%d} 周{'一二三四五六日'[base.weekday()]} "
            f"北京时间 {h:02d}:{m:02d} 或 {h+12:02d}:{m:02d}，用 24 小时制重新填写。"
        )
    raise Invalid("时段与时间不符，请用 24 小时制填写日期和时间。")


def timestamp(match, now):
    day, period, hour, mins, minute = match.groups()
    h = number(hour)
    m = 30 if minute == "半" else number((mins or minute or "0").rstrip("分"))
    if h > 23 or m > 59:
        raise Invalid("日期或时间无效。")
    if day.endswith("晚"):
        if period and period not in ("午夜", "半夜"):
            raise Invalid("请核对时段并用 24 小时制填写日期和时间。")
        period = period or ("晚上" if h < 18 else "")
    base = datetime.fromtimestamp(now, TZ)
    weekly = "周" in day or "星期" in day
    try:
        if weekly:
            delta = "一二三四五六日".index(day[-1].replace("天", "日")) - base.weekday()
            if day.startswith("下"):
                delta += 7
            base += timedelta(days=delta)
        elif "-" in day:
            base = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
        else:
            base += timedelta(days={"明天": 1, "明晚": 1, "后天": 2}.get(day, 0))
        h, rollover = _clock(period, h, base, m)
        due = (base.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=rollover)).timestamp()
    except Invalid:
        raise
    except (ValueError, OSError, OverflowError) as exc:
        raise Invalid("日期或时间无效。") from exc
    if weekly and day[0] not in "下本" and due <= now:
        due += 7 * 86400
    if due <= now:
        raise Invalid("请提供未来时间。")
    return due


def normalize(text, command):
    text = text.strip()
    if text.startswith("/群事务"):
        command, text = True, text[4:].strip()
    if command:
        verb, _, rest = text.partition(" ")
        aliases = {"list": "列表", "view": "查看", "join": "报名", "leave": "退出", "vote": "投票",
                   "create": "创建", "help": "帮助", "claim": "认领", "finish": "完成", "remind": "提醒我"}
        verb = aliases.get(verb.lower(), verb)
        if verb == "创建":
            kind, _, title = rest.strip().partition(" ")
            kind = {"poll": "投票", "event": "活动", "signup": "报名", "task": "待办",
                    "duty": "值日", "chain": "接龙"}.get(kind.lower(), kind)
            rest = f"{kind} {title}"
        return f"{verb} {rest}".strip() or "帮助"
    english = re.fullmatch(r"(?:please +)?create +(?:a |an )?(poll|event|signup|task) +(.+)", text, re.I)
    if english and not re.search(r'[?？“”"「」]|\b(?:if|unless|whether|not)\b', text, re.I):
        return normalize("create " + text[english.start(1):], True)
    poll = re.fullmatch(r"(?:请)?(?:帮我|给我)(?:创建|发起)(?:一个|个)?投票[ ：:]+(.+)", text)
    if poll and not re.search(r"[?？“”「」]|的话|不要|是否|能否", text):
        return "创建 投票 " + poll[1]
    match = re.fullmatch(
        r"(?:请)?(?:帮我|给我)(?:创建|新建|发起)(?:一个|一份|个)?(.+?)(?:的)?(报名表|投票|活动|接龙|待办|值日表)[。！!]?",
        text,
    )
    if not match or re.search(r"[?？“”「」\n]|吗$|么$|的话|不要|是否|能否", text):
        return None
    title, kind = match.groups()
    return f"创建 {kind.rstrip('表')} {title}"


def _poll(body, now):
    title, *options = [part.strip() for part in re.split("[|｜]", body)]
    # A time or capacity in the title or an option is ordinary poll content.
    # Only a labelled deadline in the heading or its own final field is parsed.
    field = None
    if marker := DEADLINE.search(title):
        title, field = title[:marker.start()].strip(), title[marker.end():].strip()
    if len(options) >= 3 and (marker := DEADLINE.match(options[-1])):
        if field is not None:
            raise Invalid("投票只能设置一个截止时间。")
        field = options.pop()[marker.end():].strip()
    if field is None:
        return title, options, 0
    when = WHEN.fullmatch(field)
    if not when:
        raise Invalid("请明确投票截止时间，如 聚餐 截止 明天 18:00 | 火锅 | 烧烤。")
    return title, options, timestamp(when, now)


def create(args, user, now):
    match = re.fullmatch(rf"({KINDS})表?\s+(.+)", args)
    if not match:
        raise Invalid(HELP)
    kind, body = match.groups()
    due, cap = 0, 0
    if kind == "投票":
        title, options, due = _poll(body, now)
    else:
        if when := WHEN.search(body):
            due = timestamp(when, now)
            body = body[: when.start()] + body[when.end() :]
        if re.search(DATE + r"|(?:下|本)?(?:周末|星期末)(?=.{0,10}(?:[晚早午]\S*|[0-9一二三四五六七八九十]点))|\d+[:：]\d+|(?:早上|晚上|下午)?" + NUMBER + r"点", body):
            raise Invalid("请写一个明确时间，如 明天 20:00 或 2027-01-01 09:00。")
        if limit := re.search(r"(?:限额?|上限)\s*(\d+)\s*人?", body):
            cap = int(limit[1])
            if kind not in ("报名", "活动") or not 1 <= cap <= 500:
                raise Invalid("报名或活动可限 1 到 500 人。")
            body = body[: limit.start()] + body[limit.end() :]
        title, *options = [x.strip() for x in re.split("[|｜]", body)]
    if not 1 <= len(title) <= 60:
        raise Invalid("标题需 1 到 60 字。")
    if kind == "投票":
        if (
            not 2 <= len(options) <= 10
            or len({unicode_normalize("NFKC", x).casefold() for x in options}) != len(options)
            or not all(0 < len(x) <= 24 for x in options)
        ):
            raise Invalid("请用 | 分隔 2 到 10 个不同选项，每项最多 24 字。")
    elif options:
        raise Invalid("只有投票可以提供选项。")
    return dict(
        kind=kind,
        title=title,
        owner=user,
        options=options,
        cap=cap,
        due=due,
        status="进行中",
        entries={},
        reminders=[],
        version=1,
    )


def summary(a, now):
    entries, cap = a["entries"], a["cap"]
    total = len(entries)
    status = a["status"]
    if status == "进行中" and 0 < a["due"] <= now and a["kind"] in ("报名", "活动", "投票", "接龙"):
        status = "已截止"
    return dict(
        kind=a["kind"],
        title=a["title"],
        status=status,
        due=a["due"],
        capacity=cap,
        count=min(cap or total, total),
        waiting=max(0, total - cap) if cap else 0,
        options=list(a["options"]),
        votes=[sum(v == i for v in entries.values()) for i, _ in enumerate(a["options"], 1)],
    )


def line(key, s):
    when = ""
    if s["due"]:
        due = datetime.fromtimestamp(s["due"], TZ)
        when = f" {due:%Y-%m-%d %H:%M}（周{'一二三四五六日'[due.weekday()]}，北京时间）"
    cap = f"/{s['capacity']} 候补{s['waiting']}" if s["capacity"] else ""
    return f"#{key} {s['kind']} {s['title']}{when} · {s['status']} · {s['count']}{cap}"


def detail(key, a, user, now, page=1):
    s = summary(a, now)
    result = [line(key, s)]
    e = a["entries"]
    if a["options"]:
        result.extend(f"{i}. {x}（{s['votes'][i - 1]}票）" for i, x in enumerate(a["options"], 1))
    if a["kind"] == "接龙":
        start = (page - 1) * 10
        result.extend(f"{i}. {v}" for i, v in enumerate(list(e.values())[start : start + 10], start + 1))
        if len(e) > start + 10:
            result.append(f"下一页 /群事务 查看 {key} {page + 1}")
    if user in e:
        pos = list(e).index(user) + 1
        if a["kind"] == "值日":
            result.append("本轮由你值日" if pos == 1 else f"你的顺位 {pos}")
        elif a["cap"] and pos > a["cap"]:
            result.append(f"你在候补第 {pos - a['cap']} 位")
        else:
            result.append(f"你已参与，第 {pos} 位")
    if a["due"] > now and a["status"] == "进行中":
        result.append(f"到时在本群公开提醒，需本人发送 /群事务 提醒我 {key}")
    return "\n".join(result)


def mutate(a, user, admin, action, arg, now, claimed):
    kind, e = a["kind"], a["entries"]
    manager = admin or a["owner"] == user
    if arg and action not in ("改期", "投票", "接龙"):
        raise Invalid("仅能以本人身份操作，请勿附带成员或其他参数。")
    if action == "取消提醒":
        if user in a["reminders"]:
            a["reminders"].remove(user)
        return "已取消你的提醒。"
    if a["status"] != "进行中":
        raise Invalid("事务已关闭。")
    if action in ("取消", "结束", "改期"):
        if not manager:
            raise Invalid("仅创建者或管理员可管理此事务。")
        if action == "改期":
            match = WHEN.fullmatch(arg)
            if not match:
                raise Invalid("改期 编号 明天 20:00")
            a["due"] = timestamp(match, now)
            a["version"] += 1
            a.pop("retry_at", None)
            a["reminders"].clear()
            return "已改期，提醒需重新同意。"
        a["status"] = "已取消" if action == "取消" else "已结束"
        a["reminders"].clear()
        return a["status"]
    if action == "提醒我":
        if a["due"] <= now or claimed:
            raise Invalid("请先设置未来时间，已发送的提醒不能重复订阅。")
        if user not in a["reminders"]:
            if len(a["reminders"]) >= 500:
                raise Invalid("订阅已满。")
            a["reminders"].append(user)
        return "已同意到时在本群公开提醒一次。"
    if summary(a, now)["status"] == "已截止":
        raise Invalid("已截止。")
    if action == "退出":
        if user not in e:
            raise Invalid("你尚未参与。")
        del e[user]
        return "已退出。"
    if user not in e and len(e) >= 500:
        raise Invalid("参与人数已达上限。")
    if action == "投票" and kind == "投票":
        if arg not in map(str, range(1, len(a["options"]) + 1)):
            raise Invalid(f"请投 1 到 {len(a['options'])} 之间的选项序号。")
        e[user] = int(arg)
        return "已记录你的选择，每人一票。"
    if action == "报名" and kind in ("报名", "活动", "值日"):
        e[user] = True
        return "已登记。"
    if action == "接龙" and kind == "接龙" and 1 <= len(arg) <= 60:
        e[user] = arg
        return "已更新你的公开接龙。"
    if action == "认领" and kind == "待办":
        if e and user not in e:
            raise Invalid("已有人认领。")
        e[user] = True
        return "已认领。"
    if action == "完成" and kind == "待办":
        if not manager and user not in e:
            raise Invalid("仅认领人、创建者或管理员可完成。")
        a["status"] = "已完成"
        a["reminders"].clear()
        return "已完成。"
    if action in ("轮换", "完成") and kind == "值日":
        first = next(iter(e), None)
        if first is None or (first != user and not manager):
            raise Invalid("需有值日成员，仅当值者、创建者或管理员可轮换。")
        e[first] = e.pop(first)
        return "已轮换。"
    raise Invalid("操作与事务类型或参数不符。请用 /群事务 帮助。")
