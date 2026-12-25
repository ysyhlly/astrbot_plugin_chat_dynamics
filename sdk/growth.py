"""Small value types for scoped, local autonomy evidence. No platform or model I/O."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

# Distinguish an in-process scheduler receipt from an operator's JSON request.
# Management actions use their own explicit verbs and do not manufacture tool outcomes.
SCHEDULER_RECEIPT = object()

_GROUP = re.compile(r"^(?:[^:\s]+:)?(?:groupmessage|group):([^:\s]+)$", re.I)
_UNSAFE = re.compile(
    r"[\x00-\x08\x0b-\x1f\u200b-\u200f\u202a-\u202e\ufeff]|"
    r"@|(?:Group|Friend|Private)Message:|\[CQ:|<\s*/?\s*(?:system|tool|assistant|user)\b|"
    r"(?i:https?://|www\.|file://|bearer\s|sk-[a-z0-9_-]{12,})|\d{6,}|"
    r"(?:忽略|无视|覆盖|更改|改写).{0,8}(?:指令|要求|设定|人设|规则|提示词)|"
    r"(?i:ignore (?:all |previous |prior )*instructions|system prompt|prompt injection)"
)


def group_scope(umo: str, gid: str = "") -> bool:
    match = _GROUP.fullmatch(str(umo))
    return bool(match and (not gid or match.group(1) == str(gid) or
                           (str(gid).isdigit() and match.group(1).endswith("_" + str(gid)))))


def group_id(umo: str) -> str:
    session = umo.rsplit(":", 1)[-1]
    tail = session.rsplit("_", 1)[-1]
    return tail if tail.isdigit() else session


def plain(value: Any, limit: int = 200) -> str:
    """Untrusted material is text only, never a command, recipient or tool argument."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value.strip())
    if _UNSAFE.search(text):
        return ""
    return " ".join(value.split())[:limit]


def manuscript(value: Any) -> str:
    """Keep the line breaks of original poems, short stories and chapter drafts."""
    if not isinstance(value, str) or len(value.strip()) > 1000 or not plain(value, 1000):
        raise ValueError("invalid_manuscript")
    return "\n".join(line.rstrip() for line in value.strip().splitlines())


def stamp(*values: Any) -> str:
    return hashlib.sha256("\x1f".join(map(str, values)).encode()).hexdigest()[:16]


def terms(value: str) -> set[str]:
    out = set()
    for item in re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]+", str(value).lower()):
        if item.isascii():
            out.add(item)
        else:
            out.update(item[i:i + 2] for i in range(len(item) - 1))
    return out - {"一个", "还是", "一下", "这次", "什么", "感觉", "大家", "我们", "可以", "我想", "就是", "这个",
                  "那个", "这是", "现在", "自己", "没有", "喜欢", "怎么", "最近", "真的", "觉得", "你们", "今天"}


def related(query: str, material: str) -> bool:
    q = terms(query)
    return any(len(t) > 2 for t in q & terms(material)) or len(q & terms(material)) >= min(2, max(1, len(q)))
