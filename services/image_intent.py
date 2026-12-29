"""Separate a request to look back at earlier images from a question about current attachments."""
from __future__ import annotations

import re
from typing import Any

from .vision_focus import is_medicine_name, is_opinion

_IMAGE_REFERENCE_RE = re.compile(
    r"(?:图片|照片|表情包|截图|图中|图里|图上|看图|识图|读图|[这那]张图?|[这那]图"
    r"|这(?:个)?是(?:什么|啥|谁)|这(?:个)?(?:什么意思|啥意思|怎么样)"
    r"|什么梗|写了什么|画了什么|好看吗|可爱吗|帮我看|你看|快看|看看|看[这那下]|看一下"
    r"|写的啥|写的什么|写了啥|认字|读一下|提取文字|识别|什么颜色|几个|有多少|数一数|报错|错误码|这是什么|什么意思|翻译一下|原文|哪一班|对比|这两张|[几哪]号站台|什么表情|这是什么字"
    r"|\b(?:photo|image|screenshot|picture|sticker|look at (?:this|it)|what does (?:it|this) say)\b)",
    re.IGNORECASE,
)
# A question like “what does it mean?” only points to an image if one accompanies it.
_HISTORY_IMAGE_RE = re.compile(
    r"图片|照片|截图|表情包|图中|图里|图上|看图|识图|读图|[这那]图|[这那上下前后两几哪]一?张(?!票|桌|纸|卡|床|椅|券)|[二三四五六七八2-8]张(?:图|照片|截图|表情)|第[一二三四五六七八\d]张"
    r"|(?:刚才|上面|前面|之前|刚刚|刚发).{0,8}(?:图|张|照片)|(?:photo|image|screenshot|picture|sticker)\b", re.I,
)
_ATTACHED_QUERY_RE = re.compile(
    r"(?:时间|地点|[左右]边|分别是|写的|读出|念出|上面|能看清|(?:查一?下|查查|帮我查|搜一?下|搜索|记住|记下来|存入|记录到)\s*[这那](?:个|条|份|件|些|里|款|段|次)|多少点|校验|哪一项|哪一班|最高|最低|第几|剩余|提货码|收货点|"
    r"有什么|是什么|有啥|图表|列出|提取|翻译|颜色|形状|费用|金额|价格|订单号|识别|总结|分析一下|帮我找|带什么|带的|要带|"
    r"[这那它].{0,5}(?:哪|怎么|谁|啥|对吗|对不对)|[几哪][点号]|画面|有何区别|说了什么|怎么读|改图|修图|照着[画做]|抠图)"
)
_PAST_IMAGE_RE = re.compile(
    r"(?:刚才|刚刚|刚发|之前|前面|上面|前边|上次|以前|先前).{0,8}(?:图|张|照片|表情包)|[上前]一?张|刚才的|之前的"
)
_CREATE_IMAGE_RE = re.compile(r"(?:发|画|生成|给我来|来)(?:一|个|一张|几张|张)?(?:图片|照片|截图|表情包)")
_PLURAL_IMAGE_RE = re.compile(r"(?:几张|多张|所有|全部|一组|那些|这些|每张|各张|第[一二三四五六七八1-8]张)")


def own_history_only(text: str) -> bool:
    return bool(re.search(r"(?:我(?:刚才|刚刚|之前|刚|上次|前面)?(?:发|传|拍|贴|给)|我的(?:那|上|前)?[张图照片]|我(?:之前|刚才|刚刚)的)", text))


def requested_count(text: str) -> int | None:
    """Match an explicit number of pictures, never an ordinal or objects in a picture."""
    match = re.search(r"(?<!第)([两二三四五六七八2-8])张(?!票|桌|纸|卡|床|椅|券)", text)
    if not match or not _HISTORY_IMAGE_RE.search(text):
        return None
    if match.start() and not (text[match.start()-1] in '这那近前上刚才的比看' or text[match.end():].startswith(('照片', '图', '截图', '表情包'))):
        return None
    return int(match[1]) if match[1].isdecimal() else '零一二三四五六七八'.index(match[1].replace('两', '二'))


def history_image_limit(text: str, attached: int) -> int | None:
    """Return the number of recent images needed. None keeps the configured topic window."""
    if not _HISTORY_IMAGE_RE.search(text):
        return 0
    if _CREATE_IMAGE_RE.search(text) and not _PAST_IMAGE_RE.search(text):
        return 0
    if count := requested_count(text):
        return max(0, count - attached)
    if attached and not _PAST_IMAGE_RE.search(text):
        return 0
    if _PLURAL_IMAGE_RE.search(text):
        return None
    return 1


def comparison_missing(text: str, count: int) -> bool:
    if _CREATE_IMAGE_RE.search(text) and not _PAST_IMAGE_RE.search(text):
        return False
    if explicit := requested_count(text):
        return count < explicit
    return bool(count < 2 and _PAST_IMAGE_RE.search(text) and re.search(r"对比|比较|不同|区别|差别|一样吗|和这张|跟这张", text))


def attached_reference(text: str, *, local: bool, attached: bool) -> bool:
    if not local:
        return bool(_IMAGE_REFERENCE_RE.search(text))
    if not attached:
        return history_image_limit(text, 0) != 0
    return bool(
        _IMAGE_REFERENCE_RE.search(text) or _ATTACHED_QUERY_RE.search(text) or _HISTORY_IMAGE_RE.search(text)
        or is_medicine_name(text) or is_opinion(text)
    )


# Keep refusal local to a clause. A question such as 要不要看图片 has no refusal,
# and 别 in 别人、识别 or 特别 is not an imperative.
_SENSITIVE = re.compile(r"身份证|银行卡|护照|住址|病历|验证码|隐私(?!政策|协议|条款|声明|设置|开关|模式|保护)|私密(?!空间|模式)")
_REFUSAL = (
    r"(?<![特区识分告判类个差离鉴])别(?!人|的|处|家)|(?<!要)不要|(?<!能)不能|(?<!可)不可以"
    r"|(?:能不能|可不可以|能否|可以|要不要|请你?)不|不许|不准|不用|不需要|不想让|不希望|不允许|禁止|严禁|勿|无需|不(?=看|读|保存|转发|分享|缓存|上传|下载)"
)
_DECLINED = re.compile(
    rf"(?:{_REFUSAL})[^，,。！？!?；;\n]{{0,14}}(?:"
    r"(?:看|阅读|读取|读|识别|分析|提取|辨认|保存|下载|发|转发|传|分享|公开|解析|扫描|缓存|交给)"
    r"[^，,。！？!?；;\n]{0,12}(?:图|照片|相片|截图|表情包)"
    r"|(?:图|照片|相片|表情包)[^，,。！？!?；;\n]{0,10}(?:看|读|识别|分析|辨认|保存|下载|发|转发|传|分享|公开|解析|扫描|缓存|交给)"
    r"|(?:看|阅读|读[取图]?|识别|分析|解析|扫描|保存|转发|分享|缓存|上传|下载)(?:它|这个|这张)?(?:了|啦|啊)?(?=[。！!？?，,；;\s]|$))"
)


def sensitive_image(text: str) -> bool:
    # The host can include a placeholder after the final word of an opt-out.
    words = text.replace("[图片]", "").strip()
    # A ban on web access or a tool alone must not block the requested local read.
    words = re.sub(r"(联网|上网|搜索|查资料|使用工具)(?=只|直接|就|仅|本地|帮我(?:看|读))", r"\1，", words)
    # Preserve the user's independent permission to *read*, never to share.
    words = re.sub(r"(?:不可以|不能|不要|不许|不准|禁止|别)转发[，,。；;](?=(?:请|只|就|直接)?(?:读图|看图|识别|读取))", "", words)
    # Ignore problem reports about a file/app failing to upload or save (e.g. "文件不能上传了，帮我看报错图").
    words = re.sub(r"(?:文件|附件|视频|软件|程序|系统|页面|这里|它)?不能(?:上传|下载|转发|保存)(?:了|上去|失败|报错)", "", words)
    return bool(_SENSITIVE.search(words) or _DECLINED.search(words))


def images_disabled(tuning) -> bool:
    # Standalone SDK callers without a media policy retain native image support.
    return bool(tuning.get("media_privacy_strict") or tuning.get("media_understand_reply_enabled") is False)


def shield_incoming(tuning, text: str, meta: dict[str, Any], quoted) -> bool:
    """Remove a declined image before indexing, download, middleware and reply prefetch."""
    declined = bool(quoted and quoted.metadata.get("image_blocked"))
    if not (declined or meta.get("image_attachments") or meta.get("reply_image_attachments")):
        return False
    quote = str(meta.get("reply_text") or meta.get("reply_to_text") or getattr(quoted, "text", "") or "")
    from . import astra_vision
    if astra_vision.candidate(tuning) or not tuning.get("vision_provider"):
        declined = declined or any(astra_vision.keep_local(words) for words in (
            text, quote, meta.get("reply_to_text"), getattr(quoted, "text", "")
        ))
    if (declined or images_disabled(tuning)
            or sensitive_image(text) or sensitive_image(quote)):
        meta.pop("image_attachments", None)
        meta.pop("reply_image_attachments", None)
        return True
    return False


def private_lookback_boundary(dag, node, seconds: float) -> float | None:
    """Don't substitute older pictures for the most recent declined one in the same conversation."""
    if not hasattr(dag, "get_recent_nodes"):
        return None
    return max((n.timestamp for n in dag.get_recent_nodes(80)
                if n.metadata.get("image_blocked") and n.user_id == node.user_id
                and 0 <= node.timestamp - n.timestamp <= seconds), default=None)
