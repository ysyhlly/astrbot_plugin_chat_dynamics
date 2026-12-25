"""Keep host quote previews separate from words spoken by the sender."""

from __future__ import annotations

import re
import sys
from typing import Any

from ..scope import can_participate

# Runs before AstrBot's built-in empty mention waiter (maxsize - 1).
BEFORE_EMPTY_MENTION = sys.maxsize


def sender_words(text: str, reply_to_id: str = "") -> str:
    """Remove an adapter preview only if its ID matches the actual Reply component."""
    body = str(text or "").strip()
    key = str(reply_to_id or "").strip()
    if key and len(key) <= 96 and body.startswith("[引用消息("):
        end = re.search(r"\bMSG_ID:\s*" + re.escape(key) + r"\s*\)\]", body[:8192])
        if end:
            return body[end.end() :].strip()
    return body


def quiet_empty_mention(scheduler: Any, event: Any) -> None:
    """Keep the host waiter but don't start a second, unspecific LLM reply on an empty @."""
    try:
        from astrbot.core.config.runtime import current_message_config
        from astrbot.core.config.snapshot import AstrBotConfigSnapshot

        gid = str(event.get_group_id() or "").strip()
        if not gid or not can_participate(scheduler, gid, event.unified_msg_origin):
            return
        parts = [x for x in event.get_messages() if type(x).__name__.lower() != "plain" or str(x.text or "").strip()]
        if len(parts) != 1 or type(parts[0]).__name__.lower() != "at":
            return
        bot = str(event.get_self_id() or "").strip()
        if not bot or str(getattr(parts[0], "qq", "")) != bot or str(event.get_sender_id()) == bot:
            return
        scope = current_message_config.get()
        if not scope or not scope.active or scope.umo != event.unified_msg_origin:
            return
        if not isinstance(scope.config, AstrBotConfigSnapshot):
            return
        settings = scope.config.get("platform_settings")
        if settings and settings.get("empty_mention_waiting", True) and settings.get("empty_mention_waiting_need_reply", True):
            scope.config["platform_settings"] = dict(settings, empty_mention_waiting_need_reply=False)
    except (ImportError, AttributeError, TypeError, KeyError):
        # Older AstrBot without event-scoped config: never edit a shared profile.
        return


_STOP = re.compile(
    r"^(?:(?:好[了啦]|行了|够了|算了|哎|欸|诶|唉|喂|等下|等等|麻烦|请你?|拜托|谢谢你?)[,，。!！、\s]*){0,3}"
    r"(?:你)?(?:可以|能不能|能否|可不可以)?(?:先|赶快|马上|赶紧|现在|直接)?(?:"
    r"停(?:一?下|一?停|住|止(?:回复|发送|说话|回答|继续|输出|生成|发言|讲述|讲解|聊天)?)?|"
    r"(?:别|不要|不用|不必|不许|无需|不想听你)(?:给我|再|接着|继续|往下|接下去|发下去|一直){0,3}"
    r"(?:说话|说|讲|聊|发|回(?:复)?(?:我)?|提|问|答|解释|回答|继续|刷屏|发消息|念|打扰我|讲下去|补充|往下说)"
    r"(?:下去|了|这个|这件事|这个话题|这事|这段|后面|剩下的|啦|了吧){0,2}|"
    r"打住|闭嘴|安静(?:点|一下)|到此为止|适可而止|住口|别吵了|够了|到这[里儿]?就好|"
    r"不想(?:再)?听(?:了|下去)|后面(?:的)?(?:别|不用)(?:再)?(?:说|发|讲)了|"
    r"(?:hey\s+)?(?:stop(?:\s+(?:talking|it|now))?|shut\s+up|be\s+quiet)"
    r")(?:吧|啦|啊|呀|呢|哦|了|哈|喽){0,2}(?:行吗|好吗|可以吗|好不好)?(?=$|[\s。！!？，,、?~～…；;]|我想|让我|我要|我有|我来|我先|听我|等我|换个|换一)",
    re.I,
)
_META_STOP = re.compile(
    r"^(?:怎么|为什么|谁说|他|她|有人|举例|如果|假如|比如|翻译|复读|原话|你说|你刚才说|我没叫|我没让|我不是让|我没说)"
    r"|(?:啥意思|什么意思|怎么翻译|怎么写|怎么说|这[句个]话|这个词|这[两二三四]个字|别停|不要停|继续说吧|接着说吧)"
    r"|^(?:你)?(?:先)?(?:停|停止|停一下|打住|闭嘴|别说了|别发了)[吗么？?]"
    r"|^(?:你)?(?:还真|还)?别说[,，、\s]|^停了(?:[。！!，,\s]|$)"
)


def _stop_words(text: str, names) -> str:
    words = str(text or "").strip()
    if not words or len(words) > 500:
        return ""
    prefixes = {str(n).strip() for n in names or () if n} | {"机器人", "bot"}
    for name in sorted(prefixes, key=len, reverse=True):
        if name and words.removeprefix("@").casefold().startswith(name.casefold()):
            words = words.removeprefix("@")[len(name) :].lstrip(" ，,。！、:：")
            break
    return "" if _META_STOP.search(words) else words


def standalone_stop(text: str, names=()) -> bool:
    """Only an independent imperative ends the turn. Keep new requests following an interruption."""
    punctuation = " \t\r\n.。！!？，,、?~～…；;"
    words = _stop_words(text, names).rstrip(punctuation)
    words = re.sub(r"(?:谢谢你?|拜托了)$", "", words).rstrip(punctuation)
    return bool(words and _STOP.fullmatch(words))


def explicit_stop(text: str, names=()) -> bool:
    """A compound request may stop the current bubbles and still introduce a new topic."""
    return standalone_stop(text, names) or bool(_STOP.match(_stop_words(text, names)))


_NAME = r"([\u3400-\u9fffA-Za-z·・ぁ-んァ-ヶ]{2,16}?)"
_WHO = re.compile(
    rf"(?:(?:你(?:还)?知道)?{_NAME}是(?:哪一?位|谁|什么人|哪个角色)|"
    rf"(?:谁是|哪位是|介绍一下|介绍下){_NAME}|"
    rf"(?:你(?:还)?)?(?:认识|认得|熟悉){_NAME}(?:吗|嘛|么|不|[?？])|"
    rf"{_NAME}你(?:还)?认识吗)[呢吗嘛呀啊哦啦？?！! 。]*"
)
_GENERIC = re.compile(
    r"(?:你|我|他|她|它|这|那|这个|那个|你们|我们|他们|她们|大家|人家|对方|别人|自己|你知不知道我)(?:到底|究竟)?"
)


def named_person_question(text: str) -> bool:
    """A named character question can need local worldbook context even in a short turn."""
    q = str(text or "").strip()
    if not q or len(q) > 64 or re.search(
        r"私聊|私信|转发|翻译|代写|写一句|举例|假设|这么说|引用消息|(?:[他她人你我]|据)说[，,]|^/|https?://", q
    ):
        return False
    q = re.sub(r"^(?:请问|问一下|话说|那个|[\u3400-\u9fff]{2,5})[，,、\s]+", "", q)
    match = _WHO.fullmatch(q)
    if not match:
        return False
    name = next(part for part in match.groups() if part)
    return not _GENERIC.fullmatch(name) and not re.search(
        r"怎么|为什么|今天|明天|天气|什么|哪里|一下|知道|说的|叫你|群里|说过|我叫|刚才|刚刚|你说|我说", name
    )
