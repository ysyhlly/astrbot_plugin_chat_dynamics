"""Web handlers for the six-pack. Every mutation is explicit and audited."""
from __future__ import annotations

import asyncio
from typing import Any

from .. import scope
from ..sdk import model_profiles
from . import onboarding
from .group_affairs import affairs_summary
from .handbook import bind_handbook, handbook_summary
from .reply_tools import list_tool_capabilities
from .usage_policy import UsagePolicy


def _object(body):
    if not isinstance(body, dict):
        raise ValueError("请提交完整配置。")
    return body


def _commit(body, previous):
    payload = _object(body)
    if payload.get("confirm") is not True or payload.get("revision") != onboarding._digest(previous):
        raise ValueError("缺少确认或配置已变化，请刷新核对。")
    return payload


async def group_work(scheduler, query):
    umo = str((query or {}).get("umo", "") or "").strip()
    if not umo or scope.private_key(umo) or "*" in umo:
        raise ValueError("请指定已接管的群会话。")
    gid = scope.actual_group(umo)
    if not gid or not scope.can_participate(scheduler, gid, umo):
        raise ValueError("此群未接管或处于仅观察模式。")
    persona = await scheduler.affairs_persona(umo)
    args = dict(umo=umo, group_id=gid, persona_id=persona)
    affairs, handbook = await asyncio.gather(affairs_summary(scheduler, **args), handbook_summary(scheduler, **args))
    if not scope.can_participate(scheduler, gid, umo) or await scheduler.affairs_persona(umo) != persona:
        raise ValueError("群设置或角色已更改，请重新选择。")
    return {**args, "affairs": affairs, "handbook": handbook}


def _reviewer(_umo: str) -> bool:
    # AstrBot's /api/plug handler populates the request only after dashboard authentication.
    # In-process SDK callers and standalone dispatch do not have an authenticated viewer.
    try:
        from astrbot.api.web import request
        return bool(request.username and request.plugin_name == "astrbot_plugin_chat_dynamics"
                    and request.method == "POST" and request.path.endswith("/dynamics/core/handbook/review"))
    except (ImportError, AttributeError, RuntimeError, LookupError):
        return False


def bind_operations(host: Any) -> None:
    from .model_center import bind_models
    from .quality_sample import bind_quality
    bind_quality(host)
    host.authorize_handbook_review = _reviewer
    bind_handbook(host)
    scheduler, ctx = host.scheduler, host.context
    policy = UsagePolicy(host.token_store, ctx)
    host.usage_policy = policy
    policy.bind(host.hub.llm)
    model_profiles.bind_profiles(host.handle, host.store)
    bind_models(host)
    scheduler.launch_warnings = lambda: onboarding.diagnostics(scheduler, ctx)

    def load(**kwargs):
        result = onboarding.overview(host)
        try:
            result["tools"] = list_tool_capabilities(ctx)
        except (LookupError, AttributeError, TypeError, ValueError):
            result["tools"] = []
        return result

    def preview(body=None, **kwargs):
        return onboarding.plan(host, _object(body))

    def apply(body=None, **kwargs):
        onboarding.commit(host, _object(body))
        return load()

    def undo(body=None, **kwargs):
        onboarding.commit(host, _object(body), undo=True)
        return load()

    def local_models(**kwargs):
        profiles = model_profiles.get_profiles()
        return {"profiles": profiles, "revision": onboarding._digest(profiles)}

    def save_local(body=None, **kwargs):
        data = _commit(body, model_profiles.get_profiles())
        host.model_center.protect_profiles(data.get("profiles"))
        profiles = model_profiles.set_profiles(data.get("profiles"))
        if callable(reload_closure := getattr(scheduler, "reload_closure", None)):
            reload_closure()
        host.record_audit("admin", "core", "local_model_profiles", {"count": len(profiles)})
        return local_models()

    async def usage(query=None, **kwargs):
        key = str((query or {}).get("umo") or "").strip()
        if len(key) > 1024:
            raise ValueError("会话标识太长。")
        def snapshot():
            settings = policy.settings()
            return {"settings": settings, "revision": onboarding._digest(settings), "report": policy.report(key)}
        return await asyncio.to_thread(snapshot)

    async def save_usage(body=None, **kwargs):
        data = _commit(body, policy.settings())
        settings = policy.configure(_object(data.get("settings")))
        host.record_audit("admin", "core", "usage_policy", {
            "prices": len(settings["prices"]), "overrides": len(settings["overrides"]),
        })
        return await usage()

    async def work(query=None, **kwargs):
        return await group_work(scheduler, query)

    for method, part, fn, title in (
        ("GET", "launch", load, "检测模型、平台与工具"),
        ("POST", "launch/preview", preview, "预览接入选项"),
        ("POST", "launch/apply", apply, "确认接入方案"),
        ("POST", "launch/undo", undo, "撤销上次接入"),
        ("GET", "local-models", local_models, "查看本地模型档案"),
        ("POST", "local-models", save_local, "保存本地模型档案"),
        ("GET", "usage-policy", usage, "读取后台预算和费用统计"),
        ("POST", "usage-policy", save_usage, "更新后台预算和价目表"),
        ("GET", "group-work", work, "读取当前群的事务和资料概览"),
    ):
        host.handle.register_api(method, "/api/dynamics/core/" + part, fn, summary=title)
