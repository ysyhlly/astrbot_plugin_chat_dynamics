"""Local intent matching for declared tools. Never execute raw plugin handlers."""

from __future__ import annotations

import copy
import inspect
import re

from ..sdk import ToolScope, get_hub
from .group_interaction import SOFT_BOUNDARY, STOP
from .tool_requests import (
    _ACTIONS,
    _DENIAL,
    _DISCUSSION,
    _NARRATIVE,
    KNOWLEDGE,
    RECALL,
    REMINDER_CREATE,
    REMINDER_MANAGE,
    SEARCH,
    STEAM,
    WORLD,
    local_only,
    request_clauses,
)

_RESERVED = set().union(KNOWLEDGE, RECALL, SEARCH, STEAM, WORLD, REMINDER_CREATE, REMINDER_MANAGE,
                        *(names for _, _, names in _ACTIONS),
                        {"query_weather", "wiki_search", "wiki_list_sources", "wiki_get_page", "inspect_recent_images"})
_READ = re.compile(r"查|搜|找|看看|查看|列出|读取|检索|获取|查询|多少|几时|多久|到哪|有什么|有没有|请问|帮我看|^(?:get|find|list|search|show|lookup)\b", re.I)
_PREFIX = re.compile(r"^(?:请你?|帮我|替我|麻烦你?|给我|现在|使用|用|调用|直接|一下|联网|上网|\s)*")
_EXTERNAL = re.compile(r"联网|上网|外部查询|在线查询|通过外部|外发")
_VETO = re.compile(r"算了|停下|住手|取消操作|停止|先等等|当我没说|别了|撤回|不用了|不要了|怎么|如何|教程|假如|如果|据说|让你|让他|让她|帮他|帮她|他帮我|她帮我|有人|别人|他说|她说")
_ALIASES = (("快递", "包裹", "物流", "运单"), ("航班", "飞机班次"), ("库存", "存货"), ("汇率", "外汇牌价"),
            ("列车", "火车", "高铁"), ("翻译", "译成"), ("日历", "日程表"))


def stopped(ctx):
    text = getattr(ctx, "trigger_text", "") or ""
    decision = ctx.extra.get("decision") or {}
    action = decision.get("action") if isinstance(decision, dict) else getattr(decision, "action", "")
    return bool(action in ("close", "ignore") or STOP.search(text) or SOFT_BOUNDARY.search(text)
                or "[系统唤醒]" in text or ctx.extra.get("stop_requested"))


def directed(ctx):
    return not stopped(ctx) and not any(ctx.extra.get(k) for k in (
        "_vision_bound", "_vision_ambient", "allow_ambient_skip", "multi_speaker_ambient",
    )) and ctx.extra.get("_vision_direct") is not False


def scope_matches(scope, event):
    if event is None:
        return True
    try:
        return (getattr(event, "unified_msg_origin", scope.umo) == scope.umo
                and (not scope.sender_id or str(getattr(event, "get_sender_id", lambda: scope.sender_id)()) == scope.sender_id))
    except Exception:
        return False


def _permitted(spec, scope, args):
    if not scope.umo or (spec.access == "write" or spec.egress == "external") and not scope.sender_id:
        return False
    if spec.authorize is None and (spec.access == "write" or spec.egress == "external"):
        return False
    try:
        for check, params in ((spec.authorize, (scope, args)), (spec.available, (scope,))):
            if check is not None:
                result = check(*params)
                if inspect.iscoroutine(result):
                    result.close()
                if result is not True:
                    return False
        return True
    except Exception:
        return False


def _normalized(value):
    value = value.lower()
    for terms in _ALIASES:
        for synonym in terms[1:]:
            value = value.replace(synonym, terms[0])
    return value


def _score(spec, clause):
    if _NARRATIVE.search(clause) or _DISCUSSION.search(clause) or _VETO.search(clause):
        return 0
    if spec.access == "write":
        command = clause[_PREFIX.match(clause).end():]
        if not command.startswith(spec.operations) or re.search(r"了吗|过吗|方法|功能|步骤|可以吗|了$", command):
            return 0
    elif not _READ.search(clause):
        return 0
    value = _normalized(clause)
    hits = [term for term in spec.keywords if _normalized(term) in value]
    if not hits:
        return 0
    # Intent and domain are mandatory. Shared phrases only rank candidates.
    hints = _normalized(" ".join((spec.purpose, spec.description, *spec.examples))[:2048])
    overlap = len({value[i:i+2] for i in range(len(value)-1) if value[i:i+2] in hints})
    return 10 * len(hits) + min(9, overlap)


def candidates(text):
    if _DENIAL.search(text) or _VETO.search(text):
        return []
    return [c for c in request_clauses(text) if not _NARRATIVE.search(c) and not _DISCUSSION.search(c)]


def possible_request(text):
    entries = get_hub().tool_capabilities.snapshot()
    return bool(entries and any(_score(spec, clause) for clause in candidates(text)
                                for name, (_, spec) in entries.items() if name not in _RESERVED))


def discover(ctx):
    entries = get_hub().tool_capabilities.snapshot()
    if not entries or not directed(ctx) or local_only(ctx.trigger_text, ctx.extra.get("reply_text") or ""):
        return {}
    clauses = candidates(ctx.trigger_text)
    if not clauses:
        return {}
    scope = ToolScope(getattr(ctx, "umo", ""), getattr(ctx, "sender_id", ""), getattr(ctx, "group_id", ""), "，".join(clauses))
    if not scope_matches(scope, ctx.extra.get("event")):
        return {}
    ranked = {}
    for name, entry in entries.items():
        _, spec = entry
        if name in _RESERVED:
            continue
        score = max((_score(spec, clause) for clause in clauses
                     if spec.egress == "local" or _EXTERNAL.search(clause)), default=0)
        if score and _permitted(spec, scope, None):
            ranked[name] = ((-score, ("low", "medium", "high").index(spec.cost), name), entry, scope)
    return ranked


def _bind(tool, entry, scope, ctx):
    _, spec = entry
    original = getattr(tool, "call", None)
    ref = getattr(tool, "resource_ref", None)
    if getattr(ref, "key", "") != spec.resource_key:
        return None
    if not callable(original) or getattr(tool, "handler", None) is not None or getattr(tool, "is_background_task", False):
        return None
    scoped = copy.copy(tool)
    if scoped is tool:
        return None
    used = False
    event = ctx.extra.get("event")
    request = ctx.trigger_text

    async def call(context, **kwargs):
        nonlocal used
        actual = getattr(getattr(context, "context", None), "event", event)
        if (used or not directed(ctx) or ctx.trigger_text != request or not getattr(tool, "active", True)
                or ctx.extra.get("event") is not event or getattr(ctx, "group_id", "") != scope.group_id
                or local_only(request, ctx.extra.get("reply_text") or "")
                or (event is not None and actual is not event) or not scope_matches(scope, actual)
                or ctx.umo != scope.umo or getattr(ctx, "sender_id", "") != scope.sender_id
                or get_hub().tool_capabilities.snapshot().get(spec.name) is not entry
                or not _permitted(spec, scope, copy.deepcopy(kwargs))):
            return "未执行，工具不可用或当前请求未获授权。"
        used = spec.access == "write"
        return await original(context, **kwargs)

    scoped.call = call
    return scoped


def bind_discovered(tools, ranked, ctx):
    if not tools or not ranked:
        return tools
    selected = [t for t in tools.tools if t.name not in ranked and t.name not in SEARCH]
    for tool in sorted((t for t in tools.tools if t.name in ranked), key=lambda t: ranked[t.name][0]):
        try:
            bound = _bind(tool, *ranked[tool.name][1:], ctx)
        except (AttributeError, ValueError, TypeError, copy.Error):
            continue
        if bound is not None:
            selected.append(bound)
            break
    if not selected:
        return None
    selected.sort(key=lambda t: t.name)
    try:
        return type(tools)(tools=selected)
    except TypeError:
        return type(tools)(selected)


async def preflight(tools, host, ctx):
    """Check the host's own resource ACL before sending a schema to the model."""
    if not tools or ctx.extra.get("_tool_profile") not in {"extension", "mixed"}:
        return tools
    entries = get_hub().tool_capabilities.snapshot()
    kept = []
    for tool in tools.tools:
        check = getattr(tool, "check_permission", None)
        if tool.name in entries and callable(check):
            try:
                from types import SimpleNamespace

                context = SimpleNamespace(context=SimpleNamespace(context=host, event=ctx.extra.get("event")))
                result = check(context)
                if inspect.isawaitable(result):
                    result = await result
                if result is not None:
                    continue
            except Exception:
                continue
        kept.append(tool)
    if len(kept) == len(tools.tools):
        return tools
    ctx.extra["_tool_count"] = len(kept)
    return type(tools)(kept) if kept else None
