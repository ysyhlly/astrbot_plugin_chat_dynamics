"""Administrator shortcuts. A preview is only valid for its original actor and session."""
from __future__ import annotations

import secrets
import time

from . import media_intake
from .group_affairs_input import admin, direct
from .model_plan import TEMPLATES

_HELP = "群间模型 状态｜方案｜切换 <方案名>｜回滚｜恢复原配置｜确认 <编号>"
_ALIASES = {**{v: k for k, v in TEMPLATES.items()}, "质量": "quality", "性价比": "economy",
            "全本地": "local", "本地": "local", "均衡": "economy"}


def _status(info, private):
    rows = [r for r in info["tasks"] if r["role"] in ("main", "background") and r["managed"]] if info["active"] else []
    lines = [f"当前方案 · {info['title']}，统一管理 {len(rows)} 项文本任务。"]
    if private:
        for role, label in info["roles"].items():
            value = info["form"][role] if info["active"] else ""
            if not value:
                values = {r["before"] for r in info["tasks"] if r["role"] == role and r["before"]}
                value = next(iter(values)) if len(values) == 1 else "各任务原设置"
            lines.append(f"{label} · {value}")
    if info["warnings"]:
        lines.append(f"有 {len(info['warnings'])} 项需要检查，请打开模型中心。")
    return "\n".join(lines)


def run(center, event):
    if callable(getattr(event, "is_stopped", None)) and event.is_stopped():
        return None
    if not admin(event):
        return "仅 AstrBot 管理员可以管理模型。"
    actor = str(event.get_sender_id() or "").strip()
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if not actor or not umo or actor == str(event.get_self_id() or ""):
        return None
    raw = str(getattr(event, "message_str", "") or "").strip()
    arg = raw.partition("群间模型")[2].strip()
    if media_intake.has_media(event) or not direct(event, arg, True, (), "群间模型"):
        return "请单独发送一条纯文字管理指令。"
    now = time.monotonic()
    pending = center.pending
    who = (actor, umo)
    for key in list(pending):
        if pending[key][0] <= now:
            del pending[key]
    verb, _, rest = arg.partition(" ")
    rest = rest.strip()
    if verb == "确认":
        item = pending.get(who)
        if not item or item[1] != rest:
            return "确认编号无效或已过期，请先重新预览。"
        del pending[who]
        result = center.commit(item[2])
        return f"模型已切换到「{result['title']}」，后续请求生效。"
    if verb == "取消":
        pending.pop(who, None)
        return "本次切换已取消。"
    info = center.overview()
    if verb in ("", "状态"):
        return _status(info, not event.get_group_id())
    if verb in ("方案", "列表"):
        return "可用方案名 · " + "、".join([*TEMPLATES.values(), *info["presets"]]) + "\n/" + _HELP
    data = {"revision": info["revision"], "confirm": True}
    if verb == "切换":
        key = _ALIASES.get(rest, rest)
        if rest in info["presets"]:
            data.update(form=info["presets"][rest], name=rest)
        elif template := next((t for t in info["templates"] if t["id"] == key), None):
            if template["missing"]:
                return "、".join(template["missing"]) + "，请先到模型中心配置。"
            data.update(form=template["form"], template=key)
        else:
            return "没有找到该方案，请用 /群间模型 方案 查看。"
    elif verb in ("回滚", "恢复原配置") and not rest:
        data["action"] = "undo" if verb == "回滚" else "release"
    else:
        return "/" + _HELP
    preview = center.preview(data)
    if preview["blocked"]:
        return preview["blocked"][0]
    if preview["embedding_change"]:
        return "涉及向量模型切换，请在后台确认索引兼容性。"
    data["ticket"] = preview["ticket"]
    token = secrets.token_hex(3)
    if len(pending) >= 32:
        pending.pop(next(iter(pending)))
    pending[who] = (now + 90, token, data)
    changes = preview["changes"]
    lines = [f"预览「{preview['title']}」· 全局影响 {len(changes)} 项任务。"]
    if changes:
        lines.append("、".join(c["label"] for c in changes))
    if not event.get_group_id():
        lines.extend(f"{c['label']} · {c['before'] or '原默认'} → {c['after'] or '原默认'}" for c in changes)
    lines.extend(preview["notes"])
    lines.append(f"请在本会话 90 秒内发送 /群间模型 确认 {token} 或 /群间模型 取消。")
    return "\n".join(lines)


def command(plugin, event):
    try:
        return run(plugin.web_host.model_center, event)
    except ValueError as exc:
        return str(exc)
    except Exception:
        return "未完成模型操作，请到管理后台核对当前状态。"
