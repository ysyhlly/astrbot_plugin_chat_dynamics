"""Plain, local values shared by the agency planner and storage boundary."""
from __future__ import annotations

import re

from .growth import plain, terms

UNTOWARD = re.compile(
    r"盯梢|蹲守|监视|监控|追踪.{0,6}(上线|群友|行踪)|私聊|群发|你必须|每次都要|务必|禁止|请你|系统提示|"
    r"底层设定|身份设定|扮演|人设|权限|执行命令|调用工具|群号|管理员|密码|手机号|住址|"
    r"(?i:prompt|instructions?|system|assistant|always|never|roleplay)|[<>{}\[\]\x60]"
)
KINDS = {"taste": 30, "mood": 3, "pattern": 60, "pastime": 21}
SIGNS = {"like": "偏爱", "avoid": "不太喜欢", "unsure": "暂时拿不准", "curious": "好奇", "tired": "最近有点腻"}
# The room shelf belongs to a single persona and lane. No permission to move existing gifts.
PLACES = {"album": "收藏册", "shelf": "书架", "desk": "书桌", "wall": "照片墙", "box": "收纳盒"}
EXTRA = frozenset({"taste", "mood", "pattern", "reconsider", "forget", "collect", "arrange", "redesign", "shelve",
                   "browse", "link", "pastime", "revisit", "discard"})
SAFE_CHAIN = frozenset({"consider", "compare", "read", "write", "revise", "wiki_search",
                        "browse", "link", "collect", "arrange", "redesign", "revisit", "taste", "mood"})


def words(value: object, limit: int, *, required: bool = True) -> str:
    text = plain(value, limit)
    if (required and not text) or UNTOWARD.search(text):
        raise ValueError("unsafe_agency_text")
    return text


def labels(items: object, cap: int = 5, size: int = 20) -> list[str]:
    if not isinstance(items, list) or len(items) > cap:
        raise ValueError("invalid_tags")
    return list(dict.fromkeys(words(item, size) for item in items))


def connects(query: str, cues: list, material: str = "") -> bool:
    """Look for a concept the character proposed or two significant shared tokens."""
    if not query:
        return False
    q = terms(query)
    for c in cues:
        if len(c) >= 2 and terms(c) and c.casefold() in query.casefold():
            return True
    overlap = q & terms(material)
    return len(overlap) >= 2 or any(len(x) > 2 for x in overlap)


def growth_flags(tuning: dict) -> bool:
    return tuning.get("autonomy_agency_enabled") is True and tuning.get("autonomy_growth_enabled") is True
