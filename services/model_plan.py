"""Pure projection from model roles to the supported 2.5 tasks, never a blanket ID replacement."""
from __future__ import annotations

from collections import Counter

from ..sdk.model_routes import MODEL_FIELDS
from .model_catalog import by_id, preferred, public_id

CORE = "chat_dynamics"
MEMORY, WORLD, VISUAL = "dynamics_memory", "dynamics_world", "visual_media"
MODULES = {CORE: "核心", MEMORY: "记忆", WORLD: "世界", VISUAL: "视觉"}
ROLES = {"main": "主聊天", "background": "后台分析", "vision": "本地识图",
         "decision": "原生抉择", "embedding": "向量", "rerank": "重排"}
TEXT = {"main", "background"}
TEMPLATES = {"quality": "质量优先", "economy": "性价比优先", "local": "全本地文本"}
_CATALOG = {
    CORE: {
        "reply_provider": ("群聊回复", "main"),
        "private_reply_provider_id": ("私聊回复", "main"),
        "decision_llm_provider": ("LLM 接话判断", "background"),
        "discussion_llm_provider": ("LLM 话题归属", "background"),
        "autonomy_provider_id": ("自主决策与发言", "main"),
        "vision_provider": ("群聊图片理解", "vision"),
        "decision_provider": ("Jev 接话判断", "decision"),
        "rerank_provider": ("讨论归属重排", "rerank"),
    },
    MEMORY: {
        "provider_settings_llm_provider_id": ("记忆总结", "background"),
        "provider_settings_background_llm_provider_id": ("记忆提取与印象", "background"),
        "learning_analysis_provider": ("学习分析", "background"),
        "feedback_eval_provider_id": ("反馈评价与提炼", "background"),
        "chronicle_llm_provider_id": ("群史与人物传记", "background"),
        "embedding_provider_id": ("记忆向量", "embedding"),
        "rerank_provider_id": ("记忆重排", "rerank"),
    },
    WORLD: {
        "narrative_provider_id": ("作息与叙事", "background"),
        "analysis_provider": ("见闻精读", "background"),
        "review_provider": ("独立审查", "background"),
    },
    VISUAL: {
        "vision_provider_id": ("表情与档案审核", "vision"),
        "character_check_provider": ("角色核对", "vision"),
        "embedding_provider_id": ("表情向量", "embedding"),
    },
}
CORE_KEYS = tuple(_CATALOG[CORE])
PRIMARY = CORE + ".reply_provider"
PRIVATE = CORE + ".private_reply_provider_id"


def metadata():
    for module, fields in _CATALOG.items():
        if module != CORE and set(fields) != set(MODEL_FIELDS[module]):
            raise ValueError("模型管理接口版本不匹配，请同步更新系列插件。")
        for field, (label, role) in fields.items():
            yield {"key": f"{module}.{field}", "module": module, "group": MODULES[module],
                   "field": field, "label": label, "role": role}


def flatten(grouped):
    return {f"{m}.{key}": str(value or "") for m, settings in grouped.items() for key, value in settings.items()}


def _parse_model(value):
    if value != "" and not public_id(value):
        raise ValueError("请从实际提供商列表中选择模型。")
    return value


def validate_form(form):
    if not isinstance(form, dict) or set(form) != {*ROLES, "links", "local_text"}:
        raise ValueError("方案不完整，请刷新后重新选择。")
    if type(form["local_text"]) is not bool or not isinstance(form["links"], dict):
        raise ValueError("请核对本地限制和各项任务的跟随关系。")
    for key in ROLES:
        _parse_model(form[key])
    definitions = {t["key"]: t for t in metadata() if t["key"] != PRIMARY}
    for key, link in form["links"].items():
        if key not in definitions or not isinstance(link, str):
            raise ValueError("未知的模型任务。")
        role = definitions[key]["role"]
        if link in {"native", "follow"} or (role in TEXT and link in TEXT):
            continue
        if role in TEXT and link.startswith("fixed:") and public_id(link[6:]):
            continue
        raise ValueError("任务不能使用这种跟随方式。")
    return form


def suggest(native, pools, options):
    """Only offer to merge equivalent text settings. Protect distinct private and review routes."""
    main = native[PRIMARY]
    chats = [row for row in pools["chat"] if row.get("text", True)]
    if not main and len(chats) == 1:
        main = chats[0]["id"]
    bg = native.get(MEMORY + ".provider_settings_background_llm_provider_id", "")
    form = {role: "" for role in ROLES}
    form.update(main=main, background=bg if bg != main else "", local_text=False)
    links = {}
    for t in metadata():
        key, role = t["key"], t["role"]
        if key == PRIMARY or key not in native:
            continue
        current = native[key]
        if role in TEXT:
            match = current in {"", main} or (role == "background" and current == bg)
            if key == WORLD + ".review_provider" and not options.get(WORLD, {}).get("allow_same_provider_for_review"):
                match = False
            mode = "main" if role == "background" and current and current == main and bg and bg != main else "follow"
            links[key] = mode if match else "native"
        else:
            links[key] = "follow"
    return {**form, "links": links}


def templates(form, pools, native, preferred_main="", *, draft=False):
    """A draft owns its routes and non-text roles. Legacy snapshots still suggest defaults."""
    result = []
    local, vision = preferred(pools), preferred(pools, vision=True)
    def local_choice(pid):
        item = by_id(pools, pid) if draft and pid else None
        return pid if item and item["registered"] and item.get("text", True) and item["structured"] else local

    for key, label in TEMPLATES.items():
        preset = {**form, "links": dict(form["links"])}
        missing = []
        if key == "local":
            preset.update(main=local_choice(form["main"]), local_text=True)
        else:
            if form["local_text"] and (not draft or preferred_main):
                preset["main"] = preferred_main or native.get(PRIMARY) or form["main"]
            preset["local_text"] = False
        preset["background"] = local_choice(form["background"] or form["main"]) if key == "economy" else ""
        if key != "quality" and not (preset["background"] if key == "economy" else preset["main"]):
            missing.append("请选择已登记的本机结构化模型")
        if not preset["main"]:
            missing.append("请选择主聊天模型")
        if not draft and not preset["vision"] and vision:
            preset["vision"] = vision
        result.append({"id": key, "title": label, "form": preset, "missing": missing})
    return result


def project(form, native):
    """Native means retained local configuration. Fixed means an explicitly pinned selection."""
    values = {}
    for row in metadata():
        key, role = row["key"], row["role"]
        mode = "main" if key == PRIMARY else form["links"].get(key, "native")
        if mode == "native":
            continue
        source = role if mode == "follow" else mode
        if source.startswith("fixed:"):
            model = source[6:]
        else:
            model = form[source] or (form["main"] if source == "background" else "")
        if model:
            values[key] = model
    return values


def inspect_plan(form, native, current, pools, options, *, core_local=False):
    """Describe blockers separately so the UI can guide a repair without mutating storage."""
    validate_form(form)
    selected = project(form, native)
    proposed = {**native, **selected}
    notes, blocked = [], []
    if not form["main"]:
        blocked.append("请先选择主聊天模型。")
    touched_embeddings = False
    for role, label in ROLES.items():
        pid = form[role]
        if not pid:
            continue
        entry = by_id(pools, pid, "chat" if role in TEXT or role == "vision" else role)
        if not entry:
            blocked.append(f"{label}模型不可用，请重新选择。")
        elif role in TEXT and not entry.get("text", True):
            blocked.append(f"{label}需要支持文本的模型。")
        elif role == "vision" and not entry["vision"]:
            blocked.append("识图仅支持已核验的本地视觉模型。")
        elif role == "background" and entry["structured"] is False:
            blocked.append("后台分析需要支持结构化输出的模型。")
    text_seen = set()
    for row in metadata():
        key, role = row["key"], row["role"]
        if key not in native:
            continue
        pid = proposed[key]
        name = row["group"] + " · " + row["label"]
        if role == "embedding" and pid != current[key]:
            touched_embeddings = True
            if options[row["module"]].get("indexed"):
                blocked.append(f"{name}已有索引。请保留原向量模型，切换前需独立迁移索引。")
        if role == "vision" and pid:
            reader = by_id(pools, pid) or {}
            if reader.get("vision"):
                continue
            if key in selected:
                blocked.append(f"{name}没有通过本地视觉能力检查。")
            elif key == CORE + ".vision_provider" and reader.get("astra_vision"):
                notes.append("Astra 图像识别按配置中心的单独授权生效。切换至本地识图后不再向 Astra 发送画面或音轨。")
            else:
                notes.append(f"{name}的原配置未通过本地识图检查，相关任务可能跳过。")
        if role not in TEXT:
            continue
        effective = pid or form["main"]
        item = by_id(pools, effective)
        if key in selected and (not item or not item.get("text", True)):
            blocked.append(f"{name}模型未启用或身份已变化。")
        elif key in selected and item and role == "background" and item["structured"] is False:
            blocked.append(f"{name}不支持结构化处理。")
        if form["local_text"] and (not item or not item["registered"] or (not pid and key != PRIVATE)):
            blocked.append(f"{name}需明确选择已登记的本地文本模型。")
        if core_local and row["module"] == CORE and key != PRIVATE and item and not item["local"]:
            blocked.append(f"{name}受核心本机限制保护，不允许切换到远端。")
        if item and item["id"] not in text_seen:
            text_seen.add(item["id"])
            if item["local"] and not item["registered"]:
                notes.append("本机地址可能是转发服务，未将其认定为本地推理。")
            if item["structured"] is None:
                notes.append("有模型未声明结构化能力，预览不发起付费测试。")
        if key == PRIMARY and item and item["tools"] is False:
            notes.append("主模型没有声明工具调用能力，部分工具可能不可用。")
    if form["decision"] and not any(t["role"] == "decision" and t["key"] in selected for t in metadata()):
        blocked.append("已选择原生抉择模型，但没有任务跟随。请检查按任务设置。")
    for role in ("vision", "embedding", "rerank", "background"):
        if form[role] and not any(t["role"] == role and t["key"] in selected and selected[t["key"]] == form[role]
                                  for t in metadata()):
            notes.append(f"没有{ROLES[role]}任务使用该选择，保留了独立设置。")
    check_review(proposed, pools, options, blocked, notes, local=form["local_text"])
    if (CORE + ".vision_provider" in proposed and VISUAL + ".vision_provider_id" in proposed
            and proposed[CORE + ".vision_provider"] and proposed[VISUAL + ".vision_provider_id"]
            and proposed[CORE + ".vision_provider"] != proposed[VISUAL + ".vision_provider_id"]):
        (blocked if form["vision"] else notes).append("核心识图与表情审核模型不一致，可能阻止图片审核。")
    if touched_embeddings:
        notes.append("向量模型发生变化，必须核对索引兼容性。此操作不重算或删除向量。")
    if form["local_text"]:
        notes.append("仅限制已接管的文本生成。向量、重排、语音、生图、联网工具与其他插件不在此限制内。")
    return {"notes": list(dict.fromkeys(notes)), "blocked": list(dict.fromkeys(blocked)),
            "embedding_change": touched_embeddings}


def check_review(proposed, pools, options, blocked, notes, *, local=False):
    if WORLD not in options:
        return
    cfg = options[WORLD]
    analysis = proposed.get(WORLD + ".analysis_provider") or proposed.get(PRIMARY)
    review = proposed.get(WORLD + ".review_provider") or proposed.get(PRIMARY)
    aliases = cfg.get("review_aliases", {row["id"]: [row["id"]] for row in pools["chat"]})
    allowed = cfg.get("allow_same_provider_for_review")
    if allowed:
        notes.append("世界已允许精读和审查使用同一服务，含继承与后备路径。")
    if not allowed and analysis and (analysis == review or review in aliases.get(analysis, ())):
        blocked.append("世界要求独立审查，精读与审查解析到同一服务，请指定独立服务。")
    elif analysis not in aliases or review not in aliases:
        notes.append("无法确认精读或审查服务，不能验证独立性时将保留待审。")
    elif not local and not allowed and (fallbacks := cfg.get("review_fallbacks")):
        overlap = set(fallbacks) & (set(aliases[analysis]) | set(aliases[review]))
        if overlap:
            notes.append("后备路径包含精读或审查的同源服务。实际同源时将转人工审核。")
        else:
            notes.append("精读或审查可能使用共同的后备服务。实际同源或无法确认独立性时将转人工审核。")


def tasks(native, current, form):
    projected = project(form, native)
    items = []
    for row in metadata():
        key = row["key"]
        if key not in native:
            continue
        items.append({**row, "native": native[key], "before": current[key], "after": projected.get(key, native[key]),
                      "managed": key in projected})
    return items


def duplicate_count(native):
    values = Counter(native[r["key"]] for r in metadata() if r["role"] in TEXT and native.get(r["key"]))
    return max(values.values(), default=0)
