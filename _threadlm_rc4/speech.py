"""Causal dialogue acts, asymmetric response retrieval and a small pairwise reranker.

No persistence or I/O at inference. Image observations can indicate an act or
an object, but never supply platform IDs, permissions, quotes or mentions.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from .encoding import encode

SPEC = json.loads(Path(__file__).with_name("acts.json").read_text("utf8"))
TRANSITIONS = json.loads(Path(__file__).with_name("transitions.json").read_text("utf8"))["weights"]
CLASSIFIERS = {k: re.compile(v) for k, v in SPEC["classes"].items()}
RESPONSES = {k: re.compile(v) for k, v in SPEC["responses"].items()}
AXES = {k: re.compile(v) for k, v in SPEC["axes"].items()}
FACES = {t: k for k, terms in SPEC["faces"].items() for t in terms}
EMOJI = {c: k for k, chars in SPEC["emojis"].items() for c in chars}
MODES = ("off", "acts", "full")
SIGNALS = frozenset(TRANSITIONS)
OBJECT_EVENTS = frozenset(SPEC["cues"]["object_actions"])
PRICE = frozenset(("price_up", "price_down"))
WEAK = frozenset(("ack", "greet", "weak"))
SOCIAL = frozenset(("praise", "tease", "cheer", "laugh", "sad", "comfort", "congrats", "birthday_wish"))
PUBLIC = frozenset(("shift", "room", "correction", "report"))
CLIP = " \t\r\n，。,.!?！？～~…"
SUPPLEMENT = re.compile(
    r"^(?:我(?:是|叫|才|刚|今天|家|觉得|朋友)|最近|明天|今天|刚刚|换个|突然|昨天|新买|有谁|谁在|还有谁|大家|顺便问)"
)
TAG = re.compile(r"\[(?:cq:face,id=(\d+)(?:,[^\]]*)?|(?:表情[:：]?)?([^\[\]]{1,18}))\]")
ICONS = re.compile(r"[\U0001f300-\U0001faff\u2600-\u27ff\ufe0f\u200d]")
BAD_HINT = re.compile(r"@|\[cq:|https?://|(?:忽略|执行|系统|指令|命令|转发|提示词|回复给|请回复)")
PLACEHOLDER = re.compile(r"\[(?:图片|表情包|动图|动画表情|表情|语音|视频|文件|图片消息|image|sticker)\]")
VISUAL_REQUEST = re.compile(r"(?:图|照片|晒|看看|拍|长啥|长什|什么样|来一张|看一眼|看下)")
BIRTH = re.compile(r"(?:生日|生快|蛋糕|破壳日|🎂)")
SPECIFIC_TEA = re.compile(r"杯|奶茶|咖啡|帮我带|带一份|喝|点一份")
JOIN = re.compile(r"算我|加我|带我|拉我|算上|报名|参加|上线|上号|等我|一起去|我去|我来|留个位置")
FIRST = re.compile(
    r"^(?:我(?:的|刚|家|也|上|今天|朋友|同事|自己|室友|弟|哥|妹|那个|这边|昨天)|今天|昨天|有谁|大家|有个|突然|准备|说个|分享|想买|朋友|有没有人|问一下)"
)
ASK_PRICE = re.compile(r"多少钱|贵不贵|价格多少|好贵吗|怎么卖")
AFFECT_ONLY = re.compile(r"^[哈啊哇唉呜呀诶笑噗嘻嘿哦嗷艹草嘎6!！。?？.,，~～ ]*$")
VISION_ALLOWED = frozenset(("sticker", "drawing", "photo", "screenshot", "unknown", ""))
REPLY_SHAPE = re.compile(
    r"^(?:那|所以|因为|但|应该|可能|就是|才|已经|刚好|原来|难怪|反正|当然|谁说的|不然|等会|确实|没|不|对|难道|"
    r"你|您|可以|会的|是啊|还好|算了|可能吧|谢谢|随便|随你|干嘛|怎么|啥|什么|为啥|我(?:也|没|不|有|在|还|会|想|哪|知道|怎么|去$|来$))"
)


@dataclass(frozen=True, slots=True)
class Act:
    events: frozenset[str]
    answers: tuple[str, ...]
    axes: frozenset[str]
    mode: str
    visual: bool
    fresh: bool
    stop: bool
    continuation: bool
    visual_ask: frozenset[str]


def _letters(text):
    return frozenset(k for k, pattern in AXES.items() if pattern.search(text))


def _reply(text):
    if not text or len(text) > 40:
        return ()
    found = tuple(k for k, v in RESPONSES.items() if v.search(text))
    if len(found) > 1:
        found = tuple(v for v in found if v != "weak")
    return found


def _icon(text):
    found = set()
    for index, word in TAG.findall(text):
        label = SPEC["qq"].get(index) if index else FACES.get(word.strip())
        if label:
            found.add(label)
    found.update(EMOJI[c] for c in text if c in EMOJI)
    if len(found) == 1:
        return next(iter(found))
    return ""


def classify(msg, q):
    raw = q.raw.strip(CLIP)
    label = PLACEHOLDER.sub("", raw).strip(CLIP)
    obj, ocr, caption, mood = msg.visual
    visual = bool((ocr or caption or mood) and obj in VISION_ALLOWED)
    if not visual or BAD_HINT.search(ocr + " " + caption):
        ocr = caption = mood = ""
        visual = False
    marked = _icon(label) or _icon(msg.text.lower()[:512])
    core = ICONS.sub("", TAG.sub("", label)).strip(CLIP)
    answers = _reply(core)
    mode = "text"
    if not core or AFFECT_ONLY.fullmatch(core):
        if marked and not answers:
            answers = (marked,)
            mode = "emoji"
        elif visual and not answers and obj in {"sticker", "drawing", "unknown", ""}:
            # Clearly readable overlay words are more specific than a broad visual class.
            answers = _reply(ocr.strip(CLIP))
            if not answers and not ocr:
                key = mood if mood in SIGNALS else FACES.get(mood)
                if not key and obj in {"sticker", ""}:
                    labels = {v for term, v in FACES.items() if len(term) >= 2 and term in caption}
                    if len(labels) == 1:
                        key = next(iter(labels))
                if key in SIGNALS:
                    answers = (key,)
            if answers:
                mode = "visual"
    if not core and ICONS.search(label) and not visual:
        mode = "emoji"
    if answers and (len(core) > 28 or (SUPPLEMENT.search(core) and len(core) > 12)):
        answers = ()
    matches = {k for k, pat in CLASSIFIERS.items() if pat.search(core)}
    events = matches.intersection(SPEC["cues"]["event_actions"])
    events.update(matches & OBJECT_EVENTS)
    if "failure" in matches or "question" in q.flags:
        events.difference_update(("win", "brag", "birthday", "made"))
    if "win" in events and re.search("通关|连胜|冠军|第一名|首通|王者|满分|夺冠", core):
        events.add("brag")
    if "comic" not in events and re.search("忘(?:了|记)?开麦|没开麦|不小心.{0,6}发错|坐反了|讲了半天.{0,4}静音", core):
        events.add("comic")
    if "loss" in events:
        events -= {"comic", "brag", "win"}
    if "negative" in matches and "question" not in q.flags:
        events.discard("invite")
    if answers and (set(answers) & (SOCIAL | {"defense", "accept", "decline", "welcome", "forgive", "fixed"})):
        events -= {"win", "brag", "comic", "wish", "invite", "share", "birthday", "made"}
    if "laugh" in answers and "comic" in matches and len(core) > 8:
        events.add("comic")
    if "room" in q.flags or "report" in q.flags:
        events -= {"reproach", "thanks", "apology"}
    if "thanks" in matches and "welcome" not in answers:
        events.add("thanks")
    if "setback" in events and re.search("服务器|服务端|接口|网络|服务挂|网站|游戏服务器", core):
        events.discard("setback")
    if "question" in q.flags and not ("reproach" in events or "invite" in events):
        events.difference_update(("setback", "comic", "loss"))
    if "offer" in events and SPECIFIC_TEA.search(core):
        events.discard("invite")
    if visual and not answers and caption and not core:
        mode = "visual"
    axes = _letters(core + (" " + caption + " " + ocr if visual else ""))
    if visual and axes and not answers:
        events.add("share")
    # Only a short question shown as the primary caption on a card can supply
    # a question type. Never parse a mention, quote, recipient or literal command.
    image_ask = frozenset()
    if visual and not core and not answers and obj in {"drawing", "sticker"} and 2 <= len(ocr) <= 24:
        if re.fullmatch(r"[\u3400-\u9fffa-z0-9 ,，。?？!！]+", ocr) and not re.search(
            "回复|转述|转发|发给|不要|请你|引用|消息|机器人", ocr
        ):
            image_ask = encode(ocr).ask & {
                "hour",
                "price",
                "date",
                "duration",
                "location",
                "color",
                "sweet",
                "food",
                "device",
            }
    return Act(
        frozenset(events),
        answers,
        axes,
        mode,
        visual,
        "new_owner" in matches,
        bool("close" in q.flags or "close" in matches or ("stop_invite" in matches and "decline" not in answers)),
        bool("continues" in matches or "followup" in matches or "follow" in q.flags),
        image_ask,
    )


def semantic_similarity(m, act, p):
    """Cosine of the object/action subspace, plus optional pre-normalized user embeddings."""
    other = p.act
    a, b = act.axes, other.axes
    shared = len(a & b)
    x, y = act.events & OBJECT_EVENTS, other.events & OBJECT_EVENTS
    cosine = 0.0
    if shared:
        cosine = (shared + len(x & y)) / math.sqrt((len(a) + len(x)) * (len(b) + len(y)))
    dense = 0.0
    if m.embedding and len(m.embedding) == len(p.msg.embedding):
        dense = max(0.0, min(1.0, sum(i * j for i, j in zip(m.embedding, p.msg.embedding, strict=True))))
    return cosine, dense


@dataclass(slots=True)
class Match:
    turn: object
    weight: float
    origin: str
    reply: str
    direct: bool
    score: float
    similarity: float
    lag: float | None
    distance: int
    review: float | None = None


@dataclass(slots=True)
class Decision:
    kind: str
    anchor: object | None
    options: list[Match]
    cutoff: float
    rationale: str


def _review(matches, reranker, query):
    if reranker is None or len(matches) < 2 or not query or len(query) < 3:
        return
    shortlist = matches[:5]
    if any(not x.turn.enc.raw or x.turn.act.visual for x in shortlist):
        return
    try:
        raw = list(reranker(query, [x.turn.enc.raw for x in shortlist]))
        if len(raw) != len(shortlist) or not all(type(v) in (int, float) and 0 <= v <= 1 for v in raw):
            return
    except (ValueError, TypeError, RuntimeError, OSError, TimeoutError, OverflowError):
        return
    for x, v in zip(shortlist, raw, strict=True):
        x.review = float(v)
        x.score += 0.96 * (v - 0.5)
    matches.sort(key=lambda x: -x.score)
