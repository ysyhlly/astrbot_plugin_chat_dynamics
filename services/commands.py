"""Chat commands (/群间, /群间帮助, /dynamics, /dynamics_stop) and Commands/LLM-Tools catalog."""

from __future__ import annotations

import math
import time
from typing import Any

from .. import scope
from ..store import TokenUsageStore
from . import external_memory
from .admin_ops import build_health_snapshot, load_group_profiles, save_group_profile, toggle_group_scope
from .debounce import ROOM_SLOT_KEY
from .scheduler import CoreDialogueScheduler

_PRESENCE_ALIASES = {"隐身": "ghost", "安静": "ghost", "懂事": "sensible", "自然": "sensible", "活跃": "lively"}
_PRESENCE_LABELS = {"ghost": "隐身 (ghost)", "sensible": "懂事 (sensible)", "lively": "活跃 (lively)"}
_VIBE_LABELS = {"fast_banter": "热闹接梗", "serious_inquiry": "认真讨论", "chill_fade": "轻松闲聊"}
_ACTION_ALIASES = {
    "状态": "status", "监控": "status", "排障": "why", "原因": "why",
    "开启": "on", "开": "on", "启用": "on", "关闭": "off", "暂停": "off", "关": "off",
    "分寸": "presence", "存在感": "presence", "观察": "shadow",
    "冷却": "cool", "解冷": "uncool", "解除冷却": "uncool", "重置": "reset", "帮助": "help",
}

_OFFICIAL_COMMANDS: dict[str, list[dict[str, Any]]] = {
    "chat_dynamics": [
        {"command": "/群间", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群间 [自检|帮助]", "description": "查看群间生态状态卡；管理员加「自检」输出健康诊断"},
        {"command": "/群间模型", "plugin_id": "chat_dynamics", "permission": "admin", "usage": "/群间模型 [状态|方案|切换|回滚]", "description": "预览、确认或撤销系列模型方案"},
        {"command": "/群间偏好", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群间偏好 [项目 开|关]", "description": "本人在此会话的记忆、群史、主动互动、游戏通知与回复偏好"},
        {"command": "/群资料", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群资料 [帮助|查询|投稿]", "description": "查阅本群已核准的群规、公告和常见问题"},
        {"command": "/群事务", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群事务 [帮助|列表|创建|查看]", "description": "投票、活动、报名候补、接龙、协作待办与值日"},
        {"command": "/群间帮助", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/群间帮助", "description": "查看群间功能与已加载扩展指令说明"},
        {"command": "/dynamics_stop", "plugin_id": "chat_dynamics", "permission": "all", "usage": "/dynamics_stop", "description": "停止自己尚未发出的碎发队列或正在发送的分段回复"},
        {"command": "/dynamics", "plugin_id": "chat_dynamics", "permission": "admin", "usage": "/dynamics status|why|on|off|presence|shadow|cool|uncool|reset|autonomy", "description": "群聊调度管理（状态监控、排障透镜、开关接管、分寸、冷却、重置、自主模式）"},
    ],
    "dynamics_memory": [
        {"command": "/记忆", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/记忆", "description": "查看本群长期记忆与召回状态"},
        {"command": "/搜索记忆", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/搜索记忆 <关键词>", "description": "按关键词检索本群长期记忆"},
        {"command": "/遗忘", "plugin_id": "dynamics_memory", "permission": "admin", "usage": "/遗忘 <关键词|ID>", "description": "归档或移除指定长期记忆条目"},
        {"command": "/学习状态", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/学习状态", "description": "查看社交与表达学习特征及待审核队列"},
        {"command": "/关系图", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/关系图", "description": "渲染本群成员 2D QQ 头像社交关系图"},
        {"command": "/补课", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/补课 [时长] [话题]", "description": "按讨论查阅错过的消息、提及和决定"},
        {"command": "/事件线", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/事件线 话题", "description": "追踪事件变化及群内来源"},
        {"command": "/群史", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/群史", "description": "查看本群史记卷册与重大事件"},
        {"command": "/小传", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/小传 [成员]", "description": "查看群成员人物小传与列传"},
        {"command": "/群梗", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/群梗", "description": "查看本群文化词典与流行群梗"},
        {"command": "/那年今日", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/那年今日", "description": "回顾历史同期群聊事件"},
        {"command": "/隐私隐藏", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/隐私隐藏 [事件ID]", "description": "从群史展示中隐藏自己或指定事件"},
        {"command": "/隐私恢复", "plugin_id": "dynamics_memory", "permission": "all", "usage": "/隐私恢复 [事件ID]", "description": "恢复已隐藏的群史展示"},
    ],
    "dynamics_world": [
        {"command": "/小屋", "plugin_id": "dynamics_world", "permission": "all", "usage": "/小屋", "description": "查看角色小屋功能与互动指令说明"},
        {"command": "/世界手账", "plugin_id": "dynamics_world", "permission": "all", "usage": "/世界手账", "description": "查看角色时钟、今日日程与近期手账"},
        {"command": "/随手拍", "plugin_id": "dynamics_world", "permission": "all", "usage": "/随手拍 [画面提示]", "description": "拍摄角色当前日常场景的随手拍照片"},
        {"command": "/投递", "plugin_id": "dynamics_world", "permission": "all", "usage": "/投递 <内容>", "description": "向角色小屋信箱投递留言或信物"},
        {"command": "/浇水", "plugin_id": "dynamics_world", "permission": "all", "usage": "/浇水", "description": "给角色院落花园浇水互动"},
        {"command": "/书架", "plugin_id": "dynamics_world", "permission": "all", "usage": "/书架", "description": "浏览角色书架、在读书籍与原创作品"},
        {"command": "/探访", "plugin_id": "dynamics_world", "permission": "all", "usage": "/探访", "description": "拜访角色小屋或查看邻居居民动态"},
        {"command": "/安利", "plugin_id": "dynamics_world", "permission": "all", "usage": "/安利 <链接|作品>", "description": "向角色推荐文章、书籍或视频见闻"},
        {"command": "/见闻退订", "plugin_id": "dynamics_world", "permission": "all", "usage": "/见闻退订", "description": "退订本群的外部见闻自动推送"},
        {"command": "/见闻恢复", "plugin_id": "dynamics_world", "permission": "all", "usage": "/见闻恢复", "description": "恢复本群的外部见闻自动推送"},
        {"command": "/共读进度", "plugin_id": "dynamics_world", "permission": "all", "usage": "/共读进度", "description": "查看或推进角色当前共读进度"},
        {"command": "/群间世界", "plugin_id": "dynamics_world", "permission": "admin", "usage": "/群间世界 [状态|推进|角色卡]", "description": "群间世界管理员控制指令"},
    ],
    "visual_media": [
        {"command": "/视觉帮助", "plugin_id": "visual_media", "permission": "all", "usage": "/视觉帮助", "description": "查看视觉工坊与表情包指令说明"},
        {"command": "/找表情", "plugin_id": "visual_media", "permission": "all", "usage": "/找表情 <关键词>", "description": "按语义与标签搜索并发送本地表情包"},
        {"command": "/生图", "plugin_id": "visual_media", "permission": "all", "usage": "/生图 <提示词>", "description": "使用视觉工坊生成新图片"},
        {"command": "/改图", "plugin_id": "visual_media", "permission": "all", "usage": "/改图 <修改要求>", "description": "基于附带/引用图片进行多模态改图"},
        {"command": "/角色生图", "plugin_id": "visual_media", "permission": "all", "usage": "/角色生图 <角色> <提示词>", "description": "结合角色参考图生成一致性角色图"},
        {"command": "/视觉角色", "plugin_id": "visual_media", "permission": "all", "usage": "/视觉角色", "description": "查看已配置的角色形象参考库"},
        {"command": "/切图", "plugin_id": "visual_media", "permission": "all", "usage": "/切图 [网格]", "description": "将九宫格/表情合图自动切分入库"},
    ],
    "steam_monitor": [
        {"command": "/steam", "plugin_id": "steam_monitor", "permission": "all", "usage": "/steam 绑定|解绑|列表|状态|排行|设置|帮助", "description": "Steam 群成员游玩监控、绑定与时长排行"},
        {"command": "/steamwho", "plugin_id": "steam_monitor", "permission": "all", "usage": "/steamwho", "description": "快速查看群里谁正在玩 Steam 游戏"},
    ],
    "game_wiki": [
        {"command": "/wiki", "plugin_id": "game_wiki", "permission": "all", "usage": "/wiki <游戏|列表> [关键词]", "description": "检索游戏百科，例如 /wiki 鸭科夫 地窖钥匙"},
    ],
}

_OFFICIAL_LLM_TOOLS: dict[str, list[dict[str, str]]] = {
    "chat_dynamics": [
        {"name": "inspect_recent_images", "plugin_id": "chat_dynamics", "description": "查看当前群聊/私聊近期历史图片原图（只读）"},
    ],
    "dynamics_memory": [
        {"name": "memory_recall", "plugin_id": "dynamics_memory", "description": "混合检索本群长期记忆与证据溯源"},
        {"name": "memory_store", "plugin_id": "dynamics_memory", "description": "记录重要事实或约定到长期记忆"},
        {"name": "query_group_social", "plugin_id": "dynamics_memory", "description": "查询本群成员关系网络与社交画像"},
        {"name": "query_group_chronicle", "plugin_id": "dynamics_memory", "description": "查询群聊史记事件、传记与群梗"},
    ],
    "dynamics_world": [
        {"name": "get_dynamics_world_state", "plugin_id": "dynamics_world", "description": "读取角色当前时钟、心情、天气、位置与日程"},
        {"name": "receive_gift_or_item", "plugin_id": "dynamics_world", "description": "接收群友赠送的礼物、留言或随身信物"},
        {"name": "take_life_snapshot", "plugin_id": "dynamics_world", "description": "拍摄角色当前日常场景的随手拍照片"},
        {"name": "explore_nearby_places", "plugin_id": "dynamics_world", "description": "探索角色当前位置附近的地点与去处"},
        {"name": "manage_home_or_hobby", "plugin_id": "dynamics_world", "description": "打理角色住处、园艺或个人爱好事务"},
        {"name": "query_horizons_topics", "plugin_id": "dynamics_world", "description": "查询角色近期阅读笔记与兴趣话题"},
        {"name": "recommend_horizon_content", "plugin_id": "dynamics_world", "description": "向角色见闻列表推荐内容"},
    ],
    "visual_media": [
        {"name": "visual_search_stickers", "plugin_id": "visual_media", "description": "按语义与标签搜索本地表情包库"},
        {"name": "visual_send_sticker", "plugin_id": "visual_media", "description": "按 ID 附带发送指定表情包"},
        {"name": "visual_generate_image", "plugin_id": "visual_media", "description": "结合角色参考图生成新图片"},
        {"name": "visual_edit_image", "plugin_id": "visual_media", "description": "基于原图与参考图进行多模态修图"},
        {"name": "visual_list_characters", "plugin_id": "visual_media", "description": "列出可用的视觉角色参考档案"},
        {"name": "visual_list_templates", "plugin_id": "visual_media", "description": "列出可用的生图提示词模板"},
    ],
    "steam_monitor": [
        {"name": "query_steam_playing", "plugin_id": "steam_monitor", "description": "查询本群已绑定 Steam 玩家当前游玩状态与时长"},
        {"name": "steam_search_games", "plugin_id": "steam_monitor", "description": "按关键词搜索 Steam 商店游戏与 AppID"},
        {"name": "steam_get_game_details", "plugin_id": "steam_monitor", "description": "查询 Steam 游戏价格、简介、标签与评价详情"},
        {"name": "steam_get_game_news", "plugin_id": "steam_monitor", "description": "查询 Steam 游戏近期更新公告与资讯"},
        {"name": "steam_get_player_library", "plugin_id": "steam_monitor", "description": "查询已绑定群友的 Steam 游戏库与游玩时长"},
        {"name": "steam_find_common_games", "plugin_id": "steam_monitor", "description": "查找多位群友共同拥有的 Steam 联机游戏"},
    ],
    "game_wiki": [
        {"name": "wiki_list_sources", "plugin_id": "game_wiki", "description": "列出当前已启用的游戏 Wiki 数据源与别名"},
        {"name": "wiki_search", "plugin_id": "game_wiki", "description": "按关键词搜索指定游戏 Wiki 词条"},
        {"name": "wiki_get_page", "plugin_id": "game_wiki", "description": "读取指定游戏 Wiki 词条正文与章节摘要"},
    ],
}

_TOOL_PREFIXES = (
    "dynamics_", "memory_", "chronicle_", "world_", "horizons_", "visual_",
    "steam_", "query_steam_", "query_group_", "query_horizons_", "wiki_", "inspect_recent_images",
    "get_dynamics_", "receive_gift_", "take_life_", "explore_nearby_", "manage_home_", "recommend_horizon_",
)


def _infer_tool_owner(name: str, loaded_set: set[str]) -> str:
    low = name.lower()
    if "wiki" in low and "game_wiki" in loaded_set:
        return "game_wiki"
    if "steam" in low and "steam_monitor" in loaded_set:
        return "steam_monitor"
    if any(k in low for k in ("visual", "sticker")) and "visual_media" in loaded_set:
        return "visual_media"
    if any(k in low for k in ("world", "cabin", "horizon", "gift", "snapshot", "nearby", "home", "hobby")) and "dynamics_world" in loaded_set:
        return "dynamics_world"
    if any(k in low for k in ("memory", "chronicle", "group_social")) and "dynamics_memory" in loaded_set:
        return "dynamics_memory"
    return next((p for p in loaded_set if p.split("_")[-1] in low), "chat_dynamics")


def build_commands_catalog(hub: Any, context: Any = None) -> dict[str, Any]:
    """Return active Dynamics chat commands and registered LLM tools across loaded plugins."""
    caps = hub.get_capabilities_payload()
    loaded_ids = [str(p["plugin_id"]) for p in caps.get("plugins", [])]
    loaded_set = set(loaded_ids)

    commands: list[dict[str, Any]] = []
    llm_tools: list[dict[str, str]] = []
    seen_tools: set[str] = set()

    for pid in loaded_ids:
        commands.extend(_OFFICIAL_COMMANDS.get(pid, ()))
        for tool in _OFFICIAL_LLM_TOOLS.get(pid, ()):
            llm_tools.append(dict(tool))
            seen_tools.add(tool["name"])

    # Discover any live AstrBot-registered tools on context (e.g. from 3rd-party or steam plugins).
    prov_mgr = getattr(context, "provider_manager", None) if context is not None else None
    tool_mgr = getattr(prov_mgr, "llm_tools", None)
    func_list = getattr(tool_mgr, "func_list", None)
    if isinstance(func_list, list):
        for tool in func_list:
            name = str(getattr(tool, "name", "") or "").strip()
            if not name or name in seen_tools:
                continue
            if any(name.startswith(p) for p in _TOOL_PREFIXES):
                desc = str(getattr(tool, "description", "") or "").strip()
                llm_tools.append({"name": name, "plugin_id": _infer_tool_owner(name, loaded_set), "description": desc or name})
                seen_tools.add(name)

    return {
        "commands": commands,
        "llm_tools": llm_tools,
        "total_commands": len(commands),
        "total_llm_tools": len(llm_tools),
    }


def _safe_group_id(event: Any) -> str:
    fn = getattr(event, "get_group_id", None)
    return str((fn() if callable(fn) else "") or "").strip()


def _safe_sender_id(event: Any) -> str:
    fn = getattr(event, "get_sender_id", None)
    return str((fn() if callable(fn) else "") or "").strip()


def _is_admin(event: Any) -> bool:
    fn = getattr(event, "is_admin", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


async def handle_qunjian_help(scheduler: CoreDialogueScheduler, event: Any) -> str:
    """Render a structured help guide covering Core and currently loaded companion commands."""
    is_admin = _is_admin(event)
    caps = scheduler.hub.get_capabilities_payload()
    loaded = [str(p["plugin_id"]) for p in caps.get("plugins", [])]
    lines = [
        "📖 【群间 · Chat Dynamics v2 使用帮助】",
        "• /群间 — 查看本会话接管状态、分寸档位与已加载模块",
        "• /群间偏好 更改本人偏好，/群事务 发起报名、投票、活动、接龙、待办或值日",
        "• /群资料 查询本群公告、群规、常见问题，或提交建议",
        "• /dynamics_stop — 立即停止自己尚未发出的碎发或正在发送的分段回复",
    ]
    if "dynamics_memory" in loaded:
        lines.append("• 群间记忆：/记忆 · /搜索记忆 <词> · /关系图 · /群史 · /小传 · /群梗 · /补课 · /事件线")
    if "dynamics_world" in loaded:
        lines.append("• 群间世界：/小屋 · /世界手账 · /随手拍 · /投递 · /浇水 · /书架 · /安利")
    if "visual_media" in loaded:
        lines.append("• 视觉工坊：/视觉帮助 · /找表情 <词> · /生图 <描述> · /改图 · /角色生图")
    if "steam_monitor" in loaded:
        lines.append("• Steam 监控：/steam 帮助 · /steamwho")
    if is_admin:
        lines.extend([
            "• 管理员诊断：/群间 自检 · /dynamics status · /dynamics why [1-10]",
            "• 模型中心：/群间模型 状态 · /群间模型 方案 · /群间模型 切换 性价比 · /群间模型 回滚",
            "• 管理员控制：/dynamics on|off|presence|shadow|cool|uncool|reset confirm",
        ])
    return "\n".join(lines)


async def handle_qunjian_command(
    scheduler: CoreDialogueScheduler,
    token_store: TokenUsageStore,
    event: Any,
    subcommand: str = "",
    *, plugin: Any = None,
) -> str:
    sub = str(subcommand or "").strip().lower()
    if sub in {"帮助", "help", "?", "？"}:
        return await handle_qunjian_help(scheduler, event)
    is_admin = _is_admin(event)
    if sub in {"自检", "health", "check", "diag"}:
        if not is_admin:
            return "仅管理员可使用 /群间 自检。"
        health = build_health_snapshot(scheduler)
        today = token_store.today_summary()
        warns = [w["message"] for w in health["warnings"]]
        lines = [
            "🩺 【群间 v2 系统自检报告】",
            f"• 总体健康：{'正常' if health['healthy'] else '存在熔断告警'}",
            f"• 已加载模块：{len(health['plugins'])} 个（{', '.join(p['title'] for p in health['plugins'])}）",
            f"• 活跃会话：{health['sessions']['total']}（冷却中 {health['sessions']['cooling']} / 碎发积压 {health['sessions']['pending_fragments']}）",
            f"• 并发预算：活跃 {health['budget']['active']}/{health['budget']['capacity']} | 排队 {health['budget']['queued']} | 熔断 {len(health['open_slot_circuits'])}",
            f"• 今日 Token：{today['today_tokens']} tokens（{today['today_calls']} 次调用）",
        ]
        if memory := await external_memory.status(plugin, event):
            lines.append(f"• 外部记忆：{memory}")
        if warns:
            lines.append("• 配置提醒：" + "；".join(warns))
        return "\n".join(lines)
    if sub:
        return f"未识别的子命令「{subcommand.strip()}」。可用：/群间 · /群间 帮助" + (" · /群间 自检" if is_admin else "")

    caps = scheduler.hub.get_capabilities_payload()
    group_id = _safe_group_id(event)
    is_private = not bool(group_id)
    umo = str(getattr(event, "unified_msg_origin", "") or (f"group:{group_id}" if group_id else ""))
    enabled = scheduler.config.is_scope_enabled(group_id, is_private=is_private, umo=umo)
    g_prof = scope.profile(load_group_profiles(scheduler), group_id, umo)[0]
    eff_presence = str(g_prof.get("presence_knob") or scheduler.config.presence_knob)
    presence_label = _PRESENCE_LABELS.get(eff_presence, eff_presence)
    scope_label = "当前私聊接管" if is_private else "当前群接管"
    plugins_str = " / ".join(p["title"] for p in caps.get("plugins", [])) or "群间核心"
    lines = [
        "🌿 【群间 · Chat Dynamics v2】",
        f"• {scope_label}：{'已开启' if enabled else '未开启'}（分寸：{presence_label}）",
        f"• 已协同插件：{plugins_str}",
        "• 成员可用：/dynamics_stop（停止自己的待发回复） · /群间帮助（完整指令说明）",
    ]
    if is_admin:
        lines.append("• 管理员可用：/dynamics status|why|on|off|presence|shadow|cool|uncool|reset|autonomy · /群间 自检")
    return "\n".join(lines)


def _claim_stop(scheduler: CoreDialogueScheduler, event: Any, umo: str, user_id: str) -> bool:
    """Reserve before any await. A reconnect or dialogue reset must not re-arm an old command."""
    message = getattr(event, "message_obj", None)
    mid = ""
    for source in (message, event):
        raw_id = getattr(source, "message_id", None)
        if raw_id is not None and (mid := str(raw_id).strip()):
            break
    getter = getattr(event, "get_message_id", None)
    if not mid and callable(getter):
        try:
            raw_id = getter()
            mid = str(raw_id).strip() if raw_id is not None else ""
        except Exception:
            pass
    # The operation has its own scope so an ordinary message ID cannot consume a command
    # and clearing dialogue history cannot make the command affect the next generation.
    if mid:
        return scheduler.store.claim_inbound(f"dynamics_stop\0{umo}", mid)

    when = getattr(message, "timestamp", None) or getattr(event, "timestamp", None)
    try:
        stamp = float(when)
    except (ValueError, TypeError, OverflowError):
        stamp = 0.0
    if math.isfinite(stamp) and stamp > 0:
        if stamp >= 1e12:
            stamp /= 1000
        if not scheduler.store.claim_inbound(f"dynamics_stop_time\0{umo}", f"{user_id}\0{stamp}"):
            return False
        sess = scheduler._sessions.get(umo)
        # Adapters often supply only whole seconds. Ignore a stale, ID-less cancellation.
        if sess and any(not n.is_bot and n.user_id == user_id and int(n.timestamp) > int(stamp)
                        for n in sess.dag.nodes.values()):
            return False
        return True
    # Without a transport identity only the same event is provably a replay.
    for source in (message, event):
        if source is None:
            continue
        if getattr(source, "_dynamics_stop_claim", None) == (umo, user_id):
            return False
        try:
            source._dynamics_stop_claim = (umo, user_id)
        except (AttributeError, TypeError, ValueError):
            continue
    return True


async def handle_dynamics_stop(scheduler: CoreDialogueScheduler, event: Any) -> str:
    group_id = _safe_group_id(event)
    is_private = not bool(group_id)
    umo = str(getattr(event, "unified_msg_origin", "") or (f"group:{group_id}" if group_id else f"private:{_safe_sender_id(event)}"))
    user_id = _safe_sender_id(event)
    if not user_id or user_id == ROOM_SLOT_KEY:
        return "无法识别当前成员 ID。"
    if not _claim_stop(scheduler, event, umo, user_id):
        return ""
    if not scheduler.config.is_scope_enabled(group_id, is_private=is_private, umo=umo):
        return "当前会话尚未开启群间对话调度，没有需要停止的待发回复。"
    had_live = scheduler.cancel_user_delivery(umo, user_id)
    had_buf = await scheduler.debounce.discard_user(umo, user_id)
    if had_buf or had_live:
        return "已停止并清空你尚未发送的待发队列与进行中的分段回复。"
    return "已确认：当前没有待发给你的碎发或进行中的回复。"


async def handle_dynamics_admin(
    scheduler: CoreDialogueScheduler,
    token_store: TokenUsageStore,
    event: Any,
    action: str = "status",
    param: str = "",
) -> str:
    if not _is_admin(event):
        return "仅管理员可使用 /dynamics 指令。"
    group_id = _safe_group_id(event)
    is_private = not bool(group_id)
    sender_id = _safe_sender_id(event)
    umo = str(getattr(event, "unified_msg_origin", "") or (f"group:{group_id}" if group_id else f"private:{sender_id}"))
    raw_act = str(action or "status").strip().lower()
    act = _ACTION_ALIASES.get(raw_act, raw_act)
    arg = str(param or "").strip()

    if act == "autonomy":
        svc = getattr(scheduler, "autonomy_service", None)
        if svc is None:
            return "自主性服务尚未初始化。"
        cmd = arg.lower() or "status"
        if cmd in {"off", "shadow", "live"}:
            from .console_ops import save_full_core_config
            save_full_core_config(scheduler, {"autonomy_mode": cmd})
            scheduler.runtime_tuning["autonomy_mode"] = cmd
            scheduler.store.record_audit(actor="command", domain="autonomy", action="set_mode", detail={"mode": cmd})
            return f"自主模式已设为 {cmd}（off=关闭，shadow=只记录，live=允许主动）。"
        if cmd in {"now", "run"}:
            res = await svc.step(force=True)
            return f"已触发自主周期：{res.get('ran') or '无到期的人格'}"
        if cmd in {"status", "state"}:
            today = time.time() - 86400.0
            cyc = int((scheduler.store.fetchone("SELECT COUNT(*) AS c FROM autonomy_cycles WHERE created_at >= ?", (today,)) or {}).get("c") or 0)
            spk = int((scheduler.store.fetchone("SELECT COUNT(*) AS c FROM autonomy_cycles WHERE action = 'speak' AND created_at >= ?", (today,)) or {}).get("c") or 0)
            mode = svc.mode()
            return f"🧭 【群间自主】模式={mode}｜24h 周期={cyc}｜24h 候选发言={spk}\n用法：/dynamics autonomy status|off|shadow|live|now"
        return "用法：/dynamics autonomy status|off|shadow|live|now"

    if is_private and act not in {"status", "why", "reset", "help"}:
        return "此子命令仅在群聊中有效（私聊支持 /dynamics status|why|reset）。"

    if act == "status":
        sess = scheduler._sessions.get(umo)
        persisted = scheduler.store.get_session(umo) if sess is None else None
        tm = scheduler.vibe.get_telemetrics(umo)
        mode_raw = scheduler.vibe.get_mode(umo).value if sess is not None else str((persisted or {}).get("vibe_mode") or "chill_fade")
        mode_label = _VIBE_LABELS.get(mode_raw, mode_raw)
        profiles = load_group_profiles(scheduler) if group_id else {}
        g_prof, sources = scope.profile(profiles, group_id, umo)
        eff_p = str(g_prof.get("presence_knob") or scheduler.config.presence_knob)
        eff_p_label = _PRESENCE_LABELS.get(eff_p, eff_p)
        eff_shadow = g_prof.get("shadow_mode", scheduler.config.shadow_mode)
        enabled, origin = scope.takeover(scheduler.config, group_id, is_private, umo)
        cool_until = sess.cooldown_until if sess is not None else float((persisted or {}).get("cooldown_until") or 0.0)
        cool_rem = round(max(0.0, cool_until - time.time()), 1)
        turn_cnt = sess.turn_count if sess is not None else int((persisted or {}).get("turn_count") or 0)
        reply_cnt = sess.reply_count if sess is not None else int((persisted or {}).get("reply_count") or 0)
        today = token_store.today_summary()
        scope_title = "私聊" if is_private else "本群"
        header = "📊 【私聊动态状态监控】" if is_private else "📊 【群聊动态状态监控】"
        return "\n".join(
            [
                header, f"• {umo} | 接管来源 {origin}",
                f"• {scope_title}接管：{'已开启' if enabled else '未开启'} | 氛围：{mode_label} | 速率：{tm.mpm} MPM",
                f"• 调度画像：分寸={eff_p_label} | 观察模式={'开' if eff_shadow else '关'}（分寸来源 {sources['presence_knob']}，观察来源 {sources['shadow_mode']}）",
                f"• 冷却剩余：{cool_rem}s | 活跃节点：{len(sess.dag.nodes) if sess else 0} | 碎发积压：{scheduler.debounce.pending_fragment_count(umo)}",
                f"• 累计轮次：{turn_cnt} | 已回复：{reply_cnt} | 今日 Token：{today['today_tokens']}",
            ]
        )

    if act == "why":
        if arg:
            try:
                parsed_lim = int(arg)
                if not 1 <= parsed_lim <= 10:
                    raise ValueError
                limit = parsed_lim
            except ValueError:
                return "用法：/dynamics why [1-10]（请输入 1~10 之间的整数）。"
        else:
            limit = 3
        rows = scheduler.store.recent_decisions(umo=umo, limit=limit)
        if not rows:
            return "🔍 【排障透镜】当前会话暂无近期参与决策记录。"
        lines = [f"🔍 【排障透镜 · 最近 {len(rows)} 条决策】"]
        for idx, r in enumerate(rows, 1):
            verdict = "回复" if r["should_reply"] else "静默"
            lines.append(
                f"{idx}. [{str(r['msg_id'])[:10]}] 结论={verdict} | 动作={r['action']} | 原因={r['reason']} | 置信={r['confidence']:.2f} ({r['backend']})"
            )
        return "\n".join(lines)

    if group_id and not scope.scope_keys(group_id, umo):
        return "当前会话和群号不匹配，未修改设置。"
    if act in {"on", "off"}:
        desired = act == "on"
        res = toggle_group_scope(scheduler, group_id, desired, umo=umo)
        scheduler.store.record_audit(actor="command", domain="core", action="toggle_group", detail={"umo": umo, "group_id": group_id, "enabled": res["enabled"]})
        if desired and not res["enabled"] and scheduler.config.enable:
            return "本群仍受上级黑名单限制，未开启接管。"
        if desired and not res["enabled"]:
            return "已将本群加入接管名单，但群间核心全局总开关（enable）当前为关闭状态，请先在控制面板或插件配置中开启 enable。"
        return "已为本群开启群间对话调度接管。" if desired else "已为本群暂停群间对话调度接管。"

    if act == "presence":
        clean_p = _PRESENCE_ALIASES.get(arg.lower(), arg.lower())
        if not clean_p:
            profiles = load_group_profiles(scheduler)
            cur_p = scope.profile(profiles, group_id, umo)[0].get("presence_knob") or scheduler.config.presence_knob
            return f"当前本群分寸档位：{_PRESENCE_LABELS.get(cur_p, cur_p)}。\n用法：/dynamics presence ghost|sensible|lively|reset"
        if clean_p in {"reset", "default", "全局"}:
            save_group_profile(scheduler, group_id, umo=scope.reset_key(scheduler, group_id, umo), clear_keys=["presence_knob"])
            return "已清除本群独立分寸覆写，恢复继承上级分寸（已保留观察模式等其他独立设置）。"
        if clean_p not in {"ghost", "sensible", "lively"}:
            return "分寸档位仅支持：ghost（隐身）| sensible（懂事）| lively（活跃）| reset（恢复全局）"
        save_group_profile(scheduler, group_id, umo=umo, presence_knob=clean_p)
        return f"已将本群独立分寸档位设为 {_PRESENCE_LABELS.get(clean_p, clean_p)}。"

    if act == "shadow":
        low = arg.lower()
        if not low:
            cur_sh = scheduler.is_shadow_mode_for(group_id, umo=umo)
            src = scope.profile(load_group_profiles(scheduler), group_id, umo)[1]["shadow_mode"]
            return f"当前本群仅观察模式：{'开启' if cur_sh else '关闭'}（{src}）。\n用法：/dynamics shadow on|off|reset"
        if low in {"reset", "default", "全局"}:
            save_group_profile(scheduler, group_id, umo=scope.reset_key(scheduler, group_id, umo), clear_keys=["shadow_mode"])
            src = scope.profile(load_group_profiles(scheduler), group_id, umo)[1]["shadow_mode"]
            return f"已清除本群独立观察模式覆写，恢复继承{src}设置。"
        if low in {"on", "1", "true", "开", "开启"}:
            save_group_profile(scheduler, group_id, umo=umo, shadow_mode=True)
            return "已为本群开启仅观察模式（记录决策与对话图，不发送回复）。"
        if low in {"off", "0", "false", "关", "关闭"}:
            save_group_profile(scheduler, group_id, umo=umo, shadow_mode=False)
            return "已关闭本群仅观察模式，恢复正常发言。"
        return "用法：/dynamics shadow on|off|reset"

    if act == "uncool":
        try:
            await scheduler.set_cooldown(umo, 0.0)
        except KeyError:
            pass
        return "已立即解除本群的深度冷却期（对话图谱已保留）。"

    if act == "cool":
        default_min = float(scheduler.runtime_tuning.get("deep_cooling_minutes", 15.0))
        try:
            minutes = float(arg) if arg else default_min
            if not math.isfinite(minutes) or (minutes != 0.0 and not 1.0 <= minutes <= 180.0):
                raise ValueError
        except ValueError:
            return "冷却时间必须为 0（解除）或 1~180 之间的分钟数。"
        if minutes == 0.0:
            try:
                await scheduler.set_cooldown(umo, 0.0)
            except KeyError:
                pass
            return "已立即解除本群深度冷却。"
        scheduler._get_or_create_session(umo, group_id=group_id)
        await scheduler.set_cooldown(umo, minutes * 60.0)
        return f"已为本群开启 {minutes:g} 分钟深度冷却期。"

    if act == "reset":
        if arg.lower() not in {"confirm", "yes", "确认"}:
            return "⚠️ 此操作将清空当前会话的对话图谱、防抖队列与历史参与决策日志。如确认执行，请发送：/dynamics reset confirm"
        await scheduler.reset_session(umo)
        scheduler.store.record_audit(actor="command", domain="core", action="reset_session", detail={"umo": umo})
        return "已重置当前会话的对话图谱、防抖状态与决策日志。"

    return (
        "【/dynamics 管理员指令帮助】\n"
        "• /dynamics status — 查看本会话氛围、画像、冷却与今日 Token\n"
        "• /dynamics why [1-10] — 查看最近参与决策结论与原因\n"
        "• /dynamics on | off — 开启或暂停本群接管\n"
        "• /dynamics presence [ghost|sensible|lively|reset] — 设置本群独立分寸\n"
        "• /dynamics shadow [on|off|reset] — 切换或恢复本群仅观察模式\n"
        "• /dynamics cool [分钟|0] | uncool — 开启或解除深度冷却\n"
        "• /dynamics reset confirm — 重置当前会话对话图谱与决策日志"
    )
