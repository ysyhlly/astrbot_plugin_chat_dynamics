"""Revalidate a selected reply route after asynchronous preparation and admission."""
from __future__ import annotations

from contextvars import ContextVar

from ..sdk import model_profiles as profiles
from . import external_memory
from . import host_providers as hp
from .creator import Creator
from .host_knowledge import local_provider, remote_allowed
from .local_tasks import local_endpoint

_CURRENT = ContextVar("dynamics_reply_route", default=None)


def record_selection(ctx, pid, prov, persona_prompt, system_prompt, user_prompt):
    mc = getattr(prov, "model_config", None)
    configured = mc.get("model", "") if isinstance(mc, dict) else getattr(mc, "model", "")
    model = getattr(prov, "model_name", "") or configured or getattr(prov, "model", "")
    rollout = {"provider_id": pid, "model_name": str(model or "").strip()}
    if not ctx.extra.get("_vision_bound") and not ctx.extra.get("_untrusted_media"):
        rollout.update(persona_prompt=persona_prompt, system_prompt=system_prompt, user_prompt=user_prompt)
    ctx.extra["_rl_rollout"] = rollout


class StaleRoute(RuntimeError):
    """The pending prompt must not be dispatched or retried."""


def text_options(ctx, provider, pid, image_urls, *, restricted):
    """Bind media and retrieval results to this turn's selected destination."""
    options = {"image_urls": image_urls} if image_urls else {}
    if ctx.extra.get("_untrusted_media") or ctx.extra.get("_vision_bound") or restricted:
        if remote_allowed(ctx, provider, pid):
            options["pin_reply_provider"] = True
            if ctx.extra.get("_untrusted_media"):
                options["media_evidence"] = True
        else:
            options["local_only"] = True
    if ctx.extra.get("_core_local_text"):
        options["pin_local_endpoint"] = True
    return options


class ReplyRoute:
    def __init__(self, plugin, ctx):
        self.plugin = plugin
        self.ctx = ctx
        self.creator = Creator.resolve(getattr(plugin, "raw_config", {}), ctx)
        self.private = bool(ctx.extra.get("is_private")) or not ctx.group_id
        self.version = self.snapshot()
        self.pid, self.center_local, self.local, _, evidence_provider = self.version
        # The turn may have been waiting for the foreground budget.
        ctx.extra.update(_models_local_text=self.center_local, _core_local_text=self.local,
                         _remote_evidence_provider=evidence_provider or self.pid)
        self.provider = None
        self.selected = ""
        self.vision = False
        if self.pid and callable(getter := getattr(plugin.context, "get_provider_by_id", None)):
            try:
                provider = getter(self.pid)
            except Exception:
                provider = None
            if provider is not None:
                self.select(self.pid, provider, False)
            elif getattr(getattr(plugin.scheduler, "model_center", None), "state", {}).get("active"):
                raise StaleRoute("Selected service unavailable")

    def snapshot(self):
        sc = self.plugin.scheduler
        local = bool(sc.runtime_tuning.get("_models_local_text"))
        return (sc.resolve_reply_provider_id(is_private=self.private), local,
                local or (not self.private and bool(sc.runtime_tuning.get("core_local_text"))),
                self.plugin.handle.hub.llm.chat_generation,
                str(getattr(self.plugin, "raw_config", {}).get("remote_evidence_provider") or "").strip())

    def select(self, pid, provider, vision):
        if self.selected:
            self.check()
        self.selected, self.provider, self.vision = pid, provider, vision
        self.identity = self.fingerprint(provider)
        self.check()

    @staticmethod
    def fingerprint(provider):
        cfg = getattr(provider, "provider_config", None) or {}
        return (hp._provider_id_of(provider), hp._extract_provider_base_url(provider),
                str(getattr(getattr(provider, "client", None), "base_url", "")),
                str(getattr(provider, "model_name", "") or getattr(provider, "model", "")),
                tuple(str(cfg.get(k)) for k in ("model", "enable", "provider_source_id")) if isinstance(cfg, dict) else ())

    def check(self):
        if self.plugin.handle.disposed or self.version != self.snapshot():
            raise StaleRoute("Reply model plan changed")
        extra = self.ctx.extra
        initial = extra.get("_vision_tuning") or {}
        live_tuning = self.plugin.scheduler.runtime_tuning
        if extra.get("_untrusted_media") or extra.get("image_attachments") or extra.get("_vision_bound"):
            keys = ("media_privacy_strict", "media_understand_reply_enabled", "media_input_mode", "vision_provider")
            if any(initial[k] != live_tuning.get(k) for k in keys if k in initial):
                raise StaleRoute("Media policy changed during generation")
        if not self.selected:
            return
        try:
            getter = getattr(self.plugin.context, "get_provider_by_id", None)
            live = getter(self.selected) if callable(getter) else self.provider
            cfg = getattr(live, "provider_config", None)
            if (live is not self.provider or self.fingerprint(live) != self.identity
                    or isinstance(cfg, dict) and cfg.get("enable") is False):
                raise StaleRoute("Reply provider changed")
            if self.center_local or self.vision or (self.selected != profiles.DEFAULT_ID and profiles.profile(self.selected)):
                local_endpoint(live, provider_id=self.selected, vision=self.vision)
            if self.local and not local_provider(live):
                raise StaleRoute("Local reply route unavailable")
        except Exception as exc:
            raise StaleRoute("Reply provider no longer valid") from exc


async def validate_prompt(ctx=None, *, assembled=True):
    """Stale assembled prompts cannot be edited safely after host or agent transformations."""
    from .prefetch import validate_memory

    route = _CURRENT.get()
    if ctx is None and route is not None:
        ctx = route.ctx
    if ctx is not None and not await validate_memory(ctx) and assembled:
        raise StaleRoute("Memory changed before model dispatch")


async def dispatch(plugin, ctx, generate):
    token = None
    try:
        route = ReplyRoute(plugin, ctx)
        token = _CURRENT.set(route)
        cfg = plugin.scheduler.config
        creator = route.creator
        answer = await generate(
            plugin.context, plugin.handle.llm, ctx, configured_provider_id=route.pid,
            creator=creator,
            timeout=float(plugin.scheduler.runtime_tuning.get("reply_timeout", 60.0)),
            history_messages=int(getattr(cfg, "reply_history_messages", 30)),
            quote_max_chars=int(getattr(cfg, "quote_max_chars", 800)),
            host_history_messages=int(getattr(cfg, "host_history_messages", 20)),
        )
        return creator.redact(answer) if creator and answer else answer
    except StaleRoute:
        return ""
    finally:
        if token is not None:
            _CURRENT.reset(token)


async def recall_memory(ctx):
    route = _CURRENT.get()
    if route is None or not getattr(route.plugin, "raw_config", {}).get("external_memory"):
        return ""
    result = await external_memory.recall(route.plugin, ctx)
    route.check()
    if not result:
        return ""
    # Do not turn an answer based on an external summary into local evidence.
    ctx.extra["no_learning"] = True
    return route.creator.redact(result) if route.creator else result


def select(ctx, pid, provider):
    if (route := _CURRENT.get()) is not None:
        route.select(pid, provider, bool(ctx.extra.get("_vision_bound") and not ctx.extra.get("_untrusted_media")))


def check():
    if (route := _CURRENT.get()) is not None:
        route.check()


async def invoke_agent(agent, kwargs):
    # wait_for schedules a new task. The check must run in it, with no intervening await.
    await validate_prompt()
    check()
    return await agent(**kwargs)
