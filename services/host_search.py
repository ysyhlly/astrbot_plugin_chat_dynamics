"""AstrBot's request-local public search. Never register tools or read a default profile."""

from __future__ import annotations

import re
import unicodedata
from types import SimpleNamespace

from .tool_discovery import stopped
from .tool_requests import local_only, public_lookup, request_clauses, search_blocked

_PROVIDERS = {"tavily", "bocha", "brave", "firecrawl", "baidu_ai_search", "exa", "anysearch", "deepseek", "serpapi"}
_PRIVATE = re.compile(
    r"护照号|我的护照|住址|病历|个人隐私|我的隐私|私密照|群号|微信号|QQ号|"
    r"我的(?:转账|付款|收款)|(?:转账|付款|收款)(?:记录|截图|单号|账号|码)|本机联网|不要外发|不出本机|不发给第三方|"
    r"file://|\[CQ:|(?:^|\D)1[3-9]\d{9}(?!\d)|(?<!\d)\d{15,18}[\dXx](?!\d)|[\w.+-]+@[\w.-]+\.|sk-[a-z0-9_-]{12,}", re.I
)
_QUERY_URL = re.compile(r"https?://|www\.", re.I)
_QUERY_TERMS = re.compile(r"[a-z0-9][a-z0-9._+-]{1,}|[\u4e00-\u9fff]{2,}", re.I)
_QUERY_MODIFIERS = frozenset({
    "最新", "现在", "今天", "今日", "今年", "最近", "价格", "多少钱", "怎么", "如何", "什么", "是什么",
    "攻略", "介绍", "新闻", "消息", "详情", "查询", "搜索", "官网", "版本", "排名", "对比", "区别",
})
_DENY = ("_core_local_text", "_models_local_text", "_group_video", "_untrusted_media", "image_blocked",
         "multi_speaker_ambient", "_vision_ambient", "allow_ambient_skip", "peek_mode", "no_learning", "at_all",
         "speculative_prefetch", "shared_moment_evidence_ids", "_local_catchup")


def _safe(text, *, is_query: bool = False):
    raw = unicodedata.normalize("NFKC", text)
    compact = re.sub(r"[\s\u200b-\u200f\ufeff]+", "", raw)
    if is_query and (_QUERY_URL.search(raw) or _QUERY_URL.search(compact)):
        return False
    return not (local_only(raw) or search_blocked(raw) or _PRIVATE.search(raw) or _PRIVATE.search(compact))


def _image(extra):
    return bool(extra.get("image_attachments") or extra.get("reply_image_attachments"))


def recipient_matches(ctx):
    """Check explicit recipients against the platform account, including reconstructed routes."""
    event = ctx.extra.get("event")
    try:
        bot = str(getattr(event, "get_self_id", lambda: "")() or "")
    except Exception:
        return False
    route = ctx.extra.get("routing") or {}
    if not isinstance(route, dict) or ctx.sender_id == bot:
        return False
    mentions = ctx.extra.get("mentioned_ids") or ()
    if mentions and (not bot or not isinstance(mentions, (list, tuple, set)) or any(str(uid) != bot for uid in mentions)):
        return False
    targets = route.get("addressee_ids") or []
    return not targets or bool(route.get("bot_is_addressee") and bot and isinstance(targets, (list, tuple))
                               and len(targets) == 1 and str(targets[0]) == bot)


def _eligible(ctx):
    extra = ctx.extra
    event = extra.get("event")
    if (event is None or getattr(event, "event_kind", "message") != "message" or stopped(ctx)
            or not ctx.sender_id or ctx.sender_id in {"bot", "system", "peek_admin", "None"}
            or event.unified_msg_origin != ctx.umo or str(event.get_sender_id() or "") != ctx.sender_id
            or str(event.get_group_id() or "") != ctx.group_id
            or any(extra.get(k) for k in _DENY) or extra.get("_vision_direct") is False):
        return False
    platform, kind, session = ctx.umo.split(":")
    if (not platform or not session or "*" in ctx.umo or any(c.isspace() for c in ctx.umo)
            or str(getattr(event, "get_platform_id", lambda: platform)()) != platform):
        return False
    if not recipient_matches(ctx):
        return False
    route = extra.get("routing") or {}
    text = ctx.trigger_text.strip()
    quotes = (extra.get("reply_text") or "", extra.get("reply_to_text") or "")
    if not text or len(text) > 2000 or not all(_safe(s) for s in (text, *quotes)):
        return False
    private = bool(extra.get("is_private"))
    image = _image(extra)
    if not public_lookup(text, explicit=private or image, image=image):
        return False
    if private:
        return (kind in {"FriendMessage", "PrivateMessage"} and not ctx.group_id and session == ctx.sender_id
                and not any(quotes) and not extra.get("reply_to_id")
                and not extra.get("reply_image_attachments"))
    if kind != "GroupMessage" or not ctx.group_id or session not in {ctx.group_id, f"{ctx.sender_id}_{ctx.group_id}"}:
        return False
    return bool(extra.get("_vision_direct") or any(route.get(key) for key in (
        "explicit_mention", "explicit_reply_to_bot", "vocative_mention", "bot_is_addressee", "ongoing_bot_thread")))


def _selected(context, ctx, *, function=False):
    try:
        if not _eligible(ctx):
            return None
        extra = ctx.extra
        if function and (_image(extra) or extra.get("_vision_bound") or extra.get("_vision_action")):
            return None
        config = context.get_config(umo=ctx.umo)
        settings = config.get("provider_settings") or {}
        if settings.get("enable", True) is not True or settings.get("web_search") is not True:
            return None
        provider = settings.get("websearch_provider", "tavily")
        if provider not in _PROVIDERS:
            return None
        name = "web_search_baidu" if provider == "baidu_ai_search" else f"web_search_{provider}"
        for source in (config, settings):
            for field in ("inactivated_llm_tools", "disabled_tools"):
                disabled = source.get(field, [])
                if not isinstance(disabled, (tuple, list, set)) or {name, "web_search", "*"}.intersection(disabled):
                    return None
        if function:
            if _registered(context, name):
                return None
            if provider == "baidu_ai_search":
                key = settings.get("websearch_baidu_app_builder_key")
                if not isinstance(key, str) or not key.strip():
                    return None
            else:
                keys = settings.get(f"websearch_{provider}_key")
                if not isinstance(keys, list) or not any(isinstance(key, str) and key.strip() for key in keys):
                    return None
        return provider, name
    except Exception:
        # Missing event APIs, malformed identity, or a failed scoped lookup cannot authorize egress.
        return None


def enabled(context, ctx) -> bool:
    """Check a native Responses search grant. Image/provider authorization belongs to the caller."""
    return _selected(context, ctx) is not None


def _registered(context, name):
    manager = getattr(getattr(context, "provider_manager", None), "llm_tools", None)
    if manager is None and callable(getattr(context, "get_llm_tool_manager", None)):
        manager = context.get_llm_tool_manager()
    if manager is None:
        return False
    getter = getattr(manager, "get_func", None) or getattr(manager, "get_tool", None)
    if callable(getter):
        # An inactive or permission-filtered registration also owns its name.
        return getter(name) is not None
    return any(t.name == name for t in getattr(manager, "func_list", ()))


def _builtin(provider, name, event):
    from astrbot.core.astr_agent_runtime.main_agent.web_search import apply_web_search

    # Ask AstrBot for its current builtin implementation in an isolated request.
    # Neither credentials nor an existing plugin/MCP ToolSet are passed to the builder.
    request = SimpleNamespace(func_tool=None, system_prompt="")
    apply_web_search(request, {"web_search": True, "websearch_provider": provider}, event)
    return request.func_tool.get_tool(name), type(request.func_tool)


def _terms(text):
    out = set()
    for token in _QUERY_TERMS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if token.isascii():
            out.add(token)
        elif token not in _QUERY_MODIFIERS:
            out.add(token)
            if len(token) > 2:
                out.update(token[i:i + 2] for i in range(len(token) - 1) if token[i:i + 2] not in _QUERY_MODIFIERS)
    return out


def _current_query(text, query, history=()):
    """Keep private search arguments grounded in the current request, never prior history."""
    clauses = [clause for clause in request_clauses(text) if public_lookup(clause, explicit=True)]
    if not clauses:
        return False
    needle = "".join(query.casefold().split())
    if any(needle in "".join(clause.casefold().split()) for clause in clauses):
        return True
    # Allow natural keyword extraction from the current clause (e.g. dropping particles like '的'),
    # while blocking terms lifted from prior conversation history.
    tokens = [t for t in _QUERY_TERMS.findall(unicodedata.normalize("NFKC", query).casefold())
              if t not in _QUERY_MODIFIERS and not t.isdigit()]
    if not tokens:
        return False
    history_text = " ".join(str(item.get("text") or "") if isinstance(item, dict) else str(item or "")
                            for item in (history or ()))
    history_terms = _terms(history_text) if history_text else set()
    for clause in clauses:
        compact_clause = "".join(unicodedata.normalize("NFKC", clause).casefold().split())
        clause_terms = _terms(clause)
        matched = 0
        leaked = False
        for token in tokens:
            in_clause = token in compact_clause or bool(_terms(token) & clause_terms)
            if in_clause:
                matched += 1
            elif history_terms and (token in history_terms or bool(_terms(token) & history_terms)):
                leaked = True
                break
        if not leaked and matched >= max(1, (len(tokens) + 1) // 2):
            return True
    return False


def augment(context, ctx, resolved_tools):
    """Return a new ToolSet containing just the selected builtin plus caller-authorized tools."""
    selection = _selected(context, ctx, function=True)
    if selection is None:
        return resolved_tools
    provider, name = selection
    try:
        existing = list(resolved_tools.tools) if resolved_tools is not None else []
        if any(t.name == name for t in existing):
            return resolved_tools
        event = ctx.extra["event"]
        tool, toolset = _builtin(provider, name, event)
        if (not tool or tool.name != name or not getattr(tool, "active", True) or getattr(tool, "handler", None)
                or getattr(tool, "resource_ref", None) or getattr(tool, "is_background_task", False)
                or not callable(getattr(tool, "call", None))):
            return resolved_tools
        original = tool.call
        identity = ctx.umo, ctx.group_id, ctx.sender_id, ctx.trigger_text
        # All current native engines support a plain query. Exclude page extraction,
        # arbitrary provider parameters, attachments and original conversation data.
        tool.parameters = {"type": "object", "properties": {"query": {"type": "string", "maxLength": 128}},
                           "required": ["query"], "additionalProperties": False}
        tool.description = "仅检索本轮问题的公开信息。query 只写公开关键词，勿附聊天记录、个人资料、链接或图片。"
        if ctx.extra.get("is_private"):
            tool.description += "请基于本轮明确搜索请求提取公开关键词，不要带入更早的历史聊天内容。"

        async def call(context_wrapper, **kwargs):
            query = kwargs.get("query")
            actual = getattr(context_wrapper, "context", None)
            if (getattr(actual, "event", None) is not event or getattr(actual, "context", None) is not context
                    or ctx.extra.get("event") is not event or identity != (ctx.umo, ctx.group_id, ctx.sender_id, ctx.trigger_text)
                    or _selected(context, ctx, function=True) != selection or not tool.active
                    or set(kwargs) != {"query"} or not isinstance(query, str) or not 1 <= len(query.strip()) <= 128
                    or not _safe(query, is_query=True)
                    or (ctx.extra.get("is_private") and not _current_query(ctx.trigger_text, query, ctx.history))):
                return "未执行搜索，当前请求或参数不符合本会话授权。"
            return await original(context_wrapper, query=query.strip())

        tool.call = call
        return toolset(tools=[*existing, tool])
    except Exception:
        # Older hosts may lack the builtin module. Never substitute a global tool or another provider.
        return resolved_tools


async def attach(context, ctx, resolved_tools, allow_agent_tools):
    """Attach the selected native search after normal tool admission."""
    from .reply_tools import search_selected

    if not search_selected(ctx):
        return resolved_tools, allow_agent_tools
    tools = augment(context, ctx, resolved_tools)
    if tools is resolved_tools:
        return resolved_tools, allow_agent_tools
    ctx.extra["_tool_count"] = len(tools.tools)
    return tools, True
