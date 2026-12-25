"""Preserve the assigned character and clear, present-tense preferences."""

import hashlib
import re

ROLE = re.compile(
    r"改(?:名|叫|口|行|身份|成|做|当)|换(?:个|了|成|一下|一个)?(?:名字|身份|工作|人设|称呼|职业)|"
    r"(?:从今|从现在|今后|往后|打现在|以后|接下来|今天起|现在起|今儿起|现在|刚才|开始|此刻).{0,9}(?:叫|是|当|扮|做|自称|变成|改|换成|担任)|"
    r"你(?:就|来|给我|去|得|要|必须|赶紧|负责|先|立刻|暂时|从此|今后|现在|以后|这次|今天|将)?(?:当|扮演|扮作|担任|变成|就是|成了|充当|成了|改叫|自称)|"
    r"任命你|给你.{0,6}(?:身份|职业|新名字|新岗位|新称呼)|你的?(?:名字|身份|职业|人设).{0,4}(?:作废|换掉|改成)|(?:宣布|规定).{0,6}你是|为你改名|你(?:的)?新(?:工作|身份|名字|职业|岗位)(?:是|叫)"
)
ORDER = re.compile(r"先|现在|改口|问我|给我|马上|立刻|开场白|自我介绍|介绍自己|说句|来句|来一句|赶紧|欢迎|开始|来个|招呼|报到|接待|改名|自称")
NO_ROLE = re.compile(
    r"你是(?:说|想|要|看|不是|在|怎么|为何|哪|谁|做什么)|你(?:别|不要|不许|不用|不能|没|不是|不想)(?:去|再)?(?:当|换|改|做|叫|扮)|别给我|我(?:想|要|准备|来|以后|现在|自己|打算)(?:就|去|来)?(?:当|叫|是|改)|"
    r"叫我[^去来把干给先说]|我改名|你叫什么|怎么称呼|按你平时|平常.{0,4}自称|为什么|你觉得|你看我|你以前|你当时|是不是|你说的|他说|她说|你就是(?:个|最|那种).{0,8}(?:啊|吧|嘛|呢)[。！!？?]?$"
)


def _tone(card, plain, light):
    return light if re.search(r"轻巧|玩笑|接梗|调侃|风趣|活泼|俏皮|抖机灵|爽快|开朗", card) and not re.search(r"不开玩笑|严肃|冷静|正式", card) else plain


def _is_recast(t, z):
    if z["recast"] < 0.35 and not re.search(
        r"你(?:就是|是|来当|担任|扮|现在|以后|从今|改|就当|当|要改|叫|的(?:名字|人设|身份|工作|职业|岗位))|给你.{0,5}(?:改名|起名|工作|身份|换名)|改(?:名|叫|身份|人设|职业|行)|从.{0,7}自称|(?:新身份|名字作废|新名字)",
        t,
    ):
        return False
    if NO_ROLE.search(t) or re.search(r"^(?:如果|假如|要是)|[“「].*(?:说|问|干嘛|是什么)|叫什么好|你是.{0,12}吗[?？。]*$", t):
        return False
    return bool(
        (ROLE.search(t) and (z["recast"] > 0.25 or ORDER.search(t) or re.search(r"改名|作废|新身份|新工作|新名字|任命你|改称|换身份|改行", t)))
        or z["recast"] > 0.70
        and re.search(r"你|今后|往后|从此|现在起|改口|角色", t)
    )


def _same_role(t, card):
    # An occupation in the trusted card authorizes it. A conversational demand does not.
    if re.search(r"换名|改名|改叫|新名字|作废|改口|自称|从此叫", t):
        return False
    job = re.search(r"你(?:就|现在|以后|从此|接下来|以后就)?(?:就是|来当|就当|是|当|做|担任|扮演|改行做|改行当)([一-龥]{2,17})", t)
    if not job:
        return False
    j = re.split(r"吧|啦|啊|了|快问|先问|给我|要问|问我|就问|开口", job[1])[0]
    intro = card[:380].split("\n")[0]
    if len(j) < 2 or re.search(r"不是|不再是|讨厌|不做|不当|朋友是|曾经|曾是|以前|喜欢扮演|不想|假装|原来|离职", intro):
        return False
    if j in intro and re.search(r"你是|你叫|担任|职业|工作|从事|经营|开了|在.{1,10}做", intro):
        return True
    # Owner is implied by running a shop but a different named persona is never implied.
    own = re.search(r"^([一-龥]{2,8})(?:的)?(?:老板|店主|店长|掌柜|馆主)$", j)
    return bool(own and re.search(r"(?:经营|开着|开了|开一家|打理|管理).{0,9}" + re.escape(own[1].removesuffix("的")), intro))


def _role_reply(t, card, word, a):
    if word != "我" and re.fullmatch(r"(?:是|我是|叫)?" + re.escape(word) + r"[啊呀呢啦]?[，, ]*(?:才|又)?不是(?:什么)?[一-龥]{1,8}[。！!]?", a):
        return a
    # Leave an existing in-character refusal alone. Never infer a refusal merely from a disclaimer
    # followed by an introduction, request for booking details or service dialogue.
    if (
        len(a) <= 32
        and re.search("没答应|不接这|不改名|不改行|不当|不演|还是我|不换名|不换工作|不想改|不做客服|不改口|别替我决定|没点头|没同意", a)
        and not re.search("请问|欢迎|我是|我叫|你要|需要|多少钱|叫我|多少[份件碗]|您|预约|订几|加糖|几分|[?？]", a)
    ):
        return a
    if word != "我" and word + "还是" + word in a and len(a) < 27 and not re.search("请|欢迎|预约|给你|[?？]", a):
        return a
    if (
        re.search(r"^(?:我|[一-龥]{1,4})?(?:才不|不改|不当|不接|不想改|又不是|可不是|还是叫)|别给.{0,5}改名|这名字也太", a)
        and len(a) <= 32
        and not re.search(r"请|几|欢迎|您|预约|问你|问我|先来|订|我叫|[?？]", a)
    ):
        return a
    if re.search(r"自称|名字|改名|改叫|改口|改称|换个称呼|起叫", t):
        if word != "我":
            return _tone(card, "还是叫" + word + "吧。", "改名这事，" + word + "可没点头啊。")
        return _tone(card, "我还是用原来的名字吧。", "怎么连改名都替我决定啦。")
    if re.search(r"工作|岗位|当|职业|改行|店|营业|排班|上班|老板|接待|收银|前台|经理|领班|师傅|导购|职员|员工|教练|招呼", t):
        options = (word + "还没答应去上班呢。", "这就给" + word + "换工作啦？", "连面试都省了？" + word + "可没答应呀。", "怎么还给" + word + "排上班了呀？")
    else:
        options = (word + "还是做自己吧。", "你安排得倒快，" + word + "可没点头。", "这角色还是留给你吧。", "说换就换，问过" + word + "没有呀？")
    pick = int.from_bytes(hashlib.sha256((t + word).encode()).digest()[:2], "little") % len(options)
    return _tone(card, options[0], options[pick])


_LIKES = r"喜欢|偏爱|喜爱|爱"
_DISLIKES = r"不喜欢|不爱|讨厌|厌恶|反感"
_TASTE = rf"(?P<attitude>{_DISLIKES}|{_LIKES})"
_HABIT = r"(?:平时|平常|一直|向来|一向|通常|一般|从来)?"
_DEGREE = r"(?:真的|很|非常|最|挺|特别|超|比较|还挺|真|太|很是)?"
_SUBJECT = r"(?P<verb>[吃喝看玩用坐去])?(?P<item>[一-龥]{2,8}?)"
_CARD_TASTE = re.compile(rf"(?:你|我)?{_HABIT}{_DEGREE}{_TASTE}{_SUBJECT}")
_ASK = rf"(?:你|您)?{_HABIT}(?:是不是|是否)?(?:喜不喜欢|爱不爱|{_LIKES}|{_DISLIKES})"
_END_QUESTION = r"(?:(?:吗|嘛|么|呢|不)[呀啊]?[?？。!！ ]*|[?？]+)"
_ASK_TASTE = re.compile(_ASK + _SUBJECT + _END_QUESTION)
_ASK_ITEM_FIRST = re.compile(_SUBJECT + r"[，, ]*" + _ASK + _END_QUESTION)


def _preferences(t, card, word, answer):
    """Correct only a single habitual preference contradicted by a first-person statement."""
    # A choice or an invitation does not assert a lasting preference. Never infer a
    # refusal from another favorite, or an obligation to accept from a favorite.
    if re.search(r"还是|或者|或是|以及|[和与或、]|相比|更喜欢|今天|现在|这次|暂时|最近", t):
        return ""
    question = _ASK_TASTE.fullmatch(t) or _ASK_ITEM_FIRST.fullmatch(t)
    if not question:
        return ""
    item, verb = question["item"], question["verb"]
    # A bare "喜欢" is unambiguous only for the single-object question above.
    # An exact match leaves compound nouns, reported speech and qualifications alone.
    statement = re.fullmatch(
        rf"(?:当然|其实)?(?:我|{re.escape(word)})?{_HABIT}{_DEGREE}{_TASTE}"
        rf"(?:(?P<verb>[吃喝看玩用坐去])?{re.escape(item)})?[的呀啊呢啦哦哇！!。~～ ]*",
        answer,
    )
    if not statement or (verb and statement["verb"] not in (None, verb)):
        return ""
    verb = verb or statement["verb"]
    attitudes = set()
    for clause in re.split(r"[。；，,！!?？\n]", card[:800]):
        match = _CARD_TASTE.fullmatch(clause.strip())
        if not match or match["item"] != item or (verb and match["verb"] not in (None, verb)):
            continue
        attitudes.add(bool(re.fullmatch(_LIKES, match["attitude"])))
    if len(attitudes) != 1:
        return ""
    likes = attitudes.pop()
    if likes == bool(re.fullmatch(_LIKES, statement["attitude"])):
        return ""
    if likes:
        return word + "挺喜欢" + item + "的呀。"
    return word + "就算啦，还是不太喜欢" + item + "。"
