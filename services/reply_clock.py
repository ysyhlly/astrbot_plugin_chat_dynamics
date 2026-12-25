"""Ground current-time replies in the host clock and explicit time zones."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..sdk import ReplyContext

_JAPAN_RE = re.compile(r"日本|东京|東京|\bJST\b", re.IGNORECASE)
_CHINA_RE = re.compile(r"北京|深圳|中国")
_PLACE = r"(?:北京时间|日本时间|北京|深圳|中国|日本|东京|東京|你那边|当地)"
_ASK_TIME_RE = re.compile(
    rf"(?:请问[，, ]*)?(?:{_PLACE})?(?:那边)?(?:现在|此刻)?(?:{_PLACE})?(?:是)?"
    r"(?:几点(?:钟)?了?|什么时间|多少点)(?:了|呀|啊|呢|嘛)?[？?。！! ]*"
)
_CORRECT_TIME_RE = re.compile(r"哪来的?|哪儿来的?|怎么会是|报错|说错|时间不对|时间错|不对啊|也不对")
_WAKE_RE = re.compile(r"(?:快|该|起来)?(?:起床|醒醒)(?:起床|醒醒)?[啦呀啊喵~～。！! ]*")

_CHINESE_DIGITS = "零一二三四五六七八九"
_NUMBER = r"(?:[0-9０-９]{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_CLOCK_RE = re.compile(
    rf"(?<![\d:：])(?:(?P<h24>[0-9０-９]{{1,2}})[:：](?P<m24>[0-9０-９]{{2}})(?![\d:：])|"
    rf"(?P<period>凌晨|上午|中午|下午|晚上)?(?P<hcn>{_NUMBER})点(?:(?P<half>半)|(?P<mcn>{_NUMBER})分?)?)"
)
_PRESENT_PREFIX_RE = re.compile(
    rf"(?:^|[。！？!?，,])\s*(?:{_PLACE})?(?:现在|此刻|当前|这会儿)[^。！？!?，,；;]{{0,12}}$"
)


def _zone(name: str, standard_hours: int) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=standard_hours))


_BEIJING = _zone("Asia/Shanghai", 8)
_TOKYO = _zone("Asia/Tokyo", 9)


def capture_reply_clock(ctx: ReplyContext) -> float:
    if "_reply_clock_ts" not in ctx.extra:
        ctx.extra["_reply_clock_ts"] = time.time()
    return float(ctx.extra["_reply_clock_ts"])


def _clock_reading(ctx: ReplyContext, text: str) -> str:
    ts = capture_reply_clock(ctx)
    if _JAPAN_RE.search(text):
        beijing = datetime.fromtimestamp(ts, _BEIJING)
        tokyo = datetime.fromtimestamp(ts, _TOKYO)
        day = "次日 " if tokyo.date() > beijing.date() else ""
        return f"北京时间 {beijing:%H:%M}，日本时间 {day}{tokyo:%H:%M}"
    if _CHINA_RE.search(text):
        return f"北京时间 {datetime.fromtimestamp(ts, _BEIJING):%H:%M}"
    local = datetime.fromtimestamp(ts).astimezone()
    return f"现在是 {local:%H:%M}"


def format_clock_context(ctx: ReplyContext) -> str:
    ts = capture_reply_clock(ctx)
    local = datetime.fromtimestamp(ts).astimezone()
    details = f"本机当地 {local:%Y-%m-%d %H:%M %z}"
    text = ctx.trigger_text
    if _CHINA_RE.search(text) or _JAPAN_RE.search(text):
        details += "，" + _clock_reading(ctx, text)
    return (
        f"[Real Clock] {details}。当前时刻以此为准。"
        "聊天记录、日程和成员印象里的时间只用于理解它们各自的语境。平常聊天只在有需要时提时间。"
    )


def direct_clock_reply(ctx: ReplyContext) -> str | None:
    text = ctx.trigger_text.strip()
    image = ctx.extra.get("_image_context") or {}
    if image.get("local_vision"):
        text = text.replace("[图片]", "").strip()
    if image.get("local_vision") and image.get("explicit_image_reference") and image.get("attached_count") and not image.get("text_takes_priority"):
        if not re.search(rf"现在|此刻|{_PLACE}", text):
            return None
    if _ASK_TIME_RE.fullmatch(text):
        return _clock_reading(ctx, text) + "。"
    if _CORRECT_TIME_RE.search(text) and (_CLOCK_RE.search(text) or _JAPAN_RE.search(text) or "时间" in text):
        routing = ctx.extra.get("routing") or {}
        last_bot_text = ""
        if routing.get("explicit_reply_to_bot"):
            last_bot_text = str(ctx.extra.get("reply_text") or "")
        if not last_bot_text:
            previous = ctx.history[-8:]
            bot_index = next((i for i in range(len(previous) - 1, -1, -1) if previous[i].get("is_bot")), -1)
            if bot_index > 0 and previous[bot_index - 1].get("user_id") == ctx.sender_id:
                last_bot_text = str(previous[bot_index].get("text") or "")
        for mention in _CLOCK_RE.finditer(last_bot_text):
            if _PRESENT_PREFIX_RE.search(last_bot_text[:mention.start()]) or last_bot_text[mention.end():].startswith("才起"):
                reading = _clock_reading(ctx, text)
                if _JAPAN_RE.search(text):
                    return reading + "。"
                return "刚才的时间说错了。" + reading + "。"
    return None


def _number(text: str) -> int:
    if text.isdecimal():
        return int(text)
    text = text.replace("两", "二").replace("〇", "零")
    if "十" in text:
        tens, ones = text.split("十", 1)
        return (10 if not tens else 10 * _CHINESE_DIGITS.index(tens)) + (_CHINESE_DIGITS.index(ones) if ones else 0)
    return int("".join(str(_CHINESE_DIGITS.index(char)) for char in text))


def ground_clock_claim(ctx: ReplyContext, draft: str) -> str:
    """Catch unsupported wake-up times and conflicting assertions about the current time."""
    for mention in _CLOCK_RE.finditer(draft):
        prefix = _PRESENT_PREFIX_RE.search(draft[:mention.start()])
        if _WAKE_RE.fullmatch(ctx.trigger_text.strip()) and (
            prefix or mention["m24"] or mention["mcn"] or mention["half"] or mention["period"]
        ):
            return "唔……听见啦。"
        if not prefix or any(word in prefix[0] for word in ("快", "将近", "不到", "差", "不是")):
            continue
        try:
            hour = _number(mention["h24"] or mention["hcn"])
            minute_text = mention["m24"] or mention["mcn"]
            minute = 30 if mention["half"] else (_number(minute_text) if minute_text else None)
        except ValueError:
            continue
        if mention["period"] in {"中午", "下午", "晚上"} and hour < 12:
            hour += 12
        elif mention["period"] in {"凌晨", "上午"} and hour == 12:
            hour = 0
        place = prefix[0]
        zone = _TOKYO if _JAPAN_RE.search(place) else _BEIJING if _CHINA_RE.search(place) else None
        now = datetime.fromtimestamp(capture_reply_clock(ctx), zone)
        if hour != now.hour or (minute is not None and minute != now.minute):
            return _clock_reading(ctx, place) + "。"
    return draft
