"""Context selection and bounded, member-scoped interaction signals."""
from __future__ import annotations

import copy
import re

from ..sdk import model_profiles as profiles
from ..sdk.expression import SOFT_BOUNDARY

# Store only fixed, public expressions, never free-form quotes, personal facts or names.
BITS = ("最后一把", "反向上分", "保底人", "非酋", "欧皇", "再来亿把", "下次一定", "电子榨菜",
        "玄学抽卡", "奶茶续命", "真香", "逃课流", "摸鱼大师", "人体闹钟", "一发入魂")
STOP = re.compile(r"别(?:再)?(?:拿我|叫我|提(?:这个|那个|了)|玩(?:这个)?梗|开玩笑|说了|喊我|用这个梗|cue我)|不喜欢这样|不好笑|适可而止|到此为止|别闹|^够了[。！!]*$")
PLAY = re.compile(r"哈哈|笑死|绷不住|好耶|乐死|玩梗|狗头")
INTEREST = re.compile(r"剧情|小说|推理|伏笔|推书|写稿|谜题|解谜|逃课流|卡关|游戏机制")
QUESTION = re.compile(r"[?？]|谁知道|有没有人|求推荐|怎么|哪位|咋办|求助")
UPDATE = re.compile(r"后来|终于|上次|结果|后续|昨天说|搞定了|过了|出货了")
# Narrow situations only. A request for advice, a quote or a serious disclosure
# must not be turned into a stock one-liner.
CALL = re.compile(r"(?:饱饱|宝[宝贝]|安安(?:安)?|夏目安安|在吗|在不在|人呢)[~～!！?？。…呀啊]*")
VENT = re.compile(r"只(?:想|是)(?:吐槽|说说|抱怨)|不用(?:给)?建议|别(?:教我|给建议|讲道理)|不要给我建议|不求建议|听我说就好")
ASK = re.compile(r"怎么(?:办|弄|找|救|做|恢复|解决|处理|改|写|打)|咋(?:办|整|弄)|帮(?:忙|我)|教教|有什么办法|给(?:个|点|些)?建议|能不能|求助|该不该|要不要|求推荐|如何")
RECOVERY = re.compile(r"(?:找回|恢复|救回).{0,18}(?:稿|文件|文档|存档|数据|照片|作品)|(?:稿|文件|文档|存档|数据|照片|作品).{0,24}(?:找回|恢复|救回)")
SERIOUS = re.compile(r"不想活|想死|自杀|自残|轻生|撑不住|抑郁|去世|生病|受伤|出事|救命")
LOSS = re.compile(r"输(?:了|掉|一|又|麻)|掉段|没打过|没赢|又寄了|又挂了|又凉了|又败了|连败")
VAGUE = re.compile(r"^(?:哈哈+|[啊哎呀])?(?:我)?(?:这个?|那(?:个)?|今天这?|我这|这波|这什么|什么)?(?:运气|手气|人品|也太巧了|也太离谱了)(?:我|真|给我|实在|也|可|太|都|要|是|直接|简直|[ ，,。])*?(?:笑死|绷不住|乐死|哈哈|离谱|绝了|服了)[我了啊呀哈啦！!。～~…]*$")

# These examples describe a rhythm, not facts about the member.
SCENE_RULES = {
    "listen": "本轮例外，像朋友秒回，只写一小句自己的第一反应（4～12字）。心疼对方花的心思就够了。别替对方描述心理，不用“你可以、先、别、缓缓”，不要建议或第二句。",
    "curious": "本轮例外，只用一个短问句（2～8字），像等朋友讲趣事那样，问发生了啥，别问笑点在哪，也别催。具体发生了什么还不知道，别填任何活动、输赢、数字、原因或建议。",
    "light": "本轮例外，只输出2～7字的随口短反应。说自己的反应或问一句是否继续即可，不用逗号。禁止给建议、猜原因、猜次数、替人说心情或拿对方开涮。",
}
SAMPLING = {
    "autonomy_choice": (0.4, 0.86),
    "life_story": (0.7, 0.9),
    "growth_want": (0.68, 0.90), "growth_how": (0.74, 0.91), "growth_review": (0.52, 0.87),
    "comfort": (0.74, 0.89),
    "listen": (0.62, 0.86), "curious": (0.68, 0.87), "light": (0.66, 0.86),
    "reaction": (0.80, 0.90), "brief": (0.82, 0.90), "casual": (0.85, 0.92),
    "banter": (0.95, 0.95), "stance": (0.78, 0.90), "support": (0.68, 0.88),
    "answer": (0.52, 0.85), "recall": (0.38, 0.82),
}


# A short social question can have `answer` expression mode even when no
# reasoning is needed. Match the entire utterance. Preserve all other sampling.
_SOCIAL_PING = re.compile(
    r"(?:在吗|在嘛|在不在|你在吗|你在嘛|还在吗|人呢|醒了吗|睡了吗|睡了没|早呀|早安|你好呀?|晚上好|午安|晚安|好久不见)"
    r"[呀啊呢啦～~。！!？? ]*"
)


def sampling_mode(ctx):
    if not ctx.group_id or ctx.extra.get("is_private") or ctx.extra.get("tool_profile") != "lean":
        return ""
    mode = ctx.extra.get("expression_mode", "")
    if mode and (ctx.extra.get("memory_injected_ids") or re.search(r"记得|上次|先前|答应|昨天|前几天",ctx.trigger_text)):
        return "recall"
    standalone_ping = bool(_SOCIAL_PING.fullmatch(ctx.trigger_text.strip())) and not any(
        ctx.extra.get(key) for key in ("reply_text", "reply_to_id", "image_attachments", "reply_image_attachments", "comfort_kind")
    )
    simple_answer = mode == "answer" and (
        standalone_ping or PLAY.search(ctx.trigger_text) or re.search(r"你还在写|你最近在写|写到哪", ctx.trigger_text)
    )
    if (ctx.extra.get("natural_group") and ctx.extra.get("context_tier") == "minimal"
            and not ctx.extra.get("multi_speaker_ambient") and not SERIOUS.search(ctx.trigger_text)
            and not ASK.search(ctx.trigger_text)
            and (mode in {"reaction", "brief", "casual", "banter", "stance"} or simple_answer)):
        return "dialogue_" + mode
    return mode if mode in SAMPLING else ''


async def generate(context, gen, kwargs, mode, trace=None, *, choice=None):
    # The host OpenAI implementation drops free-form generation kwargs.
    # Isolate a per-request config while keeping host credentials, retries and transport.
    pid = kwargs["chat_provider_id"]
    dialogue = mode in {'dialogue_reaction', 'dialogue_brief', 'dialogue_casual', 'dialogue_banter', 'dialogue_answer', 'dialogue_stance'}
    if (mode in SAMPLING or dialogue) and profiles.supports(pid, "text") and not kwargs.get("image_urls"):
        getter = getattr(context, "get_provider_by_id", None)
        provider = getter(pid) if callable(getter) else None
        cfg = getattr(provider, "provider_config", None)
        if (pid != profiles.DEFAULT_ID or not isinstance(cfg, dict) or set(cfg) - {"custom_extra_body", "model"}
                or cfg.get("model", profiles.GEMMA_MODEL) not in profiles.LOCAL_MODELS
                or getattr(provider, "proxy", None) or getattr(provider, "endpoint", None)
                or getattr(provider, "client", None) or getattr(provider, "base_url", None)
                or getattr(provider, "api_base", None)):
            from .local_tasks import local_endpoint
            local_endpoint(provider, provider_id=pid)
        if isinstance(cfg, dict) and callable(getattr(provider, "text_chat", None)):
            temperature, top_p = SAMPLING[mode.removeprefix('dialogue_')]
            local = copy.copy(provider)
            cap = {"autonomy_choice": 320, "life_story": 650, "growth_want": 420, "growth_how": 650, "growth_review": 360}.get(mode)
            scoped = {"reasoning_effort": "none", "max_tokens": cap} if cap else {}
            if dialogue:
                scoped = {"reasoning_effort": "none"}
            if mode in {"autonomy_choice", "growth_want", "growth_how", "life_story"} and choice:
                scoped["response_format"] = choice
            elif mode == "growth_review":
                from .growth_review import response_format
                scoped["response_format"] = response_format()
            elif mode in {"growth_want", "growth_how"}:
                scoped["response_format"] = {"type": "json_object"}
            if (isinstance(trace, dict) and trace.get("public_group_zh") in {"chinese", "one", "two"}
                    and (dialogue or mode in {"casual","stance","brief","reaction","answer","banter"})
                    and profiles.backend(pid, cfg.get("model"), "text") == "llama.cpp"
                    and not any(k in (cfg.get("custom_extra_body") or {}) for k in ("grammar", "json_schema", "response_format", "guided_json"))):
                from . import local_voice
                scoped["grammar"] = local_voice.grammar(trace["public_group_zh"])
            local.provider_config = dict(cfg, custom_extra_body={
                **(cfg.get("custom_extra_body") or {}), "temperature": temperature, "top_p": top_p, **scoped,
            })
            if isinstance(trace, dict):
                trace["sampling"] = mode
            return await local.text_chat(prompt=kwargs["prompt"], system_prompt=kwargs["system_prompt"])
    return await gen(**kwargs)


def focused_history(history, dag, routing, msg_id, uid, limit=8):
    """Retain same-thread turns even when interleaved chatter fills the last window."""
    topic = routing.topic_id
    if limit < 3 or not topic or routing.topic_confidence < 0.65:
        return history
    current = dag.nodes.get(msg_id)
    quote_id = getattr(current, "reply_to_id", "")
    selected = []
    for row in history:
        mid = row.get("id")
        node = dag.nodes.get(mid)
        if mid == quote_id or mid == topic or (node and node.topic_id == topic):
            selected.append(row)
    if not selected:
        return history
    keep = {r["id"] for r in selected[-max(1,limit-2):]}
    if quote_id:
        keep.add(quote_id)
    for row in reversed(history):
        if len(keep) >= limit:
            break
        node = dag.nodes.get(row.get("id"))
        if row.get("user_id") == uid and not getattr(node,"topic_id",""):
            keep.add(row.get("id"))
    return [r for r in history if r.get("id") in keep]


_OWN_LAST_ROUND = re.compile(
    r"(?:(?:我|咱们?|今晚|今天|这次|真的?|再来|打完|再打|就|这是|绝对|保证|真的是)[，, ]*){0,5}"
    r"最后一把(?:[，, ]*(?:了|啦|啊|嗷|真(?:的|是)|就睡(?:了)?|就下(?:线)?|就收手|真的最后一把)){0,3}[。！!~～…]*"
)


def learn_member(state, who, trigger, reply, now):
    members = state.setdefault("members", {})
    old = members.pop(who, {})
    if now - old.get("time", 0) > 30*86400:
        old = {}
    old["time"] = now
    if STOP.search(trigger):
        old.update(quiet=True, habits=[], bits={})
    elif SOFT_BOUNDARY.search(trigger):
        old["pause_until"] = now + 900
    elif "可以继续开玩笑" in trigger:
        old.update(quiet=False, pause_until=0)
    if not old.get("quiet") and old.get("pause_until", 0) <= now:
        style = "play" if PLAY.search(trigger) else "short" if len(trigger) <= 8 else "detail" if len(trigger) >= 36 else "other"
        old["habits"] = (old.get("habits", []) + [style])[-12:]
        for bit in BITS:
            if bit not in trigger or (bit == "最后一把" and not _OWN_LAST_ROUND.fullmatch(trigger.strip())):
                continue
            signals = old.setdefault("bits", {}).setdefault(bit, [0, 0, 0])
            if not signals[0] or now - signals[1] >= 600:
                signals[0] += 1
                signals[1] = now
            if bit in reply:
                signals[2] = now
    members[who] = old
    if len(members) > 128:
        members.pop(next(iter(members)))


def member_hint(state, who, text, now):
    member = state.get("members", {}).get(who, {})
    if STOP.search(text) or SOFT_BOUNDARY.search(text) or member.get("quiet") or member.get("pause_until", 0) > now:
        return "尊重这位的边界，不打趣，不翻旧梗。"
    if not 0 <= now - member.get("time", 0) <= 30*86400:
        return ""
    for bit, (count, last, used) in member.get("bits", {}).items():
        if bit in BITS and count >= 2 and used and 21600 <= now-used <= 7*86400 and now-last <= 7*86400:
            if bit == "最后一把":
                if _OWN_LAST_ROUND.fullmatch(text.strip()):
                    return "你俩之前都说过「最后一把」。真觉得好笑才接这个梗，不编次数、输赢或作息，不劝人继续玩。"
                continue
            if bit in text or (bit in ("欧皇","非酋","一发入魂","保底人","玄学抽卡") and re.search("抽卡|出货|又歪了",text)):
                return f"你们都用过「{bit}」，贴切才接。对方没说次数和结果细节，别补数字，别下结论。"
    habits = member.get("habits", [])
    if len(habits) >= 4:
        for style, hint in (("short","对方惯用短句，跟着这个节奏。"),("play","对方常玩梗，接语气，不猜事情经过和次数。"),("detail","对方常展开聊，有细节时可以多接一点。")):
            if habits.count(style)*3 >= 2*len(habits):
                return hint
    return ""


def skip_unmotivated(decision, reason):
    # Called only for ambient, single-speaker turns outside an ongoing exchange.
    return (decision.backend.endswith(":ambient_calibrated") and not reason
            and decision.join_probability < 0.20)


def motive(text, routing, dag, now):
    """Explain a public interjection without bypassing participation or delivery gates."""
    if STOP.search(text) or SOFT_BOUNDARY.search(text):
        return ""
    if QUESTION.search(text):
        return "群里有个公开问题，知道才答。"
    if INTEREST.search(text):
        return "话题碰到兴趣点，只聊自己在意的细节。"
    if routing.topic_id and routing.topic_confidence >= 0.65:
        active = list(dict.fromkeys(n.topic_id for n in reversed(dag.get_recent_nodes(48))
                                    if n.is_bot and n.topic_id and 0 <= now-n.timestamp < 600))[:2]
        if routing.topic_id in active:
            return "先前参与的话题有新进展，接着新信息聊。" if UPDATE.search(text) else "顺着刚才参与的那条话题聊。"
    if PLAY.search(text) and len(text) > 6:
        return "有可以接的笑点才插话。"
    return ""



def guard_short_reply(ctx, answer):
    """For two low-information group turns, discard a clearly unsupported premise."""
    if not ctx.group_id or ctx.extra.get("is_private") or ctx.extra.get("tool_profile") != "lean":
        return answer
    mode = ctx.extra.get("expression_mode")
    if not answer or mode not in ("curious", "light") or "[MEME:" in answer:
        return answer
    if mode == "curious":
        # Require a cue from this speaker; parallel chatter must not supply a game.
        draw = r"抽卡|抽了|抽到|抽啥|出货|卡池|保底|出金|十连|几抽|歪了"
        if not re.search(draw, answer):
            return answer
        own = [str(row.get("text") or "") for row in ctx.history[-5:]
               if ctx.sender_id and row.get("user_id") == ctx.sender_id and not row.get("is_bot")]
        if re.search(draw, " ".join([ctx.trigger_text, *own])):
            return answer
        neutral = "咋回事呀"
    else:
        if not re.search(r"笑出声|笑死|哈哈|活该|菜就|你真菜|又菜|缓会儿再|先歇|别连开", answer):
            return answer
        neutral = "还继续吗"
    routing = ctx.extra.get("routing") or {}
    if routing and not any(routing.get(k) for k in ("bot_is_addressee","explicit_mention","vocative_mention",
                                                     "explicit_reply_to_bot","ongoing_bot_thread")):
        return "[SKIP]"
    return neutral
