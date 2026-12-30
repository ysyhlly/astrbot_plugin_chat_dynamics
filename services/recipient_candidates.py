"""Short-lived addressee evidence, separate from discussion membership and wake permission."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..models import ConversationNode, RoutingResult
from .graph_identity import ALL, match_bot_call, quote_author
from .topic_state import ending, text_keys, usable

if TYPE_CHECKING:
    from .threadlm_route import Check
    from .topic_join import Anchor

RECENT = 12
LOOKBACK = 32
LIMIT = 3
LIFETIME = 900.0
ACTIVE = 120.0
EDGE = "recipient_edge"
_NOISE = re.compile(
    r"^(?:[哈呵嗯哦啊噢草艹唉笑诶哎呃嘻好]+|6+|[+＋]1|ok|确实|是的|没错|笑死我?了?|牛[逼批]|收到|可以|对+)[呀啊吧~～。!！?？]*$",
    re.I,
)
_ROOM = re.compile(
    r"^(?:请问下?|问一下|想问下|话说|那个|诶|有无)?[，, ]*(?:大家|各位|群友们?|群里|兄弟们|朋友们|大伙|你们谁|有没有人|有人(?:知道|想|要|会|玩|能|在)|谁(?:知道|能|会|想|要来|有空)|换个话题|另一个问题|说点别的)"
)
_SELF = re.compile(
    r"^(?:再?补充(?:一句|一点|一下|说明)|更正(?:一下|前面|刚才)|我(?:刚才|刚刚)?(?:说错|打错|写错|漏说|发错|忘说)|接上[条面]|接着我刚才|对了我还)"
)
_SHIFT = re.compile(r"^(?:换个话题|另一个问题|说点别的|另外问|说个别的|先不聊|先不说|问个别的)")
_REPLY = re.compile(
    r"你(?!们)|您|刚才(?:说|那)|那(?:个|边|怎么办|就|我)|所以呢|这个呢|还是不|没问题|我也是|^(?:不是[，, ]|因为|要不|应该|试试|可以[啊呀的]|我觉得|我也|对啊|没[有错]|后来呢)"
)
_QUESTION = re.compile(
    r"[?？]|吗[呀啊呢]?$|呢$|多少|几点|多久|什么时候|哪里|哪儿|为啥|为什么|怎么|有没有|要不要|行不行|能不能"
)
_PRICE = re.compile(r"多少[钱元块]|多少钱|多贵|价[钱格位]|花了多少|买了多少|多少买|几块|多[少小]米|什么价|预算多少")
_TIME = re.compile(r"几点|何时|什么时候|哪天|啥时候|多久|晚上.*(?:来|上|约|开|玩|打).*吗")
_AMOUNT = re.compile(
    r"(?:\d+(?:\.\d+)?|[零〇一两二三四五六七八九十百千万]+)(?:[块元圆刀]|人民币|[kKwW](?![a-zA-Z])|[，, ]*(?:二手|包邮|入的|买的))|[一两二三四五六七八九][百千万][零〇一两二三四五六七八九十百千]*"
    r"|(?<!\d)(?<![零〇一两二三四五六七八九十\d][:：点时])\d{2,5}$"
)
CLOCK_HM = r"(?<!\d)(?:[01]?\d|2[0-3])[:：][0-5]\d(?!\d)"
_CLOCK = re.compile(
    rf"(?:[零〇一两二三四五六七八九十百\d]+(?:点|时|分钟|小时|周|天后)|{CLOCK_HM}|今晚|明早|明天|后天|周[一二三四五六日天])"
)
_MEDIA = re.compile(r"\[(?:图片|语音|视频|表情|动画表情|文件|合并转发|引用|转发消息|CQ:)[^]]*]", re.I)
_NAME = re.compile(r"[\w\u3400-\u9fff·\-]{2,20}")
_COMMON_NAMES = frozenset(
    "大家 各位 我们 你们 他们 这个 那个 今天 现在 刚才 群友 群主 管理员 同学 兄弟 朋友 老师 用户 未知".split()
)


def is_text(n: ConversationNode) -> bool:
    return bool(
        n.text.strip()
        and usable(n)
        and not _MEDIA.search(n.text)
        and not any(
            n.metadata.get(k)
            for k in (
                "image_attachments",
                "reply_image_attachments",
                "is_sticker",
                "multi_speaker_ambient",
                "is_private",
                "forwarded",
                "is_forward",
            )
        )
    )


def recent(dag, node: ConversationNode, excluded: set[str]) -> list[ConversationNode]:
    """Newest first, never a later arrival at the same timestamp."""
    ordered = dag.get_recent_nodes(0)
    prior = []
    found = False
    for n in reversed(ordered):
        if n is node or n.msg_id == node.msg_id:
            found = True
            continue
        if not found or n.msg_id in excluded:
            continue
        if not 0 <= node.timestamp - n.timestamp <= min(LIFETIME, dag.ttl_seconds, dag.threads.lifetime):
            break
        if usable(n):
            prior.append(n)
        if len(prior) >= LOOKBACK:
            break
    return prior


def called_peer(text: str, rows: list[ConversationNode], author: str, bot: str, names: tuple[str, ...]) -> str:
    """Accept only an unambiguous, actual vocative using a recently observed display name."""
    owners: dict[str, set[str]] = {}
    for row in rows:
        name = (row.sender_name or "").strip().casefold()
        if (
            name
            and name in text.casefold()
            and name != row.user_id
            and name not in _COMMON_NAMES
            and not name.isdecimal()
            and _NAME.fullmatch(name)
        ):
            owners.setdefault(name, set()).add(row.user_id)
    if not owners or match_bot_call(text, names):
        return ""
    hits = {u for name, ids in owners.items() if match_bot_call(text, (name,)) for u in ids}
    return next(iter(hits)) if len(hits) == 1 and not hits.intersection((author, bot)) else ""


def directed(dag, n: ConversationNode) -> tuple[str, ...]:
    """Only direct or previously corroborated edges can support the next turn."""
    if n.mentioned_users:
        return tuple(dict.fromkeys(n.mentioned_users))
    edge = n.metadata.get(EDGE)
    if isinstance(edge, dict) and edge.get("source") == "quoted_to_peer":
        return tuple(edge["to"])
    author = quote_author(n.metadata)
    if not author and n.reply_to_id and (parent := dag.quoted(n)):
        author = parent.user_id
    if author:
        return (author,)
    if n.reply_to_id:
        return ()
    if isinstance(edge, dict) and edge.get("active"):
        for ref in edge["evidence"]:
            parent = dag.nodes.get(ref)
            if not parent or not usable(parent) or parent.user_id not in edge["to"]:
                return ()
        return tuple(edge["to"])
    return ()


def answer_shape(question: str, reply: str) -> bool:
    if _QUESTION.search(reply):
        return False
    clock = _CLOCK.search(reply)
    if _PRICE.search(question):
        return bool(not clock and _AMOUNT.search(reply))
    if _TIME.search(question):
        return bool(clock and not _AMOUNT.search(reply))
    return False


@dataclass(frozen=True, slots=True)
class Line:
    mid: str
    uid: str
    text: str
    stamp: float
    age: float
    distance: int
    to: tuple[str, ...]
    is_bot: bool
    question: bool
    topic: str


@dataclass(frozen=True, slots=True)
class Pick:
    line: Line
    incoming: bool
    returning: bool
    answer: bool
    shared: int
    semantic: float = 0.0
    previous: bool = False
    addressed: bool = False

    @property
    def score(self) -> float:
        line = self.line
        proximity = 1.0 / math.sqrt(1.0 + line.distance)
        freshness = 1.0 / (1.0 + line.age / ACTIVE)
        return (
            proximity * (0.50 + 0.50 * freshness)
            + 0.52 * self.incoming
            + 0.18 * self.returning
            + 0.68 * self.answer
            + 0.06 * line.question
            + 0.085 * min(self.shared, 3)
            + 0.68 * self.semantic
            + 0.16 * self.previous
            + 0.23 * (self.addressed and not self.incoming)
        )

    @property
    def supported(self) -> bool:
        return self.addressed or self.answer or self.shared >= 2 or self.semantic >= 0.48


@dataclass(frozen=True, slots=True)
class Result:
    kind: str = "unknown"
    source: str = "insufficient"
    targets: tuple[str, ...] = ()
    confidence: float = 0.0
    evidence: tuple[str, ...] = ()


def addresses_room(text: str) -> bool:
    return bool(_ROOM.search(text) or _SHIFT.search(text))


def speech_direction(
    node: ConversationNode, prior: list[ConversationNode], bot: str, names: tuple[str, ...],
) -> Result | None:
    """Clear textual changes of audience, after platform anchors and bot vocatives."""
    text = node.text.strip()
    if peer := called_peer(text, [node, *prior], node.user_id, bot, names):
        return Result("single", "peer_call", (peer,), 0.93)
    if addresses_room(text):
        return Result("room", "public")
    return None


@dataclass(slots=True)
class Plan:
    author: str
    mid: str
    stamp: float
    text: str
    bot: str
    rows: list[Line] = field(default_factory=list)
    picks: list[Pick] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    fixed: Result | None = None
    result: Result = field(default_factory=Result)
    top: list[Pick] = field(default_factory=list)
    rank: str = "skip"
    review: str = "skip"
    review_ids: tuple[str, ...] = ()
    limit: int = 0
    quoted: str = ""
    ongoing: bool = False
    reply_cue: bool = False
    check_llm: bool = True
    scope: str = ""
    local_check: Check | None = field(default=None, repr=False)
    topic_anchor: Anchor | None = field(default=None, repr=False)

    def freeze(self, kind: str, source: str, targets=(), confidence=0.0, evidence=()) -> Plan:
        self.fixed = self.result = Result(kind, source, tuple(targets), confidence, tuple(evidence))
        return self

    def diagnostics(self) -> dict[str, Any]:
        r = self.result
        return {
            "kind": r.kind,
            "source": r.source,
            "window": self.limit,
            "rerank": self.rank,
            "review": self.review,
            "evidence": list(r.evidence),
            "quoted_author": self.quoted,
            "shortlist": [{"user": p.line.uid, "ref": p.line.mid, "score": round(p.score, 3)} for p in self.top],
        }


def prepare(
    dag,
    node: ConversationNode,
    route: RoutingResult,
    *,
    bot: str,
    names: tuple[str, ...] = (),
    excluded: set[str] | None = None,
    check_llm: bool = True,
) -> Plan:
    """Snapshot evidence during the turn lock. No model or network work here."""
    text = node.text.strip()
    plan = Plan(node.user_id, node.msg_id, node.timestamp, text, bot, check_llm=check_llm, scope=dag.umo)
    if not node.user_id or node.is_bot or node.user_id == bot or not usable(node):
        return plan.freeze("unknown", "excluded")
    parent = dag.quoted(node) if node.reply_to_id else None
    plan.quoted = quote_author(node.metadata) or (parent.user_id if parent else "")
    if node.mentioned_users or node.metadata.get("at_all"):
        people = tuple(dict.fromkeys(u for u in node.mentioned_users if u and u.casefold() not in ALL))
        if not people:
            return plan.freeze("room", "at_all")
        kind = "multi" if len(people) > 1 else "self" if people == (node.user_id,) else "single"
        return plan.freeze(kind, "mention", people, 1.0)
    if plan.quoted:
        # When relaying somebody's words, keep the quoted speaker and the person called separate.
        if plan.quoted != bot and is_text(node):
            peer = called_peer(text, [node, *recent(dag, node, excluded or set())], node.user_id, bot, names)
            if peer and peer != plan.quoted:
                return plan.freeze("single", "quoted_to_peer", (peer,), 0.93)
        kind = "self" if plan.quoted == node.user_id else "single"
        return plan.freeze(kind, "quote", (plan.quoted,), 0.95, (parent.msg_id,) if parent and node.parent_ids else ())
    if node.reply_to_id:
        return plan.freeze("unknown", "missing_quote")
    if route.vocative_mention:
        return plan.freeze("single", "bot_call", (bot,), route.addressee_confidence)
    if not is_text(node):
        return plan.freeze("unknown", "mixed" if node.metadata.get("multi_speaker_ambient") else "media")
    prior = recent(dag, node, excluded or set())
    plan.limit = len(prior)
    if direction := speech_direction(node, prior, bot, names):
        plan.fixed = plan.result = direction
        return plan
    plan.ongoing = bool(route.ongoing_bot_thread and route.bot_is_addressee and bot)
    if ending(text) or _NOISE.fullmatch(text) or not re.search(r"[\w\u3400-\u9fff]", text):
        return (
            plan.freeze("single", "ongoing", (bot,), route.addressee_confidence)
            if plan.ongoing
            else plan.freeze("unknown", "noise")
        )
    plan.reply_cue = bool(_REPLY.search(text))
    last_out = ""
    boundary = False
    keys = text_keys(text)
    for distance, n in enumerate(prior, 1):
        if not n.user_id or not is_text(n):
            continue
        state = dag.threads.active(n.topic_id, node.timestamp)
        if state and state.closed:
            continue
        age = node.timestamp - n.timestamp
        targets = directed(dag, n)
        question = bool(_QUESTION.search(n.text) or (state and state.question == n.msg_id))
        line = Line(
            n.msg_id,
            n.user_id,
            n.text.strip()[:180],
            n.timestamp,
            age,
            distance,
            targets,
            n.is_bot or n.user_id == bot,
            question,
            n.topic_id,
        )
        if distance <= RECENT:
            plan.rows.append(line)
        if n.user_id == node.user_id:
            if not boundary and age <= ACTIVE:
                if _SHIFT.search(n.text) or ending(n.text) or n.reply_to_id and not targets:
                    boundary = True
                elif targets:
                    last_out = targets[0] if len(targets) == 1 else ""
                    boundary = True
            continue
        if (
            line.is_bot
            and not plan.ongoing
            or not line.text
            or ending(n.text)
            or _NOISE.fullmatch(line.text)
            or n.reply_to_id
            and not targets
            or targets
            and node.user_id not in targets
        ):
            continue
        shared = len(keys & text_keys(line.text))
        answer = question and answer_shape(line.text, text)
        direct = targets == (node.user_id,)
        explicit = bool(
            n.mentioned_users
            or n.reply_to_id
            or quote_author(n.metadata)
            or (n.metadata.get(EDGE) or {}).get("source") in {"peer_call", "quoted_to_peer"}
        )
        addressed = direct and explicit
        incoming = addressed and age <= ACTIVE and not (boundary and last_out != n.user_id)
        returning = last_out == n.user_id and age <= ACTIVE
        if distance > RECENT and not (addressed and (incoming or question) or shared >= 2 or answer):
            continue
        if boundary and not last_out:
            continue
        if boundary and last_out != n.user_id and not (shared >= 2 or answer):
            continue
        plan.picks.append(
            Pick(
                line,
                incoming,
                returning,
                answer,
                shared,
                previous=direct and not explicit and age <= ACTIVE,
                addressed=addressed,
            )
        )
    if _SELF.match(text) and any(row.uid == plan.author and row.age <= ACTIVE for row in plan.rows):
        return plan.freeze("self", "continuation")
    if not plan.picks:
        return (
            plan.freeze("single", "ongoing", (bot,), route.addressee_confidence)
            if plan.ongoing
            else plan.freeze("unknown", "no_candidate")
        )
    # A real ongoing bot exchange needs no extra model unless another speaker has clear evidence.
    if plan.ongoing and not any(
        not p.line.is_bot
        and (p.supported or (p.line.question and p.line.age <= ACTIVE and (plan.reply_cue or p.shared)))
        for p in plan.picks
    ):
        return plan.freeze("single", "ongoing", (bot,), route.addressee_confidence)
    return plan
