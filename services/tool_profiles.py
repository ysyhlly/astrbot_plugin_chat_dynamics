"""Deterministic tool router (lean / wiki / full) and 3-tier context budget selector (prefix-cache safe)."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Literal

from ..sdk import get_hub
from ..sdk.games import DEFAULT_CATALOG, GameCatalog
from ..sdk.games import key as game_key
from ..sdk.project_progress import progress_question
from .tool_discovery import possible_request
from .tool_requests import local_only, request_clauses, request_groups, search_blocked
from .turn_input import named_person_question

ToolProfile = Literal["lean", "wiki", "full"]
ContextTier = Literal["minimal", "standard", "full"]

# Read-only Game Wiki tools kept available on the cheap `wiki` profile.
WIKI_TOOL_NAMES: frozenset[str] = frozenset({"wiki_search", "wiki_get_page", "wiki_list_sources"})

# High-precision game names/aliases of the built-in Game Wiki games.
_GAME_ALIAS_SRC = (
    r"吉星派对|星引擎|astral\s*party"
    r"|(?:逃离)?鸭科夫|(?:逃離)?鴨科夫|(?<![a-z0-9])(?:escape[ _]*from[ _]*)?duckov(?![a-z0-9])"
    r"|三角洲行动|三角洲|烽火地带|全面战场|鼠鼠|delta\s*force"
    r"|无畏契约|瓦罗兰特|瓦学弟|valorant|vct"
    r"|(?<![a-z0-9])(?:cs2|csgo|cs:go)(?![a-z0-9])|反恐精英|counter[-\s]?strike"
    r"|我的世界(?!观)|minecraft|麦块"
    r"|明日方舟|方舟|舟游|arknights|prts|终末地|endfield|zmd"
    r"|杀戮尖塔|尖塔|爬塔|slay\s*the\s*spire|(?<![a-z0-9])sts2?(?![a-z0-9])"
    r"|泰拉瑞亚|泰拉|terraria"
)

# Generic game vocabulary: lower precision, so it only routes to the cheap `wiki` profile
# and never forces the full context tier.
_WIKI_WORD_SRC = r"wiki|百科|图鉴|攻略|词条|配装|出装|技能数值"
_GAME_TERM_SRC = (
    r"武器|干员|特工|卡池|抽卡|配队|阵容|技能|关卡|装备|道具|遗物|卡牌|怪物|萌新|开荒|暴击|掉落|削弱"
    r"|每日密码|今日密码|密码房|(?:怎么|如何|在哪)合成|合成(?:表|配方)|伤害(?:怎么|如何|倍率|计算)"
    r"|(?:武器|角色|装备|技能|新卡|新版本).{0,6}(?:强不强|强吗|毕业|值得抽|值得练|削弱|加强)"
    r"|副本|通关|满级|精二|突破材料|升级材料|毕业装|毕业套|毕业面板|毕业词条|毕业武器"
    r"|游戏.{0,8}(?:机制|玩法|怎么玩|如何玩|加点|转职|职业|解锁|组队|好友系统|新手教程|升级|任务|活动|剧情|天赋|生活技能)"
    r"|(?:材料|装备|道具|成就|任务|活动|地图|皮肤|角色).{0,8}(?:刷|打(?!印|包|开)|肝|掉|解锁|获得|获取|合成|兑换|触发|接取|攻略|强度|伤害)"
    r"|(?:刷|肝|合成|解锁|开图|兑换|抽|获取|获得|掉).{0,6}(?:材料|皮肤|角色|成就|地图)"
    r"|(?:角色|技能|装备|武器|攻击|暴击|物理|魔法).{0,5}(?:伤害|强度|数值|手感|加强)"
)
_NON_GAME_TOPIC = re.compile(
    r"申请|申报|报销|办证|打印|毕业(?:照|证|论文|典礼|答辩|设计|季)|表格|文档|文件|驱动|系统更新|更新系统|软件|简历"
    r"|旅游|旅行|出行|办事|报考|口岸|海关|签证|(?:办公|日常|求职|面试|工作)技能|写论文"
)

# “我的世界” can be a personal expression. Keep literal titles and game-specific continuations.
_PERSONAL_WORLD = re.compile(
    r"(?:就是|是|成了)我的世界(?=[啊呀吗呢！!，,。？?\s]*$)"
    r"|我的世界(?:里|中)?(?:只有|只剩下?|全是|没有)(?:你|他|她|孤独|工作|加班|音乐)(?=[了啊呀吗呢！!，,。？?\s]*$)"
    r"|我的世界因你"
)

_GAME_ALIAS_RE = re.compile(rf"(?:{_GAME_ALIAS_SRC})", re.IGNORECASE)
_WIKI_WORD_RE = re.compile(rf"(?:{_WIKI_WORD_SRC})", re.IGNORECASE)
_GAME_VOCABULARY_RE = re.compile(rf"(?:{_WIKI_WORD_SRC}|{_GAME_TERM_SRC})", re.IGNORECASE)


@lru_cache(maxsize=1)
def _custom_alias_pattern(catalog: GameCatalog) -> re.Pattern[str] | None:
    """The Wiki publishes a new catalog on every change, including removal."""
    fragments = []
    for alias in catalog.by_name.keys() - DEFAULT_CATALOG.by_name.keys():
        # Short and numeric aliases are too ambiguous in free text. /wiki still accepts them.
        if len(alias) < 2 or not any(char.isalpha() for char in alias):
            continue
        fragment = re.escape(alias)
        if alias.isascii():
            fragment = rf"(?<![a-z0-9]){fragment}(?![a-z0-9])"
        fragments.append(fragment)
    return re.compile("|".join(fragments)) if fragments else None


def _has_game_alias(text: str) -> bool:
    if _GAME_ALIAS_RE.search(text):
        return True
    pattern = _custom_alias_pattern(get_hub().game_catalog)
    return bool(pattern and not _NON_GAME_TOPIC.search(text) and pattern.search(game_key(text)))


# Legacy broad signals affect context depth only. They never grant capabilities.
_OTHER_TOOL_INTENT_RE = re.compile(
    r"(?:"
    # Image generation / editing
    r"画图|生图|画一张|画个|画只|画幅|改图|修图|p图|重画|重绘|图生图|文生图|切图|出图|画出来|画一下|换个背景|换成"
    r"|generate\s+image|edit\s+image|draw\s+(?:a|an|me)"
    # Sticker search / send
    r"|表情包|找表情|发个表情|发张表情|贴纸|斗图|sticker"
    # Steam monitor
    r"|steam|在玩|玩什么|玩啥|联机|游戏库|游玩时长|共同游戏|史低|打折|喜加一"
    # Memory / chronicle / social graph
    r"|记住|记一下|帮我记|别忘了|查记忆|记忆|群史|史记|关系图|小传|群梗|还记得|之前说过|以前说过|上次说|回忆"
    # World / cabin / snapshot / gift / weather / horizons
    r"|拍照|随手拍|自拍|拍一张|照片|送礼|送你|给你带|礼物|投递|天气|见闻|逛逛|附近|小屋|浇水|书架|手账|日程|安利|推荐看"
    r"|发语音|发条语音|语音|唱首歌|点歌|放首歌|听歌|提醒我|定个闹钟|帮我找|帮我查|帮我看|查下|搜下"
    # Generic search intent (may need web search or memory tools, not just the wiki)
    r"|查一下|搜一下|查查"
    r")",
    re.IGNORECASE,
)

_IMAGE_INSPECT_INTENT_RE = re.compile(
    r"(?:刚才那张|上面那张|前面那张|上一张|那张图|哪张图|发的那张|看下图|看看图|看图|识图|图里|图片里|画的啥|画的是啥|啥图|什么图|这图|这张图)",
    re.IGNORECASE,
)

def has_image_inspect_intent(trigger_text: str, reply_text: str = "") -> bool:
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    return bool(combined and _IMAGE_INSPECT_INTENT_RE.search(combined))

_ACK_SHORT_MAX_CHARS = 16
_CASUAL_BANTER_MAX_CHARS = 120


_PERSONAL_RECALL = re.compile(
    r"我是谁|我叫什么|我喜欢|我说过|答应.{0,4}我|我.{0,8}(?:上次|之前|昨天|上回|前几天|上周)"
    r"|(?:上次|之前|昨天|上回|前几天|上周).{0,12}(?:我|你|约好|说的|答应)|还记得我"
)


def has_tool_intent(trigger_text: str, reply_text: str = "") -> bool:
    """Return True when trigger or quoted text signals likely tool usage."""
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    if not combined:
        return False
    if re.fullmatch(r"(?:哈+|呵+|笑死了?|收到|嗯+|好[的吧啊]?|[!！。 ])+", trigger_text.strip()):
        return False
    # Generic game vocabulary deliberately stays out: it must not force the full context tier.
    return bool(_OTHER_TOOL_INTENT_RE.search(combined) or _has_game_alias(_PERSONAL_WORLD.sub("", combined))
                or _WIKI_WORD_RE.search(combined))


def has_wiki_intent(trigger_text: str, reply_text: str = "") -> bool:
    """Return True when the turn looks like a Game Wiki question (game name or game vocabulary)."""
    trigger_text = _PERSONAL_WORLD.sub("", trigger_text or "")
    reply_text = _PERSONAL_WORLD.sub("", reply_text or "")
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    if not combined:
        return False
    if re.fullmatch(r"(?:哈+|呵+|笑死了?|收到|嗯+|好[的吧啊]?|[!！。 ])+", trigger_text.strip()):
        return False
    if _has_game_alias(trigger_text):
        return bool(_GAME_QUERY.search(trigger_text) or _WIKI_WORD_RE.search(trigger_text))
    if _NON_GAME_TOPIC.search(trigger_text):
        return False
    return bool(_GAME_VOCABULARY_RE.search(trigger_text) or (
        not _NON_GAME_TOPIC.search(reply_text) and (_GAME_VOCABULARY_RE.search(reply_text) or _has_game_alias(reply_text))
    ))


def has_other_tool_intent(trigger_text: str, reply_text: str = "") -> bool:
    """Return True when the turn may need a non-wiki extension tool (image, sticker, steam, memory, world...)."""
    combined = f"{trigger_text or ''}\n{reply_text or ''}".strip()
    if not combined:
        return False
    if re.fullmatch(r"(?:哈+|呵+|笑死了?|收到|嗯+|好[的吧啊]?|[!！。 ])+", trigger_text.strip()):
        return False
    return bool(_OTHER_TOOL_INTENT_RE.search(combined))


def has_unattached_recent_images(ctx_extra: dict[str, Any] | None) -> bool:
    """Return True when `_image_context` exposes unattached image handles (`available_by_msg`)."""
    if not isinstance(ctx_extra, dict):
        return False
    img_ctx = ctx_extra.get("_image_context")
    if not isinstance(img_ctx, dict):
        return False
    avail = img_ctx.get("available_by_msg")
    return isinstance(avail, dict) and any(bool(v) for v in avail.values())


_GAME_FOLLOW_UP = re.compile(r"怎么|如何|哪|谁|多少|还有吗|呢[？?]?$|啥|什么|攻略|图鉴|帮我查|查询|详细说|接着讲|能否|几个|几级|有没有|什么时候|几时|能不能|厉害吗|有吗|强吗|咋|可以吗|求教|求助|介绍下|怎么走|了吗|了没|几号|值得吗")


_GAME_QUERY = re.compile(
    r"[?？]|怎么|如何|什么|多少|何时|在哪|哪里|哪个|哪些|谁|几[级号点]|什么时候|什么时间|啥|有吗|吗[呀啊]?$|"
    r"机制|数值|红石电路|材料|攻略|教程|图鉴|打法|配装|合成表|掉落|倍率|属性|强度|解锁|指南|多舒服|"
    r"查[下看一查询]?|搜[下索一]?|介绍|求教|求助|值得|推荐.{0,8}(?:武器|干员|配队|卡组)|怎么走|怎么玩"
)


def requested_profiles(text: str, quote: str = "") -> dict[str, set[str]]:
    """The quote can establish a read-only game topic, never grant an action."""
    clauses = request_clauses(text)
    clean = _PERSONAL_WORLD.sub("", "，".join(clauses))
    wiki = bool(clean and (
        (_has_game_alias(clean) and _GAME_QUERY.search(clean) and not _NON_GAME_TOPIC.search(clean))
        or (_WIKI_WORD_RE.search(clean) and not _NON_GAME_TOPIC.search(clean))
        or ((_GAME_FOLLOW_UP.search(clean) or "机制" in clean) and has_wiki_intent(clean, quote))
        or (re.search(r"[？?]", text) and not _NON_GAME_TOPIC.search(clean)
            and (_has_game_alias(clean) or has_wiki_intent(clean)))
    ))
    groups = request_groups(clauses, wiki=wiki)
    if "search" in groups and search_blocked(text, quote):
        del groups["search"]
    if local_only(text, quote):
        return {key: values for key, values in groups.items() if key in {
            "knowledge", "daily_report", "recall", "store", "remind", "list_reminder", "cancel_reminder"
        }}
    if wiki:
        groups["wiki"] = set(WIKI_TOOL_NAMES)
    return groups


def select_tool_profile(
    *,
    action: str,
    state: str,
    length: str,
    is_private: bool,
    multi_speaker_ambient: bool = False,
    trigger_text: str = "",
    reply_text: str = "",
    has_unattached_images: bool = False,
    has_current_images: bool = False,
    tiered_enabled: bool = True,
) -> ToolProfile:
    """Select a coarse route. Detail, mood and length never grant tools.

    `full` means resolve named capabilities at the adapter boundary.
    """
    if not tiered_enabled and not (multi_speaker_ambient and not is_private):
        return "full"
    groups = requested_profiles(trigger_text, reply_text)
    inspect = has_current_images or (has_unattached_images and has_image_inspect_intent(trigger_text))
    if multi_speaker_ambient and not is_private:
        return "full" if inspect else ("wiki" if "wiki" in groups else "lean")
    if (action or "").strip().lower() == "close":
        return "wiki" if "wiki" in groups else "lean"
    if inspect or groups.keys() - {"wiki"} or possible_request(trigger_text):
        return "full"
    return "wiki" if "wiki" in groups else "lean"


def select_context_tier(
    *,
    action: str,
    state: str,
    length: str,
    is_private: bool,
    trigger_text: str = "",
    reply_text: str = "",
    tiered_enabled: bool = True,
) -> ContextTier:
    """Select context injection tier (`minimal` | `standard` | `full`) for `ReplyContext.extra['context_tier']`."""
    if not tiered_enabled:
        return "full"
    if is_private:
        return "full"
    act = (action or "").strip().lower()
    st = (state or "").strip().lower()
    ln = (length or "").strip().lower()
    clean = (trigger_text or "").strip()

    if act == "close":
        return "minimal"
    # Decide once from the request for prefetch and final render alike. A
    # targeted lookup still gets the same focused explanation and tools.
    groups = requested_profiles(clean, reply_text)
    if groups and groups.keys() <= {"wiki", "weather", "steam"}:
        if groups.keys() != {"wiki"} or has_tool_intent(clean, reply_text):
            return "standard"
    if st == "focused" or ln == "detailed" or act == "clarify":
        return "full"
    if groups.keys() & {"world", "snapshot", "gift", "home", "explore", "recommend", "store", "search"}:
        return "full"
    if groups.get("recall"):
        return "full" if has_tool_intent(clean) else "standard"
    if groups and groups.keys() != {"wiki"}:
        return "standard"
    if named_person_question(clean) or progress_question(clean) or _PERSONAL_RECALL.search(clean) or (act == "acknowledge" and re.search("[?？]", clean)):
        return "standard"
    if (
        act == "acknowledge"
        and len(clean) <= _ACK_SHORT_MAX_CHARS
        and "?" not in clean
        and "？" not in clean
    ):
        return "minimal"
    # Relaxed casual banter: force the leanest tier so short group chatter doesn't
    # drag in the full memory/world context (primary hallucination source).
    if st in {"casual", "playful"} and len(clean) <= _CASUAL_BANTER_MAX_CHARS:
        return "minimal"
    return "standard"


def predict_prefetch_tier(
    *,
    is_private: bool,
    is_direct: bool,
    trigger_text: str = "",
    reply_text: str = "",
    tiered_enabled: bool = True,
) -> ContextTier:
    """Predict likely `context_tier` before decider runs so speculative prefetch hits cleanly.

    Predict cheap banter without constructing discarded memory and world blocks.
    """
    if not tiered_enabled or is_private:
        return "full"
    return select_context_tier(action="reply", state="casual", length="normal", is_private=False,
                               trigger_text=trigger_text, reply_text=reply_text)


def resolve_history_limit(configured_limit: int, context_tier: str) -> int:
    """Cap reply history message count according to `context_tier`."""
    base = max(1, int(configured_limit))
    tier = (context_tier or "full").strip().lower()
    if tier == "minimal":
        return min(base, 8)
    if tier == "standard":
        return min(base, 16)
    return base
