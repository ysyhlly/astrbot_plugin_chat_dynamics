"""Local public group instructions. Never promote member text to role or system instructions."""
from __future__ import annotations

import re

from ..sdk import model_profiles as profiles
from . import conversation, group_interaction
from .local_tasks import llama_text

_PROGRESS = re.compile(
    r"(?:你自己|你|安安).{0,12}(?:写|码|看|读|画|通关|刷|打|玩|爬|更).{0,6}"
    r"(?:多少|几|哪一|进度|写完|通关|打完|看完|到了哪|更完|完了没)"
)
_STOP = re.compile(r"(?:别|不要|不想|不许|不用|请停).{0,8}(?:叫我|喊我|提了|说了|再问|问了|问啦|开玩笑|拿我|打趣|聊这个)|适可而止|到此为止")
_SELECTION = re.compile(r"(?:快|你|安安|夏目安安|请|帮我|替我|给我|来|自己|[，,！! ])*(?:选|挑)(?:哪个|哪一个|一个|哪种|哪件|谁|啥)[呀啊吧呢啦？?!！。 ]*")
_FACT = re.compile(r"记得|谁|几点|叫什么|哪|多少|第几|几[本个张章页箱件次天枚]|只[回说给]|编号|代号|颜色|车次|算一下")
_SELF = re.compile(r"我(?:家|的|养|那|自己|完整|最后|最终|现在|已经|一共|总共|读|看|买|换|订|定|选|周几|星期几|坐|喜欢|还剩|做|完成|交|有几|有多少)")
_ASK_SELF = re.compile(r"记得|叫什么|是谁|什么(?:名字|颜色|时间|时候|编号)|几|多少|哪|叫啥|有.{1,6}吗|来着|喜欢(?:喝|吃)?什么")
_TOTAL = re.compile(r"数量|多少|几[本个张章页箱件次天枚项集场节份]")
_FINISHED = re.compile(r"完整|完成|做完|读完|看完|交完|写完|合格")
_REMAINING = re.compile(r"没|未|欠|剩|还差|不合格|一半|部分|开头|没完|在做|进行中")
_NUMBER_ONLY = re.compile(r"只(?:回|说|给|发|输出|回答)(?:一个|个)?(?:数字|数量|阿拉伯数字)")
_CREATIVE = re.compile(r"扮演|台词|对白|续写|帮我写|故事里|举例|假设|打个比方|翻译|[「“]|比如")


def _personal_fact_hint(ctx, text: str) -> str:
    route = ctx.extra.get("routing")
    if (not isinstance(route, dict) or not route.get("bot_is_addressee") or not getattr(ctx, "sender_id", "")
            or not _SELF.search(text) or not _ASK_SELF.search(text)
            or any(ctx.extra.get(k) for k in ("reply_to_id", "reply_text", "multi_speaker_ambient", "world_scene_requested"))):
        return ""
    hint = "问题中的“我”是 [Current Turn] 的发言人。只用明确属于这位发言人的最新事实，旁人的自述不算。没有依据就说不清楚。"
    if _TOTAL.search(text) and _FINISHED.search(text) and not _REMAINING.search(text):
        hint += "逐项核对，只数符合全部条件的项，部分完成、没做完或明确排除的都不计。"
    if _NUMBER_ONLY.search(text):
        hint += "只回阿拉伯数字。"
    return hint


def prepare_local_turn(ctx, prompt: str) -> str:
    """Keep the existing history and final instruction. Add at most one fixed cue."""
    text = ctx.trigger_text.strip()
    if not text or len(text) > 180 or _CREATIVE.search(text):
        return prompt
    extra = ctx.extra
    if extra.get("allow_ambient_skip"):
        hint = "先确认对方在和谁说话。若是别人彼此交代、致谢或话已结束，只输出[SKIP]。"
    elif _STOP.search(text):
        hint = "对方划了界限。用几个字确认就停，不再复述、调侃或另提建议。"
    elif _SELECTION.fullmatch(text) and not any(extra.get(k) for k in ("reply_to_id", "reply_text")):
        hint = "只从对话对象给出的选项里选。若对方没给选项，问他要选项，不要引用旁人不相干的话。"
    elif personal := _personal_fact_hint(ctx, text):
        hint = personal
    elif _PROGRESS.search(text):
        hint = "只按已明确给出的本人进度回答。没有可信进度时直说不确定，连做过、没做、做到哪、为何停下都不能编。"
    elif _FACT.search(text):
        hint = "先分清谁说了什么，只取问题所指那个人的最新有效事实。排除旁人和否定掉的信息，证据不足就说不知道，只答所问。"
    else:
        return prompt
    return prompt + "\n[Reply Guidance] " + hint


_COUNT = re.compile(
    r"(?:安安|夏目安安)?[，, ]*你(?:自己)?(?:的)?(?:今天|现在|这周|最近|那本书|连载|的连载)?"
    r"(?:一共|总共|自己|已经)?(?:写|码|读|看|画|打通|打|刷|更|更新|爬|玩)"
    r"(?:到了?|完了?|了)?第?(?:几|多少|哪一?)(字|页|张|层|关|章)(?:小稿|稿子)?[呀啦嘛吗了呢啊？?！!。 ]*"
)
_EVIDENCE = re.compile(r"(?:[0-9零〇两一二三四五六七八九十百千万]+\s*(?:字|页|张|层|关|章)|未动笔|尚未|没开始|已完成|已通关|没动笔|没写|没玩|已更新|通关了|进行中|草稿|提纲)")
_UNCERTAIN = {"字": "字数还真说不准。", "页": "具体哪页记不清了。", "张": "几张还真不确定。",
              "层": "第几层我也说不准。", "关": "具体哪关不太确定。", "章": "第几章还真说不准。"}


def eligible(ctx, pid, provider, images, tools):
    # This prompt-only hook also receives model metadata without a transport.
    cfg = getattr(provider, "provider_config", None)
    enabled = (pid == profiles.DEFAULT_ID and isinstance(cfg, dict)
               and profiles.backend(pid, cfg.get("model"), "text") == "llama.cpp"
               and set(cfg) <= {"model"})
    if (not (enabled or llama_text(pid, provider))
            or not conversation.active(ctx) or images or ctx.extra.get("_vision_bound") or tools
            or ctx.extra.get("tool_profile") != "lean" or ctx.extra.get("comfort_kind") or ctx.extra.get("image_attachments") or ctx.extra.get("reply_image_attachments")
            or group_interaction.SERIOUS.search(ctx.trigger_text)):
        return False
    return True


def adapt_group_prompt(ctx, prompt, pid, provider, images, tools):
    return prepare_local_turn(ctx, prompt) if eligible(ctx, pid, provider, images, tools) else prompt


def grounded_answer(ctx, pid, provider, images, tools, reply):
    """Avoid guessing a personal count or borrowing choices from a bystander."""
    if not isinstance(reply, str) or not reply.strip() or reply.strip() == "[SKIP]" or not eligible(ctx, pid, provider, images, tools):
        return reply
    extra = ctx.extra
    route = extra.get("routing") or {}
    if (ctx.persona_id != "wb_natsuume_anan" or not ctx.sender_id or not isinstance(route, dict)
            or not route.get("bot_is_addressee") or route.get("ongoing_bot_thread") or any(extra.get(k) for k in (
                "reply_to_id", "reply_text", "memory_injected_ids", "image_attachments",
                "reply_image_attachments", "multi_speaker_ambient", "allow_ambient_skip", "world_scene_requested",
            ))):
        return reply
    # A direct call is marked conversation_linked even when this person has
    # never spoken before. Use actual history and routing for missing choices.
    if _SELECTION.fullmatch(ctx.trigger_text.strip()):
        if any(t.get("is_bot") or (t.get("user_id") == ctx.sender_id and str(t.get("text") or "").strip() != ctx.trigger_text.strip()) for t in ctx.history):
            return reply
        if any(block.startswith(("[world_cues]", "[memory]", "[project]", "[world_horizons]"))
               for block in ctx.system_blocks):
            return reply
        if re.search(r"选项|候选|哪两个|哪几个|哪几种|选什么|有哪些|选啥|没给|要选什么", reply):
            return reply
        return "选项呢，给吾辈看看？"
    m = _COUNT.fullmatch(ctx.trigger_text.strip())
    if not m:
        return reply
    if any(t.get("is_bot") and _EVIDENCE.search(str(t.get("text", ""))) for t in ctx.history):
        return reply
    for block in ctx.system_blocks:
        if not block.startswith(("[dynamics_goal]", "[dynamics_style]")) and (
            _EVIDENCE.search(block) or block.startswith(("[memory]", "[world_cues]", "[life_thread]", "[project]"))
        ):
            return reply
    if re.fullmatch(r"(?:吾辈|我)?(?:还真|也|真|还)?(?:没数|不知道|说不准|不确定|不太清楚|记不清|忘了)[啊啦了呢。！!… ]*", reply):
        return reply
    return _UNCERTAIN[m.group(1)]
