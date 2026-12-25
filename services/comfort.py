"""Short, context-sensitive comfort for single-speaker group turns."""
from __future__ import annotations

import re
import time
from hashlib import sha256

from . import group_interaction as gi

REFUSE = re.compile(r"(?:别|不要|不用|不想|不爱|不喜欢|不许|不准|拒绝|不需要|不可以).{0,6}(?:抱|摸|贴贴|碰我|安慰|哄我|搂|靠近)|离我远点|别过来")
INVITE = re.compile(r"(?:求个?|想要|能不能|可以|要个?|来个?|给个?|给我|想被|想|快|请|安安)?(?:抱抱(?:我)?|抱我(?:一下)?|摸摸头|摸摸我|贴贴|哄哄我|安慰我(?:一下)?|让我靠靠|让我抱抱|借个肩膀|求抱|求摸头)(?:好不好|可以吗|一下|嘛|呀|啊|吧|呜|啦|吗|[~～!！?？。 ])*$")
PERSONAL = re.compile(r"心情不好|失落|委屈|难受|难过|伤心|不开心|心好累|累死了|好累|累坏了|想哭|呜呜|心碎|考砸|没考好|挂科了|白忙|白画|白写|崩溃|找不回来了")
THIRD = re.compile(r"(?:她|他们|她们|他|朋友|同事|同学|室友|队友|对象|妹妹|弟弟|姐姐|哥哥|别人|群友|角色|主角).{0,8}(?:说|要|难过|哭|累|抱|摸|输|掉段|不开心|委屈)|[「“『\"]|(?:帮我|怎么|如何)(?:安慰|哄)|(?:不|没|并不|没有)(?:再|那么|很|太)?(?:累|难受|难过|伤心|想哭|委屈)|(?:抱抱|摸摸)(?:他|她|你|猫|狗)")
TOUCH = re.compile(r"抱|搂|怀里|怀中|摸|揉|贴贴|靠过来|靠着|肩膀|拍背|拍拍|牵手|亲亲|蹭蹭")
ADVICE = re.compile(r"你应该|你可以|试试|建议|记得|不如|下次|不妨|要不要|怎么办|还打|继续吗|怎么了|别急|先去|再来一把|缓一缓|缓会|哈哈|笑死|活该|别哭|想开点|没什么大不了|好好歇|惨|太菜|真笨|可怜虫|你太|破防|别打了|再开|睡一觉|早点睡")
FAMILIES = {
    "close": r"怀里|怀中|搂|靠过来|靠着|肩膀|借你靠",
    "hug": r"抱",
    "pat": r"摸|揉|拍拍|拍背",
    "company": r"陪|在呢|在这|听着|坐会|陪着|在的|吾辈在",
    "care": r"心疼|辛苦|不容易|替你|好苦|舍不得",
}
RULES = {
    "close": ("熟悉且对方欢迎亲近，温柔地让对方靠一会儿，可用角色自称。", ("来吾辈怀里", "来，靠一会儿")),
    "hug": ("给一个简短的文字拥抱。", ("抱抱你", "给你个抱抱", "抱一下")),
    "pat": ("像熟人轻轻摸摸头，口语短句，不写动作括号。", ("摸摸头", "给你摸摸头", "摸摸")),
    "company": ("只表达在场或愿意听，不写身体接触。", ("在呢", "吾辈陪你", "嗯，听着呢")),
    "care": ("心疼对方的处境，轻声一句，不写身体接触。", ("辛苦啦", "心疼一下", "真不容易")),
    "echo": ("就眼前这件事轻轻感叹一下，不评判，不写身体接触。", ("唉……", "哎呀", "啊这……")),
}


def family(text):
    return next((k for k, pattern in FAMILIES.items() if re.search(pattern, text)), "echo")


def fingerprint(text):
    return sha256(re.sub(r"[\W_]+", "", text).encode()).hexdigest()[:16]


def invitation(text):
    return bool(INVITE.search(text) and not REFUSE.search(text) and not THIRD.search(text))


def eligible(text):
    return bool(PERSONAL.search(text) or gi.LOSS.search(text) or INVITE.search(text) or REFUSE.search(text))


def prepare(ctx, state, who, *, direct, ongoing, multi, now=None):
    """Plan after memory middleware so only the actual speaker's history counts."""
    text = ctx.trigger_text.strip()
    mode = ctx.extra.get("expression_mode")
    if (not who or multi or not ctx.group_id or ctx.extra.get("is_private") or
            mode not in {"brief","casual","reaction","light","listen","answer","support","banter"} or
            not eligible(text) or THIRD.search(text) or gi.SERIOUS.search(text) or gi.STOP.search(text)):
        return
    if REFUSE.search(text):
        if gi.ASK.search(text) or re.search(r"建议|想听|求助|告诉我",text):
            ctx.add_block("interaction_boundary", "尊重对方的拒绝，不做亲昵动作，只回应实际请求。")
            return
        ctx.extra["comfort_kind"] = "decline"
        return
    asked = invitation(text) and (direct or ongoing)
    if not asked and (
        re.search(r"输入|输出|传输|运输|输液|输血|输送|不服输|认输|不想输|玩笑而已|说着玩", text)
        or gi.ASK.search(text) or gi.VENT.search(text)
        or re.search(r"[?？]|为什么|怎么办|怎么|咋办|求助|吗$|咋整|有没有|推荐|教我|帮我|能不能", text)
    ):
        return
    if not asked and (not PERSONAL.search(text) and not gi.LOSS.search(text)):
        return
    now = time.time() if now is None else now
    member = state.get("members", {}).get(who, {})
    history = ctx.extra.get("comfort_history", {})
    quiet = bool(member.get("quiet"))
    forbidden = who in state.get("comfort_optout", {}) or history.get("declined")
    familiar = (history.get("direct_count",0) >= 4 or
                (len(member.get("habits", [])) >= 4 and 0 <= now-member.get("time",0) < 30*86400))
    familiar = familiar and not history.get("distant")
    warm = bool(history.get("invites",0) >= 2 and familiar)
    ambient = not (direct or ongoing)
    recent = state.get("recent", [])[-12:]
    used = [r.get("comfort") for r in recent[-6:] if r.get("comfort")]
    personal = state.get("comfort_turns", {}).get(who, [])
    last = [v[0] for v in personal if 0 <= now-v[1] < 86400][-2:]
    kinds = ["company","care","echo"] if not gi.LOSS.search(text) else ["echo","company","care"]
    if re.search(r"辛苦|累|一晚上|一整天|白忙|白画", text):
        kinds = ["care","company","echo"]
    if asked or (familiar and not forbidden and not quiet and (not ambient or warm)):
        if asked and "摸" in text:
            kinds = ["pat"]
        elif asked and "抱" in text:
            kinds = ["hug"]
        elif warm and not ambient and not forbidden and not quiet and not gi.LOSS.search(text):
            kinds = ["close","hug","pat",*kinds]
        elif asked or (not quiet and not forbidden):
            kinds = (["pat","hug"] if gi.LOSS.search(text) or "累" in text else ["hug","pat"]) + kinds
    if not asked and any(k in ("close","hug","pat") for k in last[-1:] + used[-1:]):
        kinds = [k for k in kinds if k not in ("close","hug","pat")]
    kind = min(kinds, key=lambda k: 4*last.count(k)+used.count(k))
    ctx.extra.update(comfort_kind=kind, comfort_recent=[r.get("wording") for r in recent])
    ctx.extra["expression_mode"] = "comfort"
    ctx.system_blocks[:] = [b for b in ctx.system_blocks if not b.startswith("[visual_stickers]\n")]
    for i, block in enumerate(ctx.system_blocks):
        if block.startswith("[dynamics_goal]\n"):
            ctx.system_blocks[i] = "[dynamics_goal]\n" + instruction(kind) + (" 没有合适的话可以只输出[SKIP]。" if ambient else "")


def instruction(kind):
    return "本轮只安慰一句，2～10字，像群里随口说的。" + RULES[kind][0] + "不分析、不劝、不追问、不演动作，不补编细节。"


def finish(ctx, text):
    kind = ctx.extra.get("comfort_kind")
    if not kind or not text or text.strip().upper() == "[SKIP]":
        return text
    if kind == "decline":
        return text.strip() if re.fullmatch(r"(?:好|行|嗯|知道了|好啦|好的|明白了)[。～~]?",text.strip()) else "好"
    recent = ctx.extra["comfort_recent"]
    clean = text.strip()
    ok = (len(clean)<=12 and not re.search(r"[\n?？()（）*【\[]",clean) and
          not ADVICE.search(clean) and fingerprint(clean) not in recent)
    if kind in ("pat","hug","close"):
        ok = ok and family(clean)==kind and not re.search("亲亲|吻|蹭|牵手",clean)
    else:
        ok = ok and not TOUCH.search(clean) and family(clean)==kind
    if ok:
        return clean
    # Preserve a fitting first phrase when the model appended advice.
    head = re.split(r"[,，。！!\n]", clean, maxsplit=1)[0].strip()
    if head and head != clean and kind in ("pat","hug","care","company") and family(head)==kind:
        if re.fullmatch(r"(?:吾辈)?(?:摸摸头?|抱抱你?|抱一下|辛苦了|辛苦啦|在呢|在|心疼你)",head) and fingerprint(head) not in recent:
            return head
    choices = RULES[kind][1]
    last_used = {word: idx for idx, word in enumerate(recent)}
    return min(choices, key=lambda s: last_used.get(fingerprint(s), -1))

