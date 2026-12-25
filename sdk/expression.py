"""Export only positive, explicit, known first-person rules. Never forward a role prompt."""
from __future__ import annotations

import re
from typing import Any

SOFT_BOUNDARY = re.compile(
    r"^(?:[啊呀诶唉哎呃嗯哈嗐，,、！!。\s~～…]*)(?:你|您|请|求你|能不能)?(?:别|别再|不要|别老|别总)"
    r"(?:这么|这样|那样|那么)(?:说|讲|叫我|笑我|调侃我|开玩笑|逗我|损我|喊我)"
    r"(?:我|了|啦|嘛|啊|呀|吧|哦|好吗|好嘛|好不好|[，,。！!？?…~～\s]|哈)*$"
)

_FIRST = re.compile(r"(?:第一人称(?:稳定|固定|统一|始终|一律|用|为|是|使用)*|(?<![不禁])自称)(?:自称|使用|用|为|是|固定|统一|稳定)*[：:「『“\"'\s]*(吾辈|本喵|本人|在下|咱|俺|我)")
_QUOTED = re.compile(r"「[^」\n]+」|『[^』\n]+』|“[^”\n]+”|‘[^’\n]+’|《[^》\n]+》|\"[^\"\n]+\"")
_CHOICES = {"吾辈", "本喵", "本人", "在下", "咱", "俺", "我"}


def preferred_self(character: dict[str, Any] | None) -> str:
    card = character or {}
    value = str(card.get("first_person") or "")
    if value in _CHOICES:
        return value
    prompt = str(card.get("system_prompt") or "")
    for match in _FIRST.finditer(prompt):
        if not re.search(r"(?:禁止|不要|不应|不能|不得|避免|不再|不许|别|不).{0,5}$", prompt[max(0, match.start()-10):match.start()]):
            return match[1]
    return ""


def wrong_voice(text: str, character: dict[str, Any] | None) -> bool:
    preferred = preferred_self(character)
    if preferred in ("", "我"):
        return False
    # Quoted speech, titles, plural pronouns and lexical compounds are not self-address.
    plain = _QUOTED.sub("", text)
    return bool(re.search(r"(?<![自忘敌你唯无利本故])我(?!们|方|国|校|司|军|行我素|见犹怜)", plain))
