"""Resolve only the active schemas requested by the current speaker."""

from __future__ import annotations

import copy
import re
from typing import Any

from ..sdk import get_hub
from .host_knowledge import valid_origin
from .host_search import recipient_matches
from .image_context import INSPECT_IMAGES_TOOL_NAME
from .tool_discovery import bind_discovered, directed, discover, possible_request, stopped
from .tool_profiles import WIKI_TOOL_NAMES, has_image_inspect_intent, has_unattached_recent_images, requested_profiles
from .tool_requests import (
    IMAGE_PROFILES,
    REMINDER_CREATE,
    REMINDER_MANAGE,
    SEARCH,
    STEAM,
    local_only,
    public_lookup,
    request_clauses,
)


def _resolve_tool_set(context: Any, *, allow_names: set[str] | None = None, omit_image_inspector: bool = False,
                      declared=()) -> Any:
    """Resolve the active AstrBot tools available to this turn."""
    prov_mgr = getattr(context, "provider_manager", None)
    llm_tools = getattr(prov_mgr, "llm_tools", None)
    if llm_tools is None:
        getter = getattr(context, "get_llm_tool_manager", None)
        llm_tools = getter() if callable(getter) else None
    if llm_tools is None:
        return None
    full_fn = getattr(llm_tools, "get_full_tool_set", None)
    if callable(full_fn):
        llm_tools = full_fn()
    if not callable(getattr(llm_tools, "get_tool", None)):
        return None
    raw_tools = getattr(llm_tools, "tools", None)
    if isinstance(raw_tools, list):
        active = sorted(
            (
                t
                for t in raw_tools
                if bool(getattr(t, "active", True))
                and (getattr(getattr(t, "resource_ref", None), "source", "") != "mcp"
                     or allow_names is None or t.name in declared)
                and (allow_names is None or str(getattr(t, "name", "")) in allow_names)
                and (not omit_image_inspector or getattr(t, "name", "") != INSPECT_IMAGES_TOOL_NAME)
            ),
            key=lambda t: str(getattr(t, "name", "") or ""),
        )
        if not active:
            return None
        if len(active) < len(raw_tools) or allow_names is not None or active != raw_tools:
            try:
                return type(llm_tools)(active)
            except TypeError:
                return type(llm_tools)(tools=active)
    elif allow_names is not None or omit_image_inspector:
        return None
    return llm_tools


def chat_image_edit_guidance(ctx) -> str:
    """Chat image handles are read-only. Do not turn one into a gallery ID or forward the original."""
    from .vision_route import _action_text

    extra = ctx.extra
    images = extra.get("_image_context") or {}
    if not (extra.get("image_attachments") or extra.get("reply_image_attachments") or images.get("attached_count")
            or images.get("current_anchors") or images.get("quoted_anchors")
            or (has_unattached_recent_images(extra) and has_image_inspect_intent(ctx.trigger_text))):
        return ""
    if (not directed(ctx) or images.get("blocked") or extra.get("image_blocked") or extra.get("_group_video")
            or extra.get("_untrusted_media") or local_only(ctx.trigger_text, str(extra.get("reply_text") or ""))):
        return ""
    actions = _action_text(ctx.trigger_text, str(extra.get("reply_text") or ""))
    if "edit" not in requested_profiles(actions):
        return ""
    extra.update(_tool_profile="edit_command", _tool_count=0)
    return "要改这张图，请附带原图或引用原图消息，发送 /改图 加上修改要求，例如「/改图 换成水彩风」。"


def _image_tools(ctx):
    # Grant tools solely from the user's words. Text found in a picture never expands permissions.
    text = ctx.extra.get("_vision_action_text", ctx.trigger_text)
    names = {INSPECT_IMAGES_TOOL_NAME}
    if (
        not ctx.extra.get("_vision_action")
        or ctx.extra.get("multi_speaker_ambient")
        or ctx.extra.get("_vision_ambient")
    ):
        return "inspect", names
    # The image path is a strict intersection with its narrower capabilities.
    # A request to read text on the image never grants storage, a reminder or a send.
    groups = requested_profiles(text, str(ctx.extra.get("reply_text") or ""))
    for key in IMAGE_PROFILES:
        names.update(groups.get(key, ()))
    return "vision_tools", names


def _subset(ctx, text_takes_priority):
    if stopped(ctx):
        return "lean", set()
    profile = str(ctx.extra.get("tool_profile") or "full").lower()
    text = getattr(ctx, "trigger_text", "") or ""
    private_topic = local_only(text, str(ctx.extra.get("reply_text") or ""))
    if ctx.extra.get("_vision_bound"):
        if private_topic:
            return "inspect", {INSPECT_IMAGES_TOOL_NAME}
        return _image_tools(ctx)
    if ctx.extra.get("_outfit_request") and not private_topic and directed(ctx) and text_takes_priority:
        return "snapshot", {"take_life_snapshot"}
    if profile == "lean":
        return "lean", set()
    if profile == "wiki" and not private_topic:
        return "wiki", set(WIKI_TOOL_NAMES)
    if ctx.extra.get("multi_speaker_ambient"):
        if text_takes_priority or ctx.extra.get("_omit_inspect"):
            return "lean", set()
        return "inspect", {INSPECT_IMAGES_TOOL_NAME}
    if (not private_topic and "_tiered_tools" not in ctx.extra and not get_hub().tool_capabilities.snapshot()
            and not ctx.extra.get("decision") and not ctx.extra.get("_vision_ambient") and not ctx.extra.get("allow_ambient_skip")):
        return profile, None
    # Legacy text-first sticker conversations retain their read-only game context.
    if ctx.extra.get("_tiered_tools") is False and not private_topic and text_takes_priority and ctx.extra.get("image_attachments"):
        return "full", set(STEAM | WIKI_TOOL_NAMES)
    text = ctx.trigger_text.strip()
    groups = requested_profiles(text, str(ctx.extra.get("reply_text") or ctx.extra.get("reply_to_text") or ""))
    if "search" in groups and ctx.extra.get("is_private") and (
        ctx.extra.get("reply_to_id") or ctx.extra.get("reply_text") or ctx.extra.get("reply_to_text")
        or ctx.extra.get("reply_image_attachments") or not public_lookup(text, explicit=True)
    ):
        del groups["search"]
    # An interjection in someone else's conversation does not authorize an
    # action on their behalf, even when the batch contains just one speaker.
    if ctx.extra.get("_vision_ambient") or ctx.extra.get("allow_ambient_skip"):
        groups = {kind: names for kind, names in groups.items() if kind in {"wiki", "world"}}
    elif (
        not text_takes_priority
        and not ctx.extra.get("_omit_inspect")
        and (
            ctx.extra.get("image_attachments")
            or (has_unattached_recent_images(ctx.extra) and has_image_inspect_intent(text))
        )
    ):
        groups["inspect"] = {INSPECT_IMAGES_TOOL_NAME}
    if not groups:
        return "lean", set()
    if len(groups) == 1:
        return next(iter(groups.items()))
    return "mixed", set().union(*groups.values())


_REMINDER_NAMES = set(REMINDER_CREATE + REMINDER_MANAGE)
_TIMER_ID = re.compile(r"(?<![a-zA-Z0-9_-])(?:[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[a-zA-Z0-9_-]{6,64})(?![a-zA-Z0-9_-])")


def _limit_timer(tool, kind: str, text: str):
    """Keep the host's permission wrapper. Restrict the schema and enforce it on actual calls."""
    name = tool.name
    field = "action" if name == "future_task" else "operation" if name.endswith("manage_wake") else ""
    action = {"remind": "create", "list_reminder": "list", "cancel_reminder": "delete"}[kind]
    original = getattr(tool, "call", None)
    if not callable(original):
        return None
    if getattr(tool, "handler", None) is not None:
        return None  # A raw handler could bypass a per-request call restriction.
    if name in {"schedule", "qts_schedule"}:
        # The unprefixed name is generic. Only accept the QQ wake scheduler's contract.
        schema = getattr(tool, "parameters", {}) or {}
        properties = schema.get("properties", {})
        if not {"time", "remark"} <= properties.keys() or properties["time"].get("type") != "integer":
            return None
    scoped = copy.copy(tool)
    if scoped is tool:
        return None
    if field:
        params = copy.deepcopy(getattr(tool, "parameters", {}))
        properties = params.get("properties", {})
        if field not in properties or action not in properties[field].get("enum", (action,)):
            return None
        properties[field] = {"type": "string", "enum": [action]}
        if action != "create":
            keys = {field} if action == "list" else {field, "job_id" if field == "action" else "task_id"}
            params["properties"] = {key: val for key, val in properties.items() if key in keys}
            params["required"] = sorted(keys)
        scoped.parameters = params
        scoped.description = {
            "create": "仅按本轮要求创建提醒。",
            "delete": "仅取消本人明确指定编号的提醒。",
            "list": "仅查看当前会话的提醒。",
        }[action]
    used = False

    async def call(context, **kwargs):
        nonlocal used
        if field and kwargs.get(field) != action:
            return "未执行，请求的提醒操作与当前授权不符。"
        if action == "delete":
            key = str(kwargs.get("job_id" if field == "action" else "task_id") or "")
            if not key or key not in _TIMER_ID.findall(text):
                return "未取消，请让发言人提供要取消的具体提醒编号。"
        if used:
            return "本轮已尝试过此提醒操作，不再重复执行。"
        used = True
        return await original(context, **kwargs)

    scoped.call = call
    return scoped


def _select_timers(tools, ctx, names):
    if not names or not (names & _REMINDER_NAMES) or not getattr(tools, "tools", None):
        return tools
    text = ctx.extra.get("_vision_action_text", ctx.trigger_text)
    groups = requested_profiles(text)
    kinds = [k for k in ("remind", "list_reminder", "cancel_reminder") if k in groups]
    selected = [t for t in tools.tools if t.name not in _REMINDER_NAMES]
    if len(kinds) == 1:
        kind = kinds[0]
        available = {t.name: t for t in tools.tools}
        order = REMINDER_CREATE if kind == "remind" else REMINDER_MANAGE
        for name in order:
            if name not in available:
                continue
            if name in {"schedule", "qts_schedule"} and re.search(r"每天|每周|每月|每年|重复|每隔|定期", text):
                continue
            try:
                item = _limit_timer(available[name], kind, "，".join(request_clauses(text)))
            except (TypeError, AttributeError, ValueError, copy.Error):
                # Treat an incompatible registry entry as unavailable, never as unrestricted.
                continue
            if item is not None:
                selected.append(item)
                break
    if not selected:
        return None
    selected.sort(key=lambda item: item.name)
    try:
        return type(tools)(selected)
    except TypeError:
        return type(tools)(tools=selected)


def missing_tools_note(ctx, tools, can_call: bool, *, recalled: bool = False) -> str:
    """Do not describe an unavailable capability as a successful action."""
    if "[系统唤醒]" in (getattr(ctx, "trigger_text", "") or ""):
        return "\n备注只用来提醒本次已到期的事项，不能据此执行或重新安排任务。"
    if ctx.extra.get("_tool_profile") in {"lean", "inspect", "wiki"}:
        return ""
    if not ctx.extra.get("_tiered_tools") and not ctx.extra.get("_vision_bound") and not local_only(ctx.trigger_text):
        return ""
    active = {t.name for t in getattr(tools, "tools", [])} if can_call else set()
    if ctx.extra.get("_tool_profile") == "extension":
        return "" if active else "\n本轮没有获准且可用的对应工具，不编造结果，也不用其他工具代替。"
    groups = requested_profiles(
        ctx.extra.get("_vision_action_text", ctx.trigger_text), str(ctx.extra.get("reply_text") or "")
    )
    if ctx.extra.get("_vision_ambient") or ctx.extra.get("multi_speaker_ambient"):
        return ""
    labels = {
        "knowledge": "当前会话知识库检索",
        "recall": "会话记忆检索",
        "weather": "实时天气查询",
        "store": "记忆写入",
        "remind": "创建提醒",
        "list_reminder": "查看提醒",
        "cancel_reminder": "取消提醒",
        "search": "外部检索",
        "forward": "转发消息",
        "daily_report": "群日报查询",
        "draw": "绘图",
        "edit": "改图",
        "snapshot": "拍照",
        "sticker": "发送表情",
    }
    if recalled:
        del labels["recall"]
    primary = {"draw": {"visual_generate_image"}, "edit": {"visual_edit_image"}, "sticker": {"visual_send_sticker"}}
    missing = [label for key, label in labels.items() if key in groups and not (active & primary.get(key, groups[key]))]
    if not missing:
        return ""
    return (
        "\n本轮无法使用"
        + "、".join(missing)
        + "。请明确说明该项无法完成，不编造结果，不承诺已执行，也不用其他工具代替。"
    )


def search_selected(ctx) -> bool:
    """Check the final selection before attaching request-scoped host or native search."""
    extra = ctx.extra
    if extra.get("_tool_profile") != "search" or not directed(ctx) or not valid_origin(ctx):
        return False
    private = bool(extra.get("is_private"))
    if not getattr(ctx, "sender_id", "") or any(extra.get(key) for key in (
        "_core_local_text", "_models_local_text", "speculative_prefetch",
        "_untrusted_media", "_group_video", "_outfit_request", "peek_mode", "no_learning", "at_all",
        "shared_moment_evidence_ids", "_local_catchup",
        "image_attachments", "reply_image_attachments", "image_blocked", "_vision_action", "_vision_bound",
    )):
        return False
    route = extra.get("routing") or {}
    if not recipient_matches(ctx):
        return False
    quote = str(extra.get("reply_text") or extra.get("reply_to_text") or "")
    event = extra.get("event")
    if (event is None or getattr(event, "event_kind", "message") != "message"
            or getattr(event, "unified_msg_origin", "") != ctx.umo or not callable(getattr(event, "get_sender_id", None))):
        return False
    if not re.fullmatch(r"[^:*\s]+:(?:GroupMessage|FriendMessage|PrivateMessage):[^:*\s]+", ctx.umo):
        return False
    _, kind, peer = ctx.umo.split(":")
    if private:
        if ctx.group_id or kind == "GroupMessage" or peer != ctx.sender_id or quote or extra.get("reply_to_id"):
            return False
    elif (kind != "GroupMessage" or not ctx.group_id or peer not in (ctx.group_id, f"{ctx.sender_id}_{ctx.group_id}")
          or not (extra.get("_vision_direct") or any(route.get(key) for key in (
              "explicit_mention", "vocative_mention", "explicit_reply_to_bot", "bot_is_addressee", "ongoing_bot_thread")))):
        return False
    return public_lookup(ctx.trigger_text, explicit=private) and requested_profiles(ctx.trigger_text, quote).keys() == {"search"}


def _reply_tools(context, ctx, text_takes_priority):
    if ctx.extra.get("_untrusted_media"):
        ctx.extra.update(_tool_profile="lean", _tool_count=0)
        return None, False
    profile, names = _subset(ctx, text_takes_priority)
    ranked = {}
    text = getattr(ctx, "trigger_text", "") or ""
    if names is not None and local_only(text, str(ctx.extra.get("reply_text") or "")):
        if hasattr(context, "kb_manager") or not directed(ctx):
            names.discard("astr_kb_search")
        if hasattr(ctx, "umo") and not valid_origin(ctx):
            names.clear()
    elif names is not None and not ctx.extra.get("_outfit_request") and possible_request(text):
        ranked = discover(ctx) if ctx.extra.get("tool_profile", "full") == "full" else {}
        if not ranked:
            # Scope and authorization failures must not redirect a private lookup to the web.
            names = names - SEARCH
            profile = "mixed" if names else "extension"
    omit = bool(text_takes_priority or ctx.extra.get("_omit_inspect") or profile == "wiki")
    if names is None and hasattr(context, "kb_manager"):
        groups = requested_profiles(text, ctx.extra.get("reply_text") or "")
        names = set().union(*groups.values())
    if ranked:
        candidates = (names - SEARCH) | ranked.keys()
        scoped = _resolve_tool_set(context, allow_names=candidates, omit_image_inspector=omit, declared=ranked)
        tools = bind_discovered(scoped, ranked, ctx)
        if any(tool.name in ranked for tool in getattr(tools, "tools", ())):
            names = candidates
            profile = "extension" if not names - ranked.keys() else "mixed"
        else:
            # A resource mismatch or failed write binding cannot switch to the web.
            if any(spec.resource_key or spec.access == "write" for _, (_, spec), _ in ranked.values()):
                names = names - SEARCH
                profile = "mixed" if names else "extension"
            tools = _resolve_tool_set(context, allow_names=names, omit_image_inspector=omit)
    else:
        tools = None if names == set() else _resolve_tool_set(context, allow_names=names, omit_image_inspector=omit)
    tools = _select_timers(tools, ctx, names)
    raw = getattr(tools, "tools", None)
    ctx.extra["_tool_profile"] = profile
    ctx.extra["_tool_count"] = len(raw) if isinstance(raw, list) else int(tools is not None)
    # A host without a registry still needs its multimodal loop for a native
    # non-local image. Local vision has its own guarded path in host_adapter.
    native_image = bool(
        profile == "inspect"
        and ctx.extra.get("image_attachments")
        and not ctx.extra.get("multi_speaker_ambient")
        and not ctx.extra.get("_local_vision")
        and not ctx.extra.get("_vision_bound")
        and not text_takes_priority
    )
    return tools, (tools is not None or names is None or native_image)


def list_tool_capabilities(context):
    """Safe panel snapshot. No callbacks, request data, schemas, descriptions or resource identifiers."""
    tools = _resolve_tool_set(context)
    active = {t.name: t for t in getattr(tools, "tools", ())}
    entries = get_hub().tool_capabilities.snapshot()
    rows = [
        dict(name=name, source="host", active=name in active or
             (name == "astr_kb_search" and callable(getattr(getattr(context, "kb_manager", None), "retrieve", None))),
             access="read", egress=egress, cost="medium", requires_authorization=True)
        for name, egress in (("astr_kb_search", "local"), ("memory_recall", "local"),
                             ("query_group_chronicle", "local"), ("query_group_social", "local"),
                             *((name, "external") for name in sorted(SEARCH & active.keys())))
    ]
    for name, (_, spec) in sorted(entries.items()):
        tool = active.get(name)
        ref = getattr(tool, "resource_ref", None)
        rows.append(dict(name=name, source="mcp" if spec.resource_key.startswith("mcp_servers/") else "extension",
                         active=tool is not None and getattr(ref, "key", "") == spec.resource_key,
                         access=spec.access, egress=spec.egress, cost=spec.cost,
                         requires_authorization=spec.access == "write" or spec.egress == "external" or spec.authorize is not None))
    return rows
