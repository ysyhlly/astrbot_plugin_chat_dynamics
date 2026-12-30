"""Scoped member commands, group workflows and the filter-first ingress."""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from typing import Any

from ..sdk.member_preferences import MemberControls
from . import host_adapter as ha
from . import media_intake, turn_input
from .command_guard import is_command_event, resolve_display_text, stop_command_event
from .debounce import match_bot_call
from .group_affairs import handle_affairs, tick_affairs
from .group_affairs_input import direct
from .group_affairs_rules import normalize as normalize_affairs
from .handbook import handle_handbook
from .outreach_identity import current_account

logger = logging.getLogger(__name__)
_LABELS = {"记忆": "remember", "群史": "chronicle", "主动": "proactive", "游戏通知": "steam", "简短": "brief"}
_REQUESTS = {
    "不要主动找我聊天": ("proactive", False), "别主动找我聊天": ("proactive", False),
    "可以主动找我聊天": ("proactive", True), "不要主动找我": ("proactive", False),
    "不要记录我的个人经历": ("remember", False), "不要记住我的发言": ("remember", False),
    "不要把我写进群史": ("chronicle", False), "别把我写进群史": ("chronicle", False),
    "回复我时简短一点": ("brief", True), "以后回复我简短一点": ("brief", True),
    "不要给我发送游戏上线提醒": ("steam", False), "不要推送我的游戏动态": ("steam", False),
}
_VIEW = {"你记得我的哪些事情", "你记得我什么", "查看你目前记得我的哪些事情", "我的记忆"}


def host_starting(context: Any) -> bool:
    """A running host normally already has providers or an initialized platform."""
    manager = getattr(context, "provider_manager", None)
    registry = getattr(manager, "inst_map", None)
    platforms = getattr(getattr(context, "platform_manager", None), "platform_insts", None)
    return (isinstance(registry, dict) and not registry and not platforms
            and getattr(manager, "_mcp_init_task", None) is None)


def bind(plugin: Any) -> None:
    async def persona(umo: str) -> str:
        return (await ha.resolve_persona(plugin.context, umo))[0] or "default"

    plugin.scheduler.affairs_persona = persona
    plugin.scheduler.outreach_account = lambda umo, known: current_account(plugin.context, umo, known)
    plugin.scheduler.member_controls = MemberControls(plugin.handle, plugin.store)


def _clean(text):
    return text.strip().rstrip("！!。？? ").removeprefix("请").strip()


async def preferences(scheduler, umo: str, user: str, arg: str, message_id: str = "") -> str:
    if not user or not umo:
        return "无法确认当前身份或会话，偏好未更改。"
    source = scheduler.member_controls
    arg = _clean(arg)
    if arg in _VIEW:
        summary = getattr(scheduler.hub, "_member_summary", None)
        if not summary or summary[0].disposed:
            return "群间记忆当前不可用。"
        persona = await scheduler.affairs_persona(umo)
        return await asyncio.to_thread(summary[1], umo, user, persona)
    change = _REQUESTS.get(arg)
    if not change and (m := re.fullmatch(r"(记忆|群史|主动|简短|游戏通知|Steam通知)\s*(开启|开|关闭|关)", arg, re.I)):
        change = (_LABELS.get(m[1], "steam"), m[2].startswith("开"))
    if change:
        key, state = change
        try:
            if not await asyncio.to_thread(source.apply_message, umo, user, message_id, {key: state}):
                return ""
        except ValueError as exc:
            return str(exc)
        label = next(k for k, v in _LABELS.items() if v == key)
        note = ""
        if key == "remember" and not state:
            note = " 新发言不再存为长期证据，已存资料不删除。如需隐藏旧资料，使用 /隐私隐藏。"
        if state and key == "chronicle" and not source.read(umo, user)["remember"]:
            note = " 记忆仍然关闭，暂不写入群史。"
        if key == "steam" and not state:
            note = " 停止在本会话推送你的游戏动态。其他人的群消息仍可见。"
        return f"本会话已{'开启' if state else '关闭'}你的「{label}」。{note}"
    current = source.read(umo, user)
    lines = [f"{k} {'开' if current[v] else '关'}" for k, v in _LABELS.items()]
    return "我的会话偏好\n" + " · ".join(lines) + "\n/群间偏好 记忆 关（可替换为上方任一项与开或关）\n/群间偏好 我的记忆"


async def command(plugin, event, name):
    scheduler = plugin.scheduler
    gid = str(event.get_group_id() or "").strip()
    user = str(event.get_sender_id() or "").strip()
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if not user or not umo or str(getattr(event, "get_self_id", lambda: "")()) == user:
        return None
    if (not scheduler.config.is_scope_enabled(gid, is_private=not gid, umo=umo)
            or scheduler.is_shadow_mode_for(gid, umo=umo)):
        return None
    if media_intake.has_media(event):
        return "请用单独一条文字消息发送指令。"
    raw = str(getattr(event, "message_str", "") or "").strip()
    arg = raw.partition(name)[2].strip()
    if name == "群间偏好":
        if not direct(event, arg, True, (), name):
            return "请单独发一条本人的文字指令。"
        fields = ha.extract_event_fields(event, bot_id=str(getattr(event, "get_self_id", lambda: "")()), is_private=not gid)
        return await preferences(scheduler, umo, user, arg, fields["msg_id"])
    if not gid:
        return f"请在原群里使用 /{name}。"
    if name == "群资料":
        return (await handle_handbook(scheduler, event, arg, command=True)) or "没有找到可见的本群资料，请使用 /群资料 帮助。"
    return await handle_affairs(scheduler, event, arg, command=True)


async def direct_input(plugin, event, text, fields, user, bot, umo, private):
    """Only act on the sender's own explicit, directed speech, never media or quotes."""
    if not user or not umo or fields["reply_to_id"] or not text or len(text) > 400:
        return False
    mentions = set(fields["mentioned_users"])
    if mentions - {bot} or (fields.get("at_all") and bot not in mentions):
        return False
    voice = match_bot_call(text, plugin.scheduler.config.bot_names) if not private else ""
    if not private and not (bot in mentions or voice):
        return False
    query = text.strip()
    if voice and isinstance(voice, str) and query.casefold().startswith(voice.casefold()):
        query = query[len(voice):].lstrip("，,、:： ")
    if bot in mentions:
        query = re.sub(r"^@\S+\s+", "", query, count=1)
    key = _clean(query)
    if not callable(getattr(event, "send", None)):
        return False
    if key not in _REQUESTS and key not in _VIEW and (private or not normalize_affairs(query, False)):
        if private:
            return False
        response = await handle_handbook(plugin.scheduler, event, query, command=False)
        if not response:
            return False
    elif key in _REQUESTS or key in _VIEW:
        if not direct(event, query, False, plugin.scheduler.config.bot_names, "群间偏好"):
            return False
        response = await preferences(plugin.scheduler, umo, user, key, fields.get("msg_id", ""))
    else:
        response = await handle_affairs(plugin.scheduler, event, query)
    ha.suppress_native_llm(event, allow_stop_fallback=False)
    stop_command_event(event)
    if response:
        result = event.send(await plugin._reply_plain(event, response))
        if inspect.isawaitable(result):
            await result
    return True


async def idle_tick(scheduler):
    try:
        await tick_affairs(scheduler, time.time())
    except Exception:
        logger.exception("Group affairs tick failed")


async def ingest(self: Any, event: Any) -> None:
    self._waiting_for_host = False
    self._start_idle_pump()
    is_stopped_fn = getattr(event, "is_stopped", None)
    if callable(is_stopped_fn) and is_stopped_fn():
        return
    group_id = str((event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "") or "").strip()
    is_private = not bool(group_id)
    umo = str(getattr(event, "unified_msg_origin", "") or (f"group:{group_id}" if group_id else ""))
    scope_enabled = self.scheduler.config.is_scope_enabled(group_id, is_private=is_private, umo=umo)
    prefix = str(self.scheduler.runtime_tuning.get("command_prefix") or "/")
    if is_command_event(event, context=self.context, command_prefix=prefix):
        if scope_enabled and not self.scheduler.is_shadow_mode_for(group_id, umo=umo):
            ha.suppress_native_llm(event, allow_stop_fallback=False)
        return
    if not scope_enabled:
        return
    bot_id = str((event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "bot") or "bot").strip()
    user_id = str((event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "") or "").strip()
    if user_id and bot_id and user_id == bot_id:
        return
    umo = umo or f"private:{user_id}"
    fields = ha.extract_event_fields(event, bot_id=bot_id, is_private=is_private)
    text = turn_input.sender_words(resolve_display_text(event), fields["reply_to_id"])
    shadow = self.scheduler.is_shadow_mode_for(group_id, umo=umo)
    generation = self.scheduler.debounce.generation(umo)
    try:
        self.web_host.usage_policy.note_message(umo, fields["msg_id"])
    except Exception:
        logger.warning("Message metering unavailable", exc_info=True)
    if not shadow and not media_intake.has_media(event) and await direct_input(self, event, text, fields, user_id, bot_id, umo, is_private):
        return
    if not shadow and self.scheduler.runtime_tuning.get("media_input_mode", "off") != "off":
        text, fields = await media_intake.prepare(self.context, self.scheduler, event, fields, text,
                                     umo=umo, group_id=group_id, user_id=user_id)
    if not text and fields["reply_image_attachments"]:
        text = "[图片]"
    if not text and not fields["image_attachments"]:
        return
    shadow = shadow or self.scheduler.is_shadow_mode_for(group_id, umo=umo)
    if not shadow:
        ha.protect_host_event(event, self.scheduler.runtime_tuning)
        ha.suppress_native_llm(event, allow_stop_fallback=is_private or bool(bot_id and bot_id in fields["mentioned_users"]))
    raw_name = event.get_sender_name() if callable(getattr(event, "get_sender_name", None)) else ""
    sender_name = str(raw_name or user_id).strip()
    persona_id, persona_prompt = await ha.resolve_persona(self.context, umo)
    meta: dict[str, Any] = {"mentioned_ids": list(fields["mentioned_users"])}
    if fields.get("_inferred_quote_wake"):
        meta["_inferred_quote_wake"] = True
    for rkey in ("at_all", "image_attachments", "reply_image_attachments", "reply_sender_id", "reply_sender_name", "reply_text", "reply_to_sender_id", "reply_to_sender_name", "reply_to_text"):
        if fields.get(rkey):
            meta[rkey] = fields[rkey]
    await self.scheduler.ingest_message(
        umo=umo, group_id=group_id, user_id=user_id, sender_name=sender_name, text=text,
        msg_id=fields["msg_id"], reply_to_id=fields["reply_to_id"], mentioned_users=fields["mentioned_users"],
        persona_id=persona_id, persona_prompt=persona_prompt if persona_id is not None else None, bot_id=bot_id, is_private=is_private, event=event,
        dispatch_async=True, metadata=meta or None, observe_only=shadow, session_generation=generation,
    )
