"""Small shared language checks for referenced events. No raw evidence crosses rooms."""
from __future__ import annotations

import re
import unicodedata

# A shared time, discourse marker or pronoun alone is never a subject.
_FILLER = re.compile(
    r"时间|安排|改期|这个|那个|大家|群里|群友|事情|这件事|上次|后来|之前|今天|明天|昨天|前天|"
    r"那天|下次|现在|今晚|晚上|上午|下午|一样|一起|已经|还是|有空|准备|说好|终于|真的|"
    r"你们|我们|最后|怎么|什么|确定|一个|是不是|有没有|一点|到时候|记得|记着|临时|顺便|还有|"
    r"(?:[零一二三四五六七八九十两\d]+[点时]|[0-9]+[:：][0-9]+)"
)
_TOPICS = (
    re.compile(r"考试|考完|考得|考的|考过|考砸|开考|备考|期末|期中|考场|成绩|考研|考公|出分"),
    re.compile(r"面试|面完|面得|面过|面挂|二面|三面"),
    re.compile(r"开黑|打本|组队|联机|约局|约了.{0,4}局|排位|打成|那局|打游戏|组上|打团"),
    re.compile(r"抽卡|池子|十连|出金|保底"),
)
_COMMIT = re.compile(
    r"(?:我(?:们)?|吾辈|咱(?:们)?|本人|本喵|人家|俺).{0,13}(?:来|去|守|等|约|参加|答应|记着|记得|上线|到场|陪|赴约|留了|准时|开打|一起|加入|有空|报名|定好|没忘)"
    r"|(?:记得|别忘|不要|不许|别再|必须).{0,8}(?:改|迟到|鸽|准时|上线|赴约)|不见不散|算我一个|到时见|老时间|老规矩"
    r"|(?:今晚|今天|明天|这次|待会|等会).{0,8}(?:照旧|几点|再约|开黑|开打|上线|到场|继续|打吗)|说好[了的]?的?一起"
)
_PAST_QUESTION = re.compile(r"后来|那次|上次|那天|前天|昨天|之前|上回|当时|那局|打成|赶上|顺利吗|完成了吗|怎么样了|结果")


def _topics(value: str) -> set[str]:
    text = unicodedata.normalize("NFKC", str(value or ""))[:1000].casefold()
    topics = {f"topic{i}" for i, pat in enumerate(_TOPICS) if pat.search(text)}
    cleaned = _FILLER.sub(" ", text)
    topics.update(re.findall(r"[a-z][a-z0-9_+-]{1,30}", cleaned))
    for part in re.findall(r"[\u3400-\u9fff]{2,}", cleaned):
        topics.update(part[i:i + 2] for i in range(len(part) - 1))
    return topics


def matches_topic(seed: str, text: str) -> bool:
    """Accept a concrete subject or a known paraphrase, including short Chinese questions."""
    return bool(_topics(seed) & _topics(text))


def followup_problem(seed: str, text: str, phase: str = "") -> str:
    if _COMMIT.search(text):
        return "unsupported_commitment"
    if not matches_topic(seed, text):
        return "off_topic"
    if phase == "past" and (
        not _PAST_QUESTION.search(text) or not re.search(r"[?？]|吗|没[呀啊]?$|如何|怎么样|有没有", text)
        or re.search(r"今天|明天|今晚|现在|待会|等会|照旧|[零一二三四五六七八九十两\d]+点", text)
    ):
        return "stale_plan"
    return ""
