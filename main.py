"""Thin AstrBot Star entrypoint for Chat Dynamics v2 Core (Filter-First)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

from . import PLUGIN_ID, PLUGIN_VERSION
from .api import ASTRBOT_PLUGIN_NAME, CoreWebHost
from .defaults import DEFAULT_IDLE_TICK_INTERVAL
from .models import CoreConfig, ParticipationDecision
from .sdk import ReplyContext, register_extension
from .services import CoreDialogueScheduler, ingress, model_commands, reply_route, threadlm_route, turn_input
from .services import host_adapter as ha
from .services.autonomy_config import bind_autonomy_settings
from .services.command_guard import stop_command_event
from .services.commands import handle_dynamics_admin, handle_dynamics_stop, handle_qunjian_command, handle_qunjian_help
from .services.console_ops import _sync_runtime_tuning, load_full_core_config
from .services.image_context import INSPECT_IMAGES_TOOL_NAME, execute_inspect_recent_images
from .services.jev_adapter import load_closure_jev_evaluator
from .store import CoreSessionStore, RecentImageStore, TokenUsageStore

try:
    from astrbot.api import logger as astr_logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star

    _HAS_ASTRBOT = True
except ImportError:
    astr_logger = logging.getLogger("chat_dynamics")
    _HAS_ASTRBOT = False
    AstrMessageEvent = Any  # type: ignore[misc,assignment]
    Context = Any  # type: ignore[misc,assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None, config: Any = None) -> None:
            self.context, self.config = context, config or {}

    class _FallbackFilter:
        class EventMessageType:
            ALL = "ALL"
        event_message_type = staticmethod(lambda *_a, **_kw: (lambda fn: fn))
        command = staticmethod(lambda *_a, **_kw: (lambda fn: fn))
        llm_tool = staticmethod(lambda name="": (lambda fn: (setattr(fn, "_astrbot_llm_tool_name", name or fn.__name__) or fn)))

    filter = _FallbackFilter()  # type: ignore[assignment]


class ChatDynamicsPlugin(Star):
    """Core plugin: Filter-First group chat scheduling, chat commands, and SDK v2 host."""

    def __init__(
        self,
        context: Context,
        config: dict[str, Any] | None = None,
        *,
        data_dir: str | Path | None = None,
        idle_tick_interval: float = DEFAULT_IDLE_TICK_INTERVAL,
    ) -> None:
        super().__init__(context)
        self.context = context
        self.raw_config = dict(config or {})
        self.core_config = CoreConfig.from_mapping(self.raw_config)

        base_dir = Path(data_dir) if data_dir is not None else self._resolve_data_dir(context)
        self.store = CoreSessionStore(base_dir / "chat_dynamics.db")
        self.store.init()
        self.token_store = TokenUsageStore(self.store)
        self.image_store = RecentImageStore(self.store, cache_dir=base_dir / "image_cache")
        self.handle = register_extension(
            PLUGIN_ID, PLUGIN_VERSION, title="群间 · Chat Dynamics",
            description="群间核心对话调度引擎与 SDK v2 宿主", official=True, api_prefix="/api/dynamics/core",
        )
        self.handle.hub.llm.set_usage_listener(self.token_store.record)
        self.scheduler = CoreDialogueScheduler(
            handle=self.handle, config=self.core_config, store=self.store, image_store=self.image_store,
            reply_generator=self._generate_host_reply, segment_sender=self._send_host_segment,
        )
        ha.bind_host_llm_gateway(self.context, self.handle.llm, lambda: self.scheduler.config, budget=self.scheduler.budget, get_tuning=lambda: self.scheduler.runtime_tuning)
        ha.bind_host_jev_evaluator(self.context, self.scheduler.decider, lambda: self.scheduler.config, usage_recorder=self.token_store.record)
        self.scheduler.reload_closure = lambda: self.scheduler.decider.bind_closure_jev_evaluator(load_closure_jev_evaluator(base_dir, context))
        self.scheduler.autonomy_base = {k: v for k, v in self.raw_config.items() if k.startswith(("autonomy_", "media_")) or k == "core_local_text"}
        effective = load_full_core_config(self.scheduler)
        bind_autonomy_settings(self.scheduler, config, effective)
        _sync_runtime_tuning(self.scheduler, effective)
        astr_logger.info(f"Natural group dialogue active personas={len(self.scheduler.runtime_tuning.get('natural_dialogue_personas', []))}")
        self.web_host = CoreWebHost(handle=self.handle, scheduler=self.scheduler, store=self.store, context=context, token_store=self.token_store)
        self.scheduler.reload_closure()
        ingress.bind(self)
        self.web_host.mount_on_astrbot(context)
        self._idle_interval, self._idle_task = max(0.01, float(idle_tick_interval)), None
        self._waiting_for_host = hasattr(filter, "on_astrbot_loaded") and ingress.host_starting(context)
        self._start_idle_pump()
        cfg = self.scheduler.config
        if cfg.enable and not cfg.takeover_all and not cfg.takeover_groups and not cfg.private_chat_enabled:
            astr_logger.info("群间核心已启用但当前未配置任何接管群/私聊范围；可在群内发送 /dynamics on 或在控制面板开启接管。")

    async def initialize(self) -> None:
        self._start_idle_pump()
        await threadlm_route.warm(self.scheduler, astr_logger)

    @staticmethod
    def _resolve_data_dir(context: Any) -> Path:
        with contextlib.suppress(Exception):
            from astrbot.api.star import StarTools

            if callable(get_dir := getattr(StarTools, "get_data_dir", None)):
                return Path(get_dir(ASTRBOT_PLUGIN_NAME))
        with contextlib.suppress(Exception):
            if callable(getter := getattr(context, "get_data_dir", None)):
                return Path(getter()) / PLUGIN_ID
        return Path.cwd() / "data" / PLUGIN_ID

    @getattr(filter, "on_astrbot_loaded", lambda: lambda fn: fn)()
    async def on_host_ready(self) -> None:
        """A cold AstrBot boot loads plugins before providers, unlike a live plugin reload."""
        self._waiting_for_host = False
        self._start_idle_pump()

    def _start_idle_pump(self) -> None:
        if self._waiting_for_host or self.handle.disposed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = loop.create_task(self._idle_loop(), name="chat-dynamics-idle")

    async def _idle_loop(self) -> None:
        first_delay = min(3.0, self._idle_interval)
        while True:
            await asyncio.sleep(first_delay)
            first_delay = self._idle_interval
            try:
                persona_id, _ = await ha.resolve_persona(self.context, "")
                await self.scheduler.tick_idle(default_persona_id=persona_id or "default")
                await ingress.idle_tick(self.scheduler)
                if getattr(self, "web_host", None) is not None and getattr(self.web_host, "autonomy", None) is not None:
                    self.web_host.autonomy.kick(default_persona_id=persona_id or "default")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                astr_logger.warning("Idle tick failed: %s", exc)

    async def _generate_host_reply(self, ctx: ReplyContext, _decision: ParticipationDecision) -> str:
        return await reply_route.dispatch(self, ctx, ha.generate_host_reply)

    async def _send_host_segment(self, umo: str, _group_id: str, text: str, meta: dict[str, Any]) -> list[str]:
        d = meta if isinstance(meta, dict) else {}
        return await ha.send_segment_with_attachments(self.context, umo, text, d.get("attachments"), reply_to_msg_id=str(d.get("reply_to_msg_id") or ""))

    @staticmethod
    async def _reply_plain(event: Any, text: str) -> Any:
        ha.suppress_native_llm(event, allow_stop_fallback=False)
        plain_fn = getattr(event, "plain_result", None)
        return plain_fn(text) if callable(plain_fn) else text

    @filter.command("群间")
    async def cmd_qunjian(self, event: AstrMessageEvent, subcommand: str = "") -> Any:
        """查看群间状态卡或管理员自检报告（/群间 [自检]）。"""
        reply = await handle_qunjian_command(self.scheduler, self.token_store, event, subcommand, plugin=self)
        yield await self._reply_plain(event, reply)
        stop_command_event(event)

    @filter.command("群间模型")
    async def cmd_models(self, event: AstrMessageEvent) -> Any:
        """管理员查看、预览、确认或回滚模型方案。"""
        if result := model_commands.command(self, event):
            yield await self._reply_plain(event, result)
            stop_command_event(event)

    @filter.command("群间偏好")
    async def cmd_preferences(self, event: AstrMessageEvent) -> Any:
        """查看或修改本人在本会话的互动偏好。"""
        if result := await ingress.command(self, event, "群间偏好"):
            yield await self._reply_plain(event, result)
            stop_command_event(event)

    @filter.command("群资料")
    async def cmd_handbook(self, event: AstrMessageEvent) -> Any:
        """查阅或按权限维护本群已确认的资料。"""
        if result := await ingress.command(self, event, "群资料"):
            yield await self._reply_plain(event, result)
            stop_command_event(event)

    @filter.command("群事务")
    async def cmd_affairs(self, event: AstrMessageEvent) -> Any:
        """创建或参与群活动、投票、接龙和待办。"""
        if result := await ingress.command(self, event, "群事务"):
            yield await self._reply_plain(event, result)
            stop_command_event(event)

    @filter.command("群间帮助")
    async def cmd_qunjian_help(self, event: AstrMessageEvent) -> Any:
        """查看群间帮助与指令说明。"""
        yield await self._reply_plain(event, await handle_qunjian_help(self.scheduler, event))
        stop_command_event(event)

    @filter.command("dynamics_stop")
    async def cmd_dynamics_stop(self, event: AstrMessageEvent) -> Any:
        """停止当前成员尚未发送的待发队列。"""
        if result := await handle_dynamics_stop(self.scheduler, event):
            yield await self._reply_plain(event, result)
        stop_command_event(event)
    @filter.command("dynamics")
    async def cmd_dynamics(self, event: AstrMessageEvent, action: str = "status", param: str = "") -> Any:
        """管理员指令：/dynamics status|why|on|off|presence|shadow|cool|uncool|reset。"""
        yield await self._reply_plain(event, await handle_dynamics_admin(self.scheduler, self.token_store, event, action, param))
        stop_command_event(event)

    @filter.llm_tool(name=INSPECT_IMAGES_TOOL_NAME)
    async def inspect_recent_images(self, event: AstrMessageEvent, image_ids: list[str] | None = None, sender_name: str = "", limit: int = 2) -> Any:
        """查看当前群聊/私聊中未自动附带的近期历史图片原图（只读）。

        Args:
            image_ids(array): 可选，上文 [图片 id=...] 中标出的图片 ID 列表。
            sender_name(string): 可选，按发言人昵称或 QQ 号筛选近期图片。
            limit(number): 返回图片张数上限（1-4，默认 2）。
        """
        return await execute_inspect_recent_images(self.scheduler, self.image_store, event, image_ids=image_ids, sender_name=sender_name, limit=limit)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=turn_input.BEFORE_EMPTY_MENTION)
    async def prepare_empty_mention(self, event: AstrMessageEvent) -> None:
        turn_input.quiet_empty_mention(self.scheduler, event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent) -> None:
        await ingress.ingest(self, event)

    async def terminate(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
        self._idle_task = None
        await self.web_host.autonomy.close()
        self.web_host.unmount()
        self.web_host.usage_policy.close()
        self.handle.hub.llm.set_usage_listener(None)
        await self.scheduler.close()
        self.handle.hub.llm.unbind_all()
        self.handle.dispose()
        self.store.close()
