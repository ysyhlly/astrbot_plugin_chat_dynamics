"""Recognize addressed progress questions without authorizing any actions."""
from __future__ import annotations

import re
from typing import Any

from .growth import group_scope

_OBJECT = r"(?:小说|稿子|新书|连载|故事|那本书|书稿|手稿|作品)"
_START = re.compile(rf"^(?:你(?:的)?|最近|现在|那[篇本个]|这[篇本个]|之前|上次)*(?:写(?:的)?|修(?:的)?|改(?:的)?)?{_OBJECT}")
_QUERY = re.compile(r"写到哪|写完|修完|改完|完稿|完结|写得怎么样|写了多少|进度|到第?几章|写到第几|写好|写了几|还在写|更到哪|更新了没|脱稿|写得咋样")
_REPORT = re.compile(r"[“”「」『』《》\"@]|转述|听说|听他|听她|有人说|他[说写的]|她[说写的]|你说过|帮我写|续写|如果|假设|问问|代写|编一|别人|我写|朋友|截图")
_ASK = re.compile(r"[?？]|吗|呢|没[有呀啊]?[。!！]*$|没写完|到哪|怎么样|咋样|多少|几章|进度如何|了没")
_DETAILS = re.compile(
    r"第.{0,6}[章节回部卷页幕]|[零一二三四五六七八九十百千万两半\d]+[个多万千余百来\s]*[章节回页部段卷字天周月]|"
    r"开篇|过半|中段|开头|结尾|大结局|伏笔|反转|主角|女主|男主|凶手|剧情|截稿|交稿|发布|发了|揭晓|卡在|卡住|"
    r"今晚|昨天|明天|上周|下周|上个月|周末|天内|最近刚|刚刚|马上|快了|快写完|还差|写了一半|[《》%％]|[0-9]"
)
_FINISHED = re.compile(r"(?:已经|刚|终于|全部|全都|早就|都)?(?:写完|写好|完稿|完结|完成|修完|改完|收尾|脱稿|搞定|定稿)(?:了|啦|咯|[！!。]|$)|写好了|完事了|^完了")
_STAGE = re.compile(r"还在|正在|已经|还没|没写|还未|没完|没动笔|没开始|写着|修稿|修改|修订|改稿|大纲|草稿|初稿|完稿|完结|定稿|暂停|搁置|弃坑|断更|开写")
_STAGES = {"outline": "构思大纲", "draft": "写初稿", "revision": "修稿", "ready": "待定稿", "completed": "已完稿"}


def progress_question(text: str, *, after_name=False) -> bool:
    raw = str(text or "").strip()
    if not raw or len(raw) > 54 or _REPORT.search(raw) or not (_QUERY.search(raw) and _ASK.search(raw)):
        return False
    if after_name:
        return bool(_START.match(raw))
    return bool(re.search(_OBJECT, raw))


def addressed(ctx: Any) -> bool:
    route = ctx.extra.get("routing") or {}
    return bool(ctx.group_id and ctx.sender_id and ctx.persona_id and group_scope(ctx.umo, ctx.group_id)
                and not any(ctx.extra.get(k) for k in ("multi_speaker_ambient", "is_private", "image_attachments",
                                                        "reply_image_attachments", "allow_ambient_skip"))
                and route.get("bot_is_addressee") and len(route.get("addressee_ids") or []) <= 1
                and any(route.get(k) for k in ("explicit_mention", "vocative_mention", "explicit_reply_to_bot"))
                and not (ctx.extra.get("reply_to_id") and not route.get("explicit_reply_to_bot"))
                and progress_question(ctx.trigger_text))


def attach_progress(ctx: Any, facts: dict) -> None:
    stage = str(facts.get("stage") or "")
    desc = _STAGES.get(stage)
    guide = "本人作品只有以下进度依据。不要编章节、字数、情节、日期或承诺，只回答所问。"
    if desc:
        guide += f"最近记录在{facts['date']}，阶段为{desc}。"
        if facts.get("stale"):
            guide += "这是旧记录，只能用过去时，最新进度不确定。"
    else:
        guide += "没有可确认的进度，直接说明要翻稿子确认，不能猜是否写完。"
    ctx.extra["project_progress"] = dict(facts)
    ctx.add_block("project", guide)


def grounded_progress(ctx: Any, answer: str) -> str:
    if not answer or "[SKIP]" in answer.upper() or not addressed(ctx):
        return answer
    facts = ctx.extra.get("project_progress") or {}
    stage = facts.get("stage")
    desc = _STAGES.get(stage)
    historical = bool(facts.get("stale"))
    unsupported = bool(_DETAILS.search(answer))
    if _FINISHED.search(answer) and stage != "completed":
        unsupported = True
    if _STAGE.search(answer):
        if not desc or (historical and not re.search(r"上次|先前|之前|那时|当时|记得|印象里", answer)):
            unsupported = True
        for key, evidence in (("outline", "大纲"), ("draft", "初稿|草稿"), ("revision", "改稿|修订|修稿|修改"),
                              ("completed", "完稿了|定稿了|完结了")):
            if re.search(evidence, answer) and key != stage:
                unsupported = True
    if not unsupported:
        return answer
    if not desc:
        return "具体写到哪儿，得翻翻稿子才知道。"
    if historical:
        return f"上次记得是{desc}，现在得翻翻稿子确认。"
    return f"最近记下的进度是{desc}。"
