"""Small, deterministic tool sets derived only from this turn's request."""

from __future__ import annotations

import re

# The host filters inactive tools too. Keep aliases for different AstrBot releases.
IMAGE_PROFILES = frozenset(
    {"wiki", "recall", "store", "weather", "steam", "search", "remind", "draw", "edit", "sticker", "stickers"}
)
RECALL = frozenset({"memory_recall", "query_group_social", "query_group_chronicle"})
KNOWLEDGE = frozenset({"astr_kb_search"})
_DOC = re.compile(r"知识库|群规|群(?:内|里|聊)?(?:的)?公告|入群|群文件|群须知|群制度|群手册|群守则|群通知|\bgroup\s+(?:rules|announcements?)\b", re.I)
_GROUP = re.compile(
    r"本群|我们(?:的)?群|咱们?(?:的)?群|这个群|群(?:里|内|聊|记忆|历史|消息|记录|友|员|史|梗|动态|纪要|日报|金句|精华|相册|主|管理)"
    r"|聊天记录|补课|事件线|谁.{0,10}(?:提到|提起|提及|叫|找|@|艾特|at)(?:过|了)?我|群.{0,8}(?:定了|决定|决议|约好)"
    r"|(?:查|搜|找).{0,10}记忆|(?:这|本|我们|咱们)个?群|(?:our|this)\s+group|group\s+(?:rules|history|memory|announcement)", re.I
)


def local_only(text: str, quote: str = "") -> bool:
    # Even a quoted topic can veto disclosure. It cannot grant a tool.
    raw = re.sub(r"[\s\u200b-\u200d]+", "", text or "") + "\n" + (quote or "")
    return bool(_DOC.search(raw) or _DOC.search(text or "") or _GROUP.search(raw) or _GROUP.search(text or ""))


def local_groups(clauses: list[str]) -> dict[str, set[str]]:
    groups = {}
    for part in clauses:
        if _NARRATIVE.search(part) or _DISCUSSION.search(part):
            continue
        if _DOC.search(part) and (_QUESTION.search(part) or re.search(r"规定|有哪些|写的|须知|^群规$|^群公告$|列出|检索|读一下|\b(?:find|check|show|read|what|search)\b", part, re.I)):
            groups["knowledge"] = set(KNOWLEDGE)
        elif _GROUP.search(part) and (_QUESTION.search(part) or re.search(r"补课|事件线|检索|回顾|总结", part)):
            groups["recall"] = set(RECALL)
    return groups


WORLD = frozenset({"get_dynamics_world_state", "query_horizons_topics"})
STEAM = frozenset(
    {
        "query_steam_playing",
        "steam_search_games",
        "steam_get_game_details",
        "steam_get_game_news",
        "steam_get_player_library",
        "steam_find_common_games",
    }
)
SEARCH = frozenset(
    {
        "web_search",
        "web_search_tavily",
        "web_search_bocha",
        "web_search_bing",
        "search_web",
        "astrbot_web_search",
        "web_search_serpapi",
        "web_search_brave",
        "web_search_firecrawl",
        "web_search_baidu",
        "web_search_exa",
        "web_search_anysearch",
        "web_search_deepseek",
        "news_search_serpapi",
        "image_search_serpapi",
        "finance_search_serpapi",
        "scholar_search_serpapi",
    }
)
REMINDER_CREATE = ("future_task", "create_future_task", "create_scheduled_task", "qts_schedule", "schedule")
REMINDER_MANAGE = ("future_task", "qts_manage_wake", "manage_wake")
REMIND = frozenset(REMINDER_CREATE)
_CANCEL_REMINDER = re.compile(
    r"(?:删除|取消|撤销|去掉|移除).{0,14}(?:提醒|闹钟|唤醒任务)|(?:提醒|闹钟|唤醒任务).{0,12}(?:删掉|取消掉)"
)
_LIST_REMINDER = re.compile(
    r"(?:列出|查询|查查|查看|看看|查下|查一下|还有哪些|有什么|有哪些|有几个).{0,10}(?:提醒|闹钟|唤醒任务)|(?:提醒|闹钟|唤醒任务)(?:列表|有哪些|有几个)"
)
_REMINDER_DISCUSSION = re.compile(
    r"(?:怎么|如何|为什么|能否教我|教我|哪里可以|我刚|我已经|有人|他|她|我去|我来).{0,8}(?:提醒|闹钟|取消|删除|设置)|(?:提醒|闹钟)(?:功能|教程|设置方法)|(?:取消|删除)了"
)
_VISUAL = frozenset({"visual_list_characters", "visual_list_templates"})

# Mask literals, quoted commands and pasted code *before* looking for actions. A title
# may still be used by a tool when requested outside the quote. Never parse the quote
# metadata, image caption, tool result or history as a fresh instruction.
_QUOTED = re.compile(
    r"```[\s\S]*?(?:```|$)|“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"
    r'‘[^’]*(?:’|$)|"[^"]*(?:"|$)|`[^`]*(?:`|$)|(?<!\w)\x27[^\x27]*\x27|(?m:^\s*>[^\n]*)'
)
_REPORTED = re.compile(
    r"(?:[他她]说|你说过|你刚才说|别人说|原话|转述|举例|比如说|发来一句|群里有人说|对方说|朋友说|[他她](?:叫|要|让|请)我|(?:朋友|同学|有人|别人)(?:叫|要|让|请)我|(?:图上|图里|图片|截图|按钮|屏幕|提示|消息|这里|上面).{0,5}(?:写|说|显示|印着|包含|提示))"
)
_META = re.compile(
    r"这(?:几?个字|个词|句话)(?:读|是|什么|怎样|怎么|指)|(?:如何|怎么)(?:翻译|读|说)|什么意思|翻译[:：]|解释一下.{0,8}含义"
)
_DENIAL = re.compile(
    r"(?<![分特识区告性类])别(?![人的])|(?<!要)不要|不用(?!联网(?:的|也能|也可以)|网络(?:的|也能)|花钱|付费|登录|注册)|无需|不许|不准|(?<!能)不能|(?<!可)不可以|不必|禁止|拒绝"
    r"|没(?:让|叫|请)|不是(?:让|叫|请)|不希望|不需要|不想|不允许|不打算|不应该|不要求|没必要|不执行|不再|请勿|切勿|不让"
    r"|勿(?=记|发|查|转|搜)|不(?=联网(?!的?(?:单机|游戏|应用|软件|app)|也能)|上网(?!的?(?:单机|游戏))|搜|查|记住|发给|转发|保存|提醒|画图|生成)"
)
_RETRACT = re.compile(r"^(?:算了|取消|停下|别了|不用了|不要了|当我没说|别(?:发|记|查|做|画)了|先等等)[啦吧啊了]*$")
_SPLIT = re.compile(
    r"[，,。！？!?；;\n]+|(?:但(?:是)?请|不过请|只需要|只要你|改为|改成请|然后请?|顺便|并且|再(?=帮我[查搜画记提醒]))"
)
_QUESTION = re.compile(
    r"查|搜|看[一下看]|找|帮我|请问|贵不贵|打折|多少钱|联机|推荐|谁|什么|多少|怎么|怎样|如何|哪|为啥|吗|么|嘛|呢|能否|有没有|几点|几时|[?？]"
)
_RECALL = re.compile(
    r"你还?记得|记不记得|还记得|查记忆|回忆一下|我(?:叫(?:什么|啥)|是谁)|(?:上次|以前|之前|昨天|上回|说过|约好|答应过).{0,12}(?:什么|啥|哪|还|谁|吗|呢|没)|群史|群梗|群里谁说过|查.{0,5}(?:群聊记录|小传|关系图|记忆)|我喜欢(?:什么|啥|谁)|我(?:上次|之前|昨天|以前|上回|前几天).{0,6}说过|(?:请|帮我)?查.{0,6}(?:约定|我说过|我上次|聊天记录)|你.{0,4}答应我|咱们.{0,4}约好"
)
_WORLD = re.compile(
    r"你.{0,6}(?:在干嘛|在做什么|在忙什么|在忙啥|在干啥|在哪|心情|日程|计划|那边天气|最近看|最近读|最近听|见闻)|你那.{0,3}天气|看看(?:你|小屋)|小屋.{0,4}(?:怎么样|有什么)|最近有什么收获"
)
_STEAM = re.compile(r"steam|蒸汽平台|谁在玩|共同游戏|游戏库|游玩时长|游戏时长|喜加一|史低|最近玩什么", re.I)
_WEATHER = re.compile(r"天气|气温|下雨|下雪|降雨|刮风|降温|几度")
_WEB = re.compile(r"联网|上网|网上(?:搜|查|找)|搜索引擎|搜[索一]?下|搜一搜|搜搜|查一?下|查查|帮我[查搜找]|查资料|搜图|搜网页|搜索")
_EXPLICIT_WEB = re.compile(r"联网|上网|网上(?:搜|查|找)|搜索引擎|搜网页|搜图")
_LOOKUP_ACTION = re.compile(r"查|搜|找|检索|核实|核对|了解|看看|告诉我")
_WEB_DISCUSSION = re.compile(
    r"(?:我|他|她).{0,5}在上网|联网了|上网了|没联网|上网课|联网游戏|联网(?:功能|能力)|怎么联网|联网搜索(?:功能|失效|失败)"
)
_CONTEXT_REFERENCE = re.compile(
    r"这个|那个|这些|那些|上面|前面|之前|上次|刚才|刚刚说|刚说|前文|上文|咱们聊|我们聊|^([它他她]|这事|那件事)"
)
_LOOKUP_FILLER = re.compile(
    r"请你?|麻烦你?|帮我|给我|替我|能不能|可以|能否|你能|你会|联网|上网|网上|搜索|搜一搜|搜|查|找|检索|核实|核对|了解|看看|告诉我|"
    r"一下子?|下|吧|吗|呢|呀|啊|再|接着|继续|\s"
)
_FRESH = re.compile(r"今天|今日|现在|当前|最新|最近|实时|刚刚|本周|本月|这两天|此刻|目前|昨晚")
_PUBLIC_DATA = re.compile(r"新闻|头条|热搜|快讯|资讯|行情|金价|黄金价格|油价|汇率|股价|大盘|财报|赛果|比分|票房|最新消息")
_ASK_DATA = re.compile(r"多少钱|多少|几[元块点比]|哪[些个]|什么|有啥|怎么样|如何|涨了没|跌了没|有哪些|有没|谁赢|说说|看看|播报|来点|来份|简报|[吗呢]$")
_NO_WEB = re.compile(
    r"(?:(?<!能)不能|(?<!可)不可以|不要|不用|不许|不准|不想|不必|不需要|不允许|别|禁止|拒绝|无需|请勿|切勿|勿).{0,8}"
    r"(?:(?:联网|上网)(?!的?(?:单机|游戏|应用|软件|app)|也能|也可以|就能)|搜索|外发|外传|上传|外部检索|发出去|在线查|去搜|去查)"
    r"|不(?:(?:联网|上网)(?!的?(?:单机|游戏|应用|软件|app)|也能|也可以|就能)|搜索|外发|外传|上传)|禁止外部查询|不要用网络|不查网页"
    r"|(?:别|不要|不用|无需|不必|禁止|不许|不准|勿)(?:再)?(?:搜|查)|仅限本地|(?:只|仅)(?:用|在|能用|能在)?(?:本地|本机|离线)|离线回答|不出本机"
    r"|(?:不要|禁止|不准|不许|不想|别)(?:再)?(?:把|将).{0,24}(?:发给|发到|传给|传到)"
)
_PRIVATE_DATA = re.compile(
    r"私聊|私信|小窗|悄悄话|个人隐私|聊天内容|聊天截图|家庭住址|手机号|电话号码|身份证|银行卡|验证码|口令|密钥|"
    r"(?:我的|查(?:询|一?下|查)?|登录|账号|支付|银行卡|Wi-?Fi)密码|密码\s*[:=是为]|"
    r"快递单号|订单号|运单号|我(?:的)?(?:快递|包裹|订单|行程|日历|通讯录|账号|账户|航班|车票)|"
    r"(?:bearer\s+|private\s+(?:chat|message))|(?:^|\D)1[3-9]\d{9}(?!\d)|"
    r"我的(?:api[_ -]?key|token|secret)(?![a-z])|api[_ -]?key(?![a-z])|"
    r"(?:access|refresh|auth|session|bearer|csrf|bot|user|id)[_ -]?token(?![a-z])|"
    r"(?:client|app|api|webhook|signing)[_ -]?secret(?![a-z])|"
    r"(?:api[_ -]?key|token|secret)[a-z0-9_-]*\s*[:=]|sk-[a-z0-9_-]{12,}", re.I,
)


def search_blocked(text: str, quote: str = "") -> bool:
    """A refusal applies to the entire turn, including a later freshness question."""
    for part in (text, quote):
        clean = re.sub(r"[\u200b-\u200f\ufeff]+", "", part or "")
        compact = re.sub(r"\s+", "", clean)
        if _NO_WEB.search(compact) or _PRIVATE_DATA.search(clean) or _PRIVATE_DATA.search(compact):
            return True
    return False


def fresh_lookup(clause: str) -> bool:
    """A public, time-sensitive question, never a date or a bare news reference alone."""
    return bool(_FRESH.search(clause) and _PUBLIC_DATA.search(clause) and _ASK_DATA.search(clause)
                and not re.search(r"听说|他说|她说|我(?:看|听|刷|说|问)|转述|新闻里|新闻说|能不能不", clause))


def _lookup_clause(clause: str, *, explicit: bool = False, image: bool = False) -> bool:
    if _WEB_DISCUSSION.search(clause) or _NARRATIVE.search(clause) or _DISCUSSION.search(clause):
        return False
    if not (_WEB.search(clause) and _LOOKUP_ACTION.search(clause)):
        return not explicit and fresh_lookup(clause)
    if explicit and not image:
        # A private search needs its own subject. A current image can itself supply one.
        subject = _LOOKUP_FILLER.sub("", clause)
        return bool(re.search(r"\w", subject) and not _CONTEXT_REFERENCE.search(subject))
    return True


def public_lookup(text: str, *, explicit: bool = False, image: bool = False) -> bool:
    """Private turns require a direct search request, never just a timely question."""
    return any(_lookup_clause(c, explicit=explicit, image=image) for c in request_clauses(text))


# Narrative statements (including a third party giving an order) never grant an action.
_NARRATIVE = re.compile(
    r"^(?:刚才|昨天|之前|今天|已经)?(?:我|他|她|别人|朋友|有人|大家)"
    r"(?:喜欢|能|昨天|以前|刚刚?|已经|刚才|想|要|会|打算|可以|还|也|在|正在|去|来|就|又|曾经|试着|准备)?"
    r"(?:记|写|转发|发|拍|画|改|提醒|查|搜|送|生成|做|帮|去附近|去外面|浇水|上网)"
    r"|^(?:我|他|她)(?:今天|昨天|之前|刚才|刚刚|打算|准备|正在|已经|想|会|去).{0,4}"
    r"(?:去附近|帮我|画|拍|浇水|送|转发|提醒|记住|搜|查)"
    r"|(?:我刚刚?|我已经|我准备|我打算|我来|我会|我想|我正|我去|我在|我昨天|我今天).{0,6}(?:取消|删除|设置|定个|定了).{0,8}(?:闹钟|提醒)|(?:提醒|问|告诉)过我|(?:记住|收到|画完|拍完|提醒|转发|发送|生成|发给)了"
)
_DISCUSSION = re.compile(
    r"(?:重新|生成|制作|更新|再做).{0,4}(?:群聊?日报|群聊总结|群金句|群聊报告)|记住了吗|怎么记住|能记住吗|有必要记住|如何记住|还记得提醒我|想让.{1,5}帮我|(?:他|她|朋友|别人)帮我"
    r"|(?:有没有|能否|能不能|是否|可以)不(?:要|再)?(?:帮我|帮忙|请)?(?:提醒|搜|查|发|画|记|转发|拍|生成|存入)"
    r"|(?:我|他|她|有人|朋友|大家).{0,6}(?:想学|学会|擅长|喜欢|讨论)(?:怎么|如何)?(?:画图|拍照|生图|修图|改图)"
    r"|(?:如何|怎么|为什么|能否教我|教我|学习|怎样|步骤|教程).{0,4}(?:记住|发送|画图|修图|生图|转发|发给|拍照|拍张照|浇水)"
    r"|(?:画图|修图|生图|转发|拍照|发图|发照片)(?:功能|教程|技巧|怎么|为什么|软件|太|时|吗|了|可以吗|模型)"
)
_STORE = re.compile(
    r"(?<!还)记住(?!了|吗|没|过)|记下(?:来)?|记一下|帮我记(?!得)(?:住|下(?:来)?|一下)?|别忘了(?!提醒|叫我|定闹钟)|存入(?:记忆|档案)|记录到(?:记忆|档案)|保存到记忆"
)
_SCHEDULE_START = re.compile(
    r"提醒我|叫我起床|(?:[零一二两三四五六七八九十百半\d]+(?:分钟|小时|秒|天|分)后|[零一二两三四五六七八九十百半\d]+点(?:半|[零一二两三四五六七八九十百半\d]+分)?)叫我|定(?:一?个|下)?(?:闹钟|提醒)|设置.{0,6}(?:闹钟|提醒)"
)
_ACTIONS = (
    ("store", _STORE, {"memory_store"}),
    ("remind", _SCHEDULE_START, REMIND),
    (
        "snapshot",
        re.compile(
            r"(?:拍|来|发|给我看)(?:一?[个张]|一?下|一?个)?(?:自拍|随手拍|照片|近照|生活照)|自拍一?[张个]|拍张照|拍个照|拍照给我"
        ),
        {"take_life_snapshot"},
    ),
    ("gift", re.compile(r"送你|给你带|给你一(?:个|份|杯|朵)|收下(?:这个|我的|这份)|送给你"), {"receive_gift_or_item"}),
    ("explore", re.compile(r"去(?:附近|外面|周边|逛逛)|(?:探索|逛逛|看看)附近"), {"explore_nearby_places"}),
    (
        "home",
        re.compile(
            r"浇(?:个|一?下)?水|(?:打理|布置|整理|收拾)(?:一下)?(?:你的?)?(?:书架|小屋|房间)|写(?:一篇|一下|个)?手账"
        ),
        {"manage_home_or_hobby"},
    ),
    (
        "recommend",
        re.compile(r"(?:推荐|安利).{0,8}(?:看|读|听|书|歌|剧|电影|动画|文章)|给我安利"),
        {"recommend_horizon_content"},
    ),
    (
        "draw",
        re.compile(
            r"画(?:图|一?[张只个幅]|出来|一下)|(?<!图)生图|文生图|生成(?:一张|个图|图片|头像)|draw (?:a|an|me)|generate image",
            re.I,
        ),
        _VISUAL | {"visual_generate_image"},
    ),
    (
        "edit",
        re.compile(
            r"改图|修图|重画|重绘|图生图|换个背景|换成.{0,6}(?:背景|风格)|帮我[改修].{0,5}图|[pP]图|edit image"
            r"|(?:把|将)(?:这张|这个|此|那张)?(?:图(?:片)?|照片|背景|头像|底色|它).{0,10}(?:改|换|做)成"
            r"|(?:换|做|改)成.{0,5}(?:头像|壁纸|表情包|插画|漫画|贴纸|证件照|动漫风|水彩风)",
            re.I,
        ),
        _VISUAL | {"visual_edit_image"},
    ),
    (
        "sticker",
        re.compile(r"(?:发|来|给我|回|整)(?:一?[个张]|点|一?下)?(?:同款|.{0,5}的)?(?:表情|贴纸)|斗图吗"),
        {"visual_search_stickers", "visual_send_sticker"},
    ),
    ("stickers", re.compile(r"(?:找|搜|查).{0,6}(?:表情|贴纸)"), {"visual_search_stickers"}),
    (
        "forward",
        re.compile(r"(?:请|帮我|给我|麻烦|代我|替我|^)(?:把.{1,25})?(?:转发给|发给|转告给|转发到|发送到)"),
        {"send_message_to_user"},
    ),
    (
        "daily_report",
        re.compile(
            r"(?:查|看|读|给我|调出|来一份|有没有|发一下).{0,12}(?:群聊?日报|群聊总结|群金句|群聊报告)|^(?:今日|昨日|今天|昨天)?群聊?日报$"
        ),
        {"group_daily_analysis_get_report"},
    ),
    ("characters", re.compile(r"查看角色档案|列出角色|有哪些角色档案"), {"visual_list_characters"}),
    ("templates", re.compile(r"列出模板|查看模板|有哪些绘图模板"), {"visual_list_templates"}),
    ("like", re.compile(r"^(?:请你?|帮我|给我|麻烦)?(?:赞我|点个赞|给我点赞)"), {"like_qq_profile"}),
)


def request_clauses(text: str) -> list[str]:
    """Return only sender-authored, affirmative clauses, without quoted material."""
    # Wake callbacks contain a previous task's note, never a new user instruction.
    if "[系统唤醒]" in (text or ""):
        return []
    parts: list[str] = []
    raw = _QUOTED.sub(" ", text or "")
    # Action payloads, e.g. "记住：提醒我这几个字", do not confer a second permission.
    raw = re.sub(
        r"((?:记住|记下|记录|提醒我|转发|发送|翻译|写着|原话|他说|她说|消息内容|图中文字|截图内容|例子|引用)[：:])[^\n]*",
        r"\1",
        raw,
    )
    # A reporting verb at a clause boundary still introduces somebody else's words.
    raw = re.sub(
        r"(?:[他她]|朋友|同学|别人|有人|对方|群友)(?:刚才)?(?:说|要求|提到)[，,：:]\s*[^。！？!?；;\n]*", " ", raw
    )
    for piece in _SPLIT.split(raw):
        clause = piece.strip().replace("[图片]", "").strip()
        if not clause:
            continue
        if _RETRACT.fullmatch(clause):
            parts.clear()
            continue
        if (
            _CANCEL_REMINDER.search(clause)
            and not _DENIAL.search(clause)
            and any(_SCHEDULE_START.search(p) for p in parts)
        ):
            # Withdrawing a same-turn draft never authorizes deleting a prior task.
            parts = [p for p in parts if not _SCHEDULE_START.search(p)]
            continue
        if _META.search(clause) or re.search(
            r"^(?:翻译|请翻译|解释下|解释一下|举个例子|假设|比如|假如|如果我说|如果有人说|比如我说)", clause
        ):
            continue
        # Words after a reminder describe the later task. They are not immediate actions.
        if (alarm := _SCHEDULE_START.search(clause)) and not (
            _CANCEL_REMINDER.search(clause)
            or _LIST_REMINDER.search(clause)
            or _REMINDER_DISCUSSION.search(clause)
            or _NARRATIVE.search(clause)
            or _REPORTED.search(clause)
            or _STORE.search(clause[: alarm.start()].replace("别忘了", ""))
        ):
            if re.search(r"(?:不必了|算了|别提醒了|不用了|取消了?|不用提醒了)[吧啦啊]*$", clause[alarm.end() :]):
                continue
            clause = clause[: alarm.end()]
        # Store the fact itself, even for a negative preference or an activity.
        if (store := _STORE.search(clause)) and re.match(
            r"(?:我|我们|我的|本人|他|她)(?:以后|平时|现在|最近|一直|从来|真的)?(?:不|没|喜欢|讨厌|爱|想|习惯|过敏|在|会|要|买|定|过去|昨天|明天|今天)",
            clause[store.end() :],
        ):
            clause = clause[: store.end()]
        if _DENIAL.search(clause.replace("别忘了", "记住")):
            # A later correction cancels an earlier request in the same burst.
            denied = [pattern for _, pattern, _ in _ACTIONS if pattern.search(clause)]
            if _CANCEL_REMINDER.search(clause) or _LIST_REMINDER.search(clause):
                denied.extend([_CANCEL_REMINDER, _LIST_REMINDER])
            if re.search(r"别记|不记|不要记", clause):
                denied.append(_STORE)
            if re.search(r"(?:别|不要|不用|禁止|无需)(?:再)?(?:提醒|设闹钟|定闹钟)", clause):
                denied.append(re.compile(r"提醒|闹钟|叫我起床"))
            if re.search(r"(?:别|不要|不用|禁止|无需)(?:再)?(?:画|生图|发图|改图|修图|重绘)", clause):
                denied.append(re.compile(r"画|图|生成|重绘"))
            if re.search(r"(?:别|不要|不用|禁止|无需)(?:再)?(?:发|转|送|拍)", clause):
                denied.append(re.compile(r"(?:转发|发给|发送|转告|发.{0,6}(?:表情|贴纸|照片|自拍)|拍照|拍张照)"))
            if _WEB.search(clause) or re.search(r"别查|别搜|不查|不搜", clause):
                denied.append(_WEB)
            if denied:
                parts = [part for part in parts if not any(rule.search(part) for rule in denied)]
            continue
        if reported := _REPORTED.search(clause):
            clause = clause[: reported.start()].strip()
        if clause:
            parts.append(clause)
    return parts


def request_groups(clauses: list[str], *, wiki: bool) -> dict[str, set[str]]:
    """Resolve a union of capabilities, never the entire host registry."""
    groups: dict[str, set[str]] = {}
    for clause in clauses:
        local: dict[str, set[str]] = {}
        if _RECALL.search(clause):
            local["recall"] = set(RECALL)
        if _WORLD.search(clause):
            local["world"] = set(WORLD)
        if _STEAM.search(clause) and (
            _QUESTION.search(clause) or re.fullmatch(r"steam|共同游戏|游戏库|史低", clause, re.I)
        ):
            local["steam"] = set(STEAM)
        if (
            _WEATHER.search(clause)
            and "world" not in local
            and (_QUESTION.search(clause) or re.fullmatch(r".{0,8}(?:天气|气温|天气预报)", clause))
        ):
            local["weather"] = {"query_weather"}
        if _NARRATIVE.search(clause) and not re.search(r"(?:请你|麻烦你|你能|帮我查|帮我搜|你可以)", clause):
            # A deliberate first-person gift or a question may still need its own read-only context.
            if re.match(r"^我(?:给你带|送给?你)", clause):
                local["gift"] = {"receive_gift_or_item"}
            groups.update(local)
            continue
        if not _DISCUSSION.search(clause):
            for kind, pattern, names in _ACTIONS:
                if pattern.search(clause):
                    local[kind] = set(names)
            if _REMINDER_DISCUSSION.search(clause):
                local.pop("remind", None)
            elif _CANCEL_REMINDER.search(clause) or _LIST_REMINDER.search(clause):
                local.pop("remind", None)
                kind = "cancel_reminder" if _CANCEL_REMINDER.search(clause) else "list_reminder"
                local[kind] = set(REMINDER_MANAGE)
        if _lookup_clause(clause) and ((_EXPLICIT_WEB.search(clause) and _QUESTION.search(clause)) or (not local and not wiki)):
            local["search"] = set(SEARCH)
        groups.update(local)
    if "cancel_reminder" in groups:
        groups.pop("list_reminder", None)
    if local_only("，".join(clauses)):
        if "daily_report" in groups:
            return {"daily_report": groups["daily_report"]}
        return local_groups(clauses) or {key: values for key, values in groups.items()
                                         if key in {"recall", "store", "remind", "list_reminder", "cancel_reminder"}}
    return groups
