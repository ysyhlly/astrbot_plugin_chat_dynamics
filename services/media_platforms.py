"""Conservative declarations, enumerated from the live host on each request."""
from __future__ import annotations

_PROFILES = {
    "aiocqhttp": ("QQ OneBot", "image record video file nodes share"),
    "onebot": ("QQ OneBot", "image record video file nodes share"),
    "qq_official": ("QQ 官方", "image record video file"),
    "qq_official_webhook": ("QQ 官方 Webhook", "image record video file"),
    "discord": ("Discord", "image record file"),
    "telegram": ("Telegram", "image record video file"),
    "weixin_oc": ("微信", "image record video file"),
    "weixin_official_account": ("微信公众号", "image record"),
    "wecom": ("企业微信", "image record file"),
    "wecom_ai_bot": ("企业微信智能机器人", "image"),
    "wechat": ("微信（第三方）", ""),
}


def platform_capabilities(context) -> list[dict]:
    manager = getattr(context, "platform_manager", None)
    instances = getattr(manager, "platform_insts", None)
    if instances is None:
        instances = getattr(manager, "get_insts", lambda: ())()
    rows = []
    for instance in instances or ():
        try:
            meta = instance.meta()
            name = str(meta.name).lower()
            status = getattr(instance, "status", None)
            status = str(getattr(status, "value", status) or "unknown").lower()
            label, features = _PROFILES.get(name, (name, ""))
            rows.append({
                "id": str(meta.id), "name": name, "label": label, "status": status,
                "running": status == "running", "verified": False,
                "streaming": getattr(meta, "support_streaming_message", None),
                "proactive": getattr(meta, "support_proactive_message", None),
                "capabilities": {key: ("conditional" if key in features.split() else "unknown")
                                 for key in ("image", "record", "video", "file", "nodes", "share")},
            })
        except Exception:
            continue
    return rows
