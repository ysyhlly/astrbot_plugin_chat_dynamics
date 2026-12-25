"""Message tokenizer and sparse projections. Only the caller holds conversation data."""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .lexicon import FILLERS, FLAGS, PAIRS, PARTICLES
from .semantics import FACETS, SENSE

# A token has an open-vocabulary character, bigram or Latin ID, not a hash bucket.
FLAGS_RE = {k: re.compile(v) for k, v in FLAGS.items()}
TAGS_RE = {k: re.compile(v) for k, v in SENSE.items()}
FACETS_RE = {key: [re.compile(v) for v in patterns] for key, patterns in FACETS.items()}
NAMED = re.compile(r"(?:叫[作做]?|名字是|昵称是|名为|项目叫|代号|名字叫)[“「]?([\u3400-\u9fffa-z0-9]{2,10})")
ASK = {k: re.compile(pair[0]) for k, pair in PAIRS.items()}
ANSWER = {k: re.compile(pair[1]) for k, pair in PAIRS.items()}
FILL = re.compile("|".join(sorted(set(FILLERS), key=lambda s: (-len(s), s))))
STOP = frozenset(PARTICLES)
KEPT = set(
    "对焦 开机 开黑 开服 来回 下班 下雨 开始 游戏 拍照 关机 付款 开会 打印 出发 报价 处理 训练 作业 发布 预定 预算 改成 选择 技术 上线 吃饭 重启 开车 开播 打针 充电 作画".split()
)
WORDS = re.compile(r"[a-z0-9][a-z0-9_.+#\-]*|[\u3400-\u9fff]+")
MEDIA = re.compile(r"\[(?:图片|表情|动画表情|文件|语音|视频|合并转发|转发消息|引用|CQ:)[^\]]*\]", re.I)
BAD_TEXT = re.compile(r"https?://\S+|[a-f\d]{24,}|\d{7,}", re.I)
ALL = {"all", "所有人", "全体成员", "全体", "全员", "@all", "大家"}
MENTION = re.compile(r"(?<![\w.])@([^\s@,，、。!！?？:：()（）[\]<>]{1,64})", re.ASCII)
CQ_AT = re.compile(r"\[CQ:at,qq=([^,\]]+)[^\]]*\]", re.I)
CQ_REF = re.compile(r"\[CQ:reply,id=([^,\]]+)[^\]]*\]", re.I)
HEADING = re.compile(r"^(?:嗨|喂|嘿|你好|谢谢|早安|晚安|辛苦了|多谢|麻烦|请问|在吗|早上好|hello|hi)[,，!！ ]*", re.I)
VOCATIVE = re.compile(
    r"^(?:你|您|在吗|在不|帮|等等|来一下|请问|能不能|要不要|怎么看|觉得|麻烦|好呀|早[啊呀]|晚安|别|快来|几点|有空吗|呢|吗|[?？!！:：、,，。～~\s]|$)"
)
TAIL = re.compile(r"[,， ]+([^ ,，?？!！。]+)[?？!！。~～]*$")
EXCLUDED = (
    "hidden",
    "deleted",
    "recalled",
    "merged_into",
    "image_blocked",
    "is_private",
    "multi_speaker_ambient",
    "is_forward",
    "forwarded",
)
CONCEPTS = []
INDEX: dict[str, list[tuple[int, str]]] = {}


def _read_concepts():
    for line in Path(__file__).with_name("concepts.txt").read_text("utf8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        value, *variants = line.split()
        n = len(CONCEPTS)
        CONCEPTS.append((float(value), variants))
        for word in variants:
            INDEX.setdefault(word[0], []).append((n, word))


_read_concepts()


def ident(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("编号须为整数或字符串")
    key = str(value).strip()
    if len(key) > 200:
        raise ValueError("编号过长")
    return key


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().lower()


@dataclass(frozen=True, slots=True)
class Message:
    mid: str
    uid: str
    name: str
    text: str
    stamp: float | None
    scope: str
    channel: tuple[str, ...]
    topic: str
    label: str
    mentions: tuple[str, ...]
    quote: str
    author: str
    hidden: bool
    media: bool
    visual: tuple[str, str, str, str] = ("", "", "", "")
    embedding: tuple[float, ...] = ()

    @classmethod
    def parse(cls, row):
        if isinstance(row, cls):
            return row
        if not isinstance(row, dict):
            raise ValueError("每条消息须为对象")
        uid = ident(row.get("user_id", row.get("sender")))
        mid = ident(row.get("msg_id", row.get("id")))
        if not mid or not uid:
            raise ValueError("消息必须有 msg_id 和 user_id")
        text = row.get("text", "")
        if not isinstance(text, str):
            raise ValueError("text 须为字符串")
        text = text.strip()[:512]
        metadata = row.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("metadata 须为对象")
        stamp = row.get("timestamp")
        if stamp is not None:
            if isinstance(stamp, bool) or not isinstance(stamp, (float, int)) or not math.isfinite(stamp):
                raise ValueError("timestamp 须为有限的秒数")
            stamp = float(stamp)
        refs = list(dict.fromkeys(CQ_REF.findall(text)))
        ref = ident(row.get("reply_to_id", row.get("quote")))
        if len(refs) > 1 or (ref and refs and ref != refs[0]):
            raise ValueError("同一条消息有互相冲突的引用")
        ref = ref or (refs[0] if refs else "")
        mentions = row.get("mentioned_users", row.get("mentions")) or []
        if not isinstance(mentions, (tuple, list)):
            raise ValueError("mentioned_users 须为数组")
        mentions = [ident(v) for v in mentions] + CQ_AT.findall(text)
        scope = ident(row.get("scope", row.get("umo", row.get("group_id"))))
        channel = tuple(ident(row.get(k)) for k in ("platform_id", "bot_id", "persona_id", "group_id", "umo"))
        hidden = any(row.get(k) or metadata.get(k) for k in EXCLUDED) or any(
            name.lower() in {"friendmessage", "privatemessage", "private", "friend"}
            for name in (scope + ":" + channel[-1]).split(":")
        )
        text = CQ_REF.sub(" ", CQ_AT.sub(" ", text)).strip()
        media = bool(MEDIA.search(text) or metadata.get("image_attachments") or metadata.get("is_sticker"))
        visual = row.get("vision") or metadata.get("vision") or {}
        if not isinstance(visual, dict) or hidden:
            visual = {}

        def short(value, cap):
            if not isinstance(value, str) or hidden:
                return ""
            return normalize(" ".join(value[:cap].split()))

        observation = (
            short(visual.get("kind") or ("sticker" if metadata.get("is_sticker") else ""), 20),
            short(visual.get("text") or metadata.get("sticker_text"), 64),
            short(
                visual.get("caption") or metadata.get("sticker_description") or metadata.get("image_caption"),
                96,
            ),
            short(visual.get("mood") or metadata.get("sticker_emotion"), 32),
        )
        vector = row.get("embedding")
        embedding = ()
        if not hidden and vector is not None:
            if (
                not isinstance(vector, (list, tuple))
                or not 1 <= len(vector) <= 4096
                or not all(type(v) in (float, int) and abs(v) <= 1e12 and math.isfinite(v) for v in vector)
            ):
                raise ValueError("embedding 应为 1 到 4096 个有限数值")
            norm = math.sqrt(sum(v * v for v in vector))
            if norm:
                embedding = tuple(v / norm for v in vector)
        return cls(
            mid,
            uid,
            ident(row.get("sender_name")) or uid,
            text,
            stamp,
            scope,
            channel,
            ident(row.get("topic_id")),
            str(row.get("topic_label") or "").strip()[:48],
            tuple(dict.fromkeys(u for u in mentions if u)),
            ref,
            ident(
                row.get("reply_to_sender_id") or metadata.get("reply_to_sender_id") or metadata.get("reply_sender_id")
            ),
            bool(hidden),
            media,
            observation,
            embedding,
        )


@dataclass(frozen=True, slots=True)
class Encoding:
    raw: str
    flags: frozenset[str]
    ask: frozenset[str]
    answer: frozenset[str]
    uni: frozenset[str]
    bi: frozenset[str]
    ascii: frozenset[str]
    concepts: dict[int, str]
    tags: frozenset[str]
    facets: dict[str, frozenset[int]]
    named: tuple[str, ...]

    usable: bool
    tokens: frozenset[str]
    active_facets: tuple
    lexical_len: int
    ascii_number: bool


@dataclass(slots=True)
class PooledLexicon:
    """Only the axes used for cross-turn topic evidence, pooled in one pass."""

    raw: str
    uni: set
    bi: set
    ascii: set
    concepts: dict
    lexical_len: int

    @classmethod
    def combine(cls, encodings):
        uni, bi, latin, concepts = set(), set(), set(), {}
        for x in encodings:
            uni.update(x.uni)
            bi.update(x.bi)
            latin.update(x.ascii)
            concepts.update(x.concepts)
        return cls("", uni, bi, latin, concepts, len(uni) + len(latin))


_EMPTY = frozenset()
_FLAG = frozenset({"day", "phase"})
_UNITS = frozenset({"capacity", "weight", "distance", "resolution", "voltage", "clothing"})
_LATIN_SKIP = frozenset({"ok", "www", "http", "https", "the", "is", "to", "it", "of", "and"})


def encode(text: str) -> Encoding:
    raw = normalize(BAD_TEXT.sub(" ", MEDIA.sub(" ", text))).strip(" 。!！~～,，")
    flags = {k for k, pattern in FLAGS_RE.items() if pattern.search(raw)}
    tags = frozenset(k for k, pattern in TAGS_RE.items() if pattern.search(raw))
    facets = {k: frozenset(i for i, r in enumerate(v) if r.search(raw)) for k, v in FACETS_RE.items()}
    named = tuple(w for w in NAMED.findall(raw) if w not in ("什么", "什么名字", "啥名"))
    ask = {k for k, pattern in ASK.items() if pattern.search(raw)}
    if ask and re.search(
        r"多[长少久贵重远大]|几[位分月时楼天号点个]|啥[版色价]|哪[天里家儿]|什么|谁|怎么|为何|哪[一款]|咋", raw
    ):
        flags.add("question")
    if "question" not in flags:
        ask = set()
    else:
        if "price" in ask:
            ask -= {"size", "count"}
        if "hour" in ask:
            ask.discard("version")
            if ask - {"hour", "date", "stage"} and not re.search(r"几点|啥时|什么时候|何时|几时|时间", raw):
                ask.discard("hour")
        if "transport" in ask:
            ask.discard("location")
        if "arrival_done" in ask and "hour" in ask:
            ask.discard("arrival_done")
        if "meal_done" in ask and "food" in ask:
            ask.discard("food")
    if "size" in ask and "多少" in raw and len(ask) > 1 and not re.search(r"[克米寸重码内存帧瓦斤]|公里|[gkm]b", raw):
        ask.discard("size")
    ans = set()
    if "question" not in flags:
        ans = {k for k, pattern in ANSWER.items() if pattern.search(raw)}
        if facets["place"] and len(raw) <= 7:
            ans.add("location")
    units = _UNITS
    if ask & units:
        if "size" in ask or re.search(r"多少|多[远重长大]|几[个公斤米帧码瓦]", raw):
            ask.discard("size")
        else:
            ask -= units
    if ans & units:
        ans.discard("size")
    if "count" in ans and "size" in ans and re.search(r"几个?g|[兆克瓦寸]", raw):
        ans.discard("count")
    if "date" in ans and re.search(r"号(?:门|线|口|楼|桌|车|房)", raw):
        ans.discard("date")
    if "count" in ans and re.search(r"几?一个(?:人|小时|月|链接|问题|包|星期|事)|两个小时|一杯水", raw):
        ans.discard("count")
    if "price" in ans and re.search(r"[千百]米|米[八七九六五四三二一]|公斤|毫秒|分钟|小时|公里|\d+米$", raw):
        ans.discard("price")
    if "hour" in ans and re.search(r"小时|点[菜餐外单击]|点了个|时[间候]", raw) and "点半" not in raw:
        ans.discard("hour")
    if "color" in ans and not re.search(
        r"色|[红橙黄绿青蓝紫黑白灰粉金银棕褐米咖杏]的|^[红橙黄绿青蓝紫黑白灰粉金银棕褐米咖杏][吧呀啊]?$|[选要挑买]([个了])?[红橙黄绿青蓝紫黑白灰粉]",
        raw,
    ):
        ans.discard("color")
    if "location" in ans and re.search(r"地铁|打车|开车|连续|程序|公司里", raw) and "站" not in raw and "门" not in raw:
        ans.discard("location")
    uni, bi, latin = set(), set(), set()
    for item in WORDS.findall(FILL.sub(" ", raw)):
        if item.isascii():
            k = item.strip("._-")
            if (len(k) > 1 or (k.isalpha() and k + "工程" in raw)) and k not in _LATIN_SKIP:
                latin.add(k)
        else:
            uni.update(c for c in item if c not in STOP)
            bi.update(a + b for a, b in itertools.pairwise(item) if (a not in STOP and b not in STOP) or a + b in KEPT)
    concepts = {}
    for c in sorted(set(raw)):
        for n, word in INDEX.get(c, ()):
            if word in raw and len(word) > len(concepts.get(n, "")):
                if word.isascii() and re.search(r"(?<![a-z])" + re.escape(word) + "(?![a-z])", raw) is None:
                    continue
                concepts[n] = word
    tokens = flags | tags | {"q/" + k for k in ask} | {"a/" + k for k in ans}
    axes = tuple((k, v, k in _FLAG) for k, v in facets.items() if v)
    facets = {k: v or _EMPTY for k, v in facets.items()}
    return Encoding(
        raw,
        *(frozenset(s) if s else _EMPTY for s in (flags, ask, ans, uni, bi, latin)),
        concepts,
        tags or _EMPTY,
        facets,
        named,
        bool(raw and WORDS.search(raw)),
        frozenset(tokens) if tokens else _EMPTY,
        axes,
        len(uni) + len(latin),
        any(x.isdigit() for x in latin),
    )


def _shared_bigrams(a, b):
    """A fourth shared bigram saturates this feature. Avoid materializing large intersections."""
    if not a or not b:
        return 0
    if len(a) < 80 or len(b) < 80:
        return min(len(a & b), 4)
    if len(b) < len(a):
        a, b = b, a
    hits = 0
    for pair in itertools.islice(a, 12):
        if pair in b:
            hits += 1
            if hits == 4:
                return 4
    # Sparse overlap is faster in the C set implementation.
    return min(len(a & b), 4)


def lexical(q: Encoding, k: Encoding | PooledLexicon) -> dict:
    """Dot products of dynamic 1-hot and normalized 1-hot subspaces."""
    c = len(q.uni & k.uni) if q.uni and k.uni else 0
    latin = len(q.ascii & k.ascii) if q.ascii and k.ascii else 0
    shared = q.concepts and k.concepts and (q.concepts.keys() & k.concepts.keys())
    s = alias = 0.0
    if shared:
        order = sorted(shared)
        s = sum(CONCEPTS[n][0] for n in order)
        alias = sum(CONCEPTS[n][0] for n in order if q.concepts[n] != k.concepts[n])
    n = c + latin
    return {
        "uni": min(c, 6),
        "bi": _shared_bigrams(q.bi, k.bi),
        "latin": min(latin, 3),
        "cover": n / q.lexical_len if n else 0.0,
        "cos": n / math.sqrt(q.lexical_len * k.lexical_len) if n else 0.0,
        "sense": min(4.0, s),
        "alias": min(3.0, alias),
        "identical": int(q.raw == k.raw and bool(q.raw)),
    }


def name_index(history, aliases):
    if not isinstance(aliases, dict):
        raise ValueError("aliases 须为对象")
    names = {}
    for uid, label in {(e.uid, e.name) for e in history}:
        names.setdefault(normalize(uid), set()).add(uid)
        if label != uid:
            names.setdefault(normalize(label), set()).add(uid)
    for uid, variants in aliases.items():
        if not isinstance(variants, (list, tuple)):
            raise ValueError("别名应按 user_id 提供字符串列表")
        for name in variants:
            n = normalize(ident(name))
            if n:
                names.setdefault(n, set()).add(ident(uid))
    return names


def address(m, names):
    """Extract trusted platform fields, then unambiguous calls. Never match reported speech."""
    ids = [i for i in m.mentions if i not in ALL]
    s = normalize(m.text)
    public = any(i in ALL for i in m.mentions)
    unknown = False
    if not s.startswith(("“", "「", "『", '"', "‘", "转发", "引用")):
        for found in MENTION.finditer(s):
            raw = found.group(1).strip()
            choices = names.get(raw, ())
            if raw in ALL:
                public = True
            elif len(choices) == 1:
                if not m.mentions:
                    ids.append(next(iter(choices)))
            else:
                unknown = True
        s = MENTION.sub(" ", s).strip(" ,，:：、")
    if public:
        return (), "all", s
    if ids and (not unknown or m.mentions):
        return tuple(dict.fromkeys(ids)), "mention", s
    if unknown:
        return (), "unresolved_name", s
    plain = HEADING.sub("", s)
    tail = TAIL.search(s)
    last = tail.group(1) if tail else ""
    candidates = [n for n in names if plain.startswith(n) or last == n]
    for name in sorted(candidates, key=lambda n: (-len(n), n)):
        if (
            name in ALL
            or name in {"用户", "群主", "未知", "这个", "那个", "老师", "朋友", "同学", "你们", "我们", "自己"}
            or name.isdigit()
        ):
            continue
        if len(name) < 2 and name not in "甲乙丙丁戊己庚辛壬癸" and not name.isascii():
            continue
        starts = plain.startswith(name) and VOCATIVE.search(plain[len(name) :])
        ends = tail and tail.group(1) == name and re.search(r"[?？吗呢呀啊]|谢谢|辛苦|怎么看|怎么样", s[: tail.start()])
        if starts or ends:
            if len(names[name]) != 1:
                return (), "unresolved_name", s
            uid = next(iter(names[name]))
            if uid != m.uid:
                clean = plain[len(name) :] if starts else s[: tail.start()]
                return (uid,), "vocative", clean.strip(" ,，:：、")
    return (), "", s
