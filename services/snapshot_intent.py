"""Resolve an ambiguous request to see an outfit from a recent, directed exchange."""

from __future__ import annotations

import re

from . import astra_vision
from .tool_discovery import directed
from .tool_requests import local_only

# No broad substring match for 看, no quoted commands or OCR-derived authorizations.
_SHORT = re.compile(
    r"(?:那|想|让我|给我|能不能让(?:我|咱))?(?:看一?看|瞅一?眼|瞅瞅|康康|看看呗|看一?下)(?:嘛|呗|呀|啊|吧|可以吗)?[!！?？。~～ ]*"
)
_EXPLICIT = re.compile(
    r"(?:夏目安安|安安)?[，, ]*(?:我想|想|让我|给我|能不能让(?:我|咱))?"
    r"(?:看一?看|瞅一?眼|瞅瞅|康康|看一?下|发一?张|来一?张|拍一?张)"
    r"(?:你|安安)(?:今天|这会儿|现在|平时|刚说)?的?(?:穿搭|搭配|日常穿搭|全身穿搭|这套衣服|自拍|生活照|近照)"
    r"(?:照|照片)?(?:嘛|呗|呀|啊|吧|可以吗)?[!！?？。~～ ]*"
)
_OUTFIT_QUESTION = re.compile(
    r"(?:夏目安安|安安|你|平常|平时|日常|今天|出门|在家|现在|一般|喜欢|都|会|通常|爱|[ ，,]){0,12}"
    r"(?:穿(?:什么|啥|的啥|的是什么|哪[一件套])|怎么穿(?:搭)?|什么穿搭|穿搭(?:是啥|是什么|怎么样))"
    r"(?:衣服|衣裳|裤子|款式)?(?:呢|呀|啊|的|嘛)?[!！?？。~～ ]*"
)
_GARMENT = re.compile(
    r"卫衣|阔腿裤|牛仔裤|外套|短袖|长袖|毛衣|衬衫|T恤|长裙|裙子|连衣裙|运动服|风衣|睡衣|家居服|羽绒服|棉服|针织衫|休闲裤|背带裤|[长短]裤",
    re.I,
)
_STOP = re.compile(
    r"别看|不给看|不想|不发|不拍|不方便|不愿|拒绝|隐私|私密|不许|别问|不要|算了|内衣|内裤|裸|脱掉|性感|洗澡|睡觉|不聊|发过了|已经发"
)
_INVALID = ("deleted", "hidden", "recalled", "image_blocked", "withdrawn", "merged_into")


def _same_exchange(ctx, dag, current, ids, bot_id):
    previous = [n for n in dag.get_recent_nodes(12) if n.msg_id not in ids and n.timestamp <= current.timestamp]
    if not previous:
        return False
    last = previous[-1]
    if (
        not last.is_bot
        or last.user_id != bot_id
        or not last.reply_to_id
        or not 0 <= current.timestamp - last.timestamp <= 90
        or any(last.metadata.get(k) for k in _INVALID)
        or _STOP.search(last.text)
        or not _GARMENT.search(last.text)
    ):
        return False
    if current.reply_to_id and dag.quoted(current) is not last:
        return False
    question = dag.nodes.get(last.reply_to_id)
    return bool(
        question
        and not question.is_bot
        and question.user_id == ctx.sender_id
        and not question.reply_to_id
        and not set(question.mentioned_users) - {bot_id}
        and not any(question.metadata.get(k) for k in _INVALID)
        and 0 <= last.timestamp - question.timestamp <= 90
        and _OUTFIT_QUESTION.fullmatch(question.text.strip())
    )


def prepare(ctx, dag, batch, msg_id: str, bot_id: str) -> None:
    """An incidental, verified current QQ sticker may be left out. Never inspect or reuse its bytes."""
    x = ctx.extra
    if (
        ctx.persona_id != "wb_natsuume_anan"
        or not ctx.group_id
        or not ctx.sender_id
        or not bot_id
        or not astra_vision.matches_session(ctx.umo, ctx.group_id, ctx.sender_id, x.get("event"))
        or ctx.umo != dag.umo
        or not directed(ctx)
        or not x.get("_vision_direct")
        or x.get("is_private")
        or x.get("suppress_optional_media")
        or x.get("comfort_kind")
        or x.get("reply_image_attachments")
        or x.get("_untrusted_media")
        or x.get("_group_video")
        or (x.get("decision") or {}).get("action") != "reply"
        or batch.multi_speaker_ambient
    ):
        return
    text = ctx.trigger_text.replace("[图片]", "").strip()
    direct = bool(_EXPLICIT.fullmatch(text))
    if not direct and not _SHORT.fullmatch(text):
        return
    route = x.get("routing") or {}
    if (
        not (
            route.get("bot_is_addressee")
            or route.get("explicit_reply_to_bot")
            or route.get("explicit_mention")
            or route.get("vocative_mention")
            or route.get("ongoing_bot_thread")
        )
        or set(route.get("addressee_ids") or ()) - {bot_id}
        or local_only(text, str(x.get("reply_text") or ""))
        or astra_vision.keep_local(x.get("reply_text"))
    ):
        return
    ic = x.get("_image_context") or {}
    if ic.get("blocked") or ic.get("quoted_anchors") or ic.get("attached_by_msg") or ic.get("cold_anchors"):
        return
    current = dag.nodes.get(msg_id)
    if not current or current.is_bot or current.user_id != ctx.sender_id or (direct and current.reply_to_id):
        return
    ids = set()
    count = 0
    for item in batch.target_items:
        node = dag.nodes.get(item.msg_id)
        if (
            not node
            or node.is_bot
            or node.user_id != ctx.sender_id
            or item.user_id != ctx.sender_id
            or any(node.metadata.get(k) for k in _INVALID)
            or set(node.mentioned_users) - {bot_id}
            or (node.reply_to_id and node is not current)
        ):
            return
        ids.add(item.msg_id)
        if item.image_attachments:
            if not node.metadata.get("is_sticker") or len(item.image_attachments) != 1:
                return
            count += 1
    if (
        msg_id not in ids
        or count > 1
        or len(x.get("image_attachments") or ()) != count
        or ctx.trigger_text.count("[图片]") > count
    ):
        return
    if not direct and not _same_exchange(ctx, dag, current, ids, bot_id):
        return
    x["_outfit_request"] = True
    x["tool_profile"] = "full"
    x["_image_context"] = {"text_takes_priority": True}
    x["image_attachments"] = []
    x["no_learning"] = True


def guidance(ctx, available: bool) -> str:
    if not ctx.extra.get("_outfit_request"):
        return ""
    if not available:
        return "\n对方想看你的日常穿搭或近照。本轮不能拍照，不要假装发了照片。"
    return (
        "\n对方想看你的日常穿搭或近照。愿意分享时，用一次 take_life_snapshot 拍张自然的日常照，"
        "沿用你提到的衣着，优先选适合公开展示的日常外出搭配。只把画面重点交给拍照工具。"
        "这是普通的分享邀请，可以自己决定。没有成功附图时不要说发了，不想拍也能自然接话。"
    )
