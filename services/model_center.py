"""Model Center: one durable selection, scoped live overrides and conflict-checked undo."""

from __future__ import annotations

import copy
import logging
import re

from ..models import CoreConfig
from . import group_video, service_identity
from . import model_plan as plan
from .console_ops import load_full_core_config
from .model_catalog import by_id, discover, public_id
from .onboarding import _digest
from .tuning_sync import sync_runtime_tuning

_KEY = "models_center_v1"
_PATH = "/api/dynamics/core/model-center"
_LIMIT = 24
log = logging.getLogger(__name__)


def _empty():
    return {"active": None, "previous": None, "presets": {}, "serial": 0}


def _name(raw):
    if (not isinstance(raw, str) or not re.fullmatch(r"[\w\-· ]{1,24}", raw) or raw.strip() != raw
            or raw in {*plan.TEMPLATES, *plan.TEMPLATES.values(), "质量", "性价比", "本地", "全本地", "均衡", "原配置",
                        "各插件原配置", "自定义", "__proto__", "constructor", "prototype"}):
        raise ValueError("请使用 1 至 24 个字的独立方案名，允许文字、数字、空格和短横线。")
    return raw


def _safe_models(values):
    return {k: v if public_id(v) else "" for k, v in values.items()}


def _version(data, expected):
    if not isinstance(expected, str) or expected != data:
        raise ValueError("设置、提供商或加载的插件已有变化，请刷新后重新预览。")


def _group(values):
    grouped = {}
    for task, pid in values.items():
        owner, field = task.split(".", 1)
        grouped.setdefault(owner, {})[field] = pid
    return grouped


def _managed(entry):
    return plan.project(entry["form"], {}) if entry else {}


class ModelCenter:
    def __init__(self, host):
        self.host, self.sc, self.store = host, host.scheduler, host.store
        self.routes = host.handle.hub.model_routes
        self.pending = {}
        self._native = {}
        self._managed = {}
        self.sc.model_center = self
        self.state = self.store.get_kv(_KEY, _empty())
        self.corrupt = False
        try:
            if not isinstance(self.state, dict) or set(self.state) != set(_empty()):
                raise ValueError
            if type(self.state["serial"]) is not int or not isinstance(self.state["presets"], dict):
                raise ValueError
            for entry in [self.state["active"], self.state["previous"]]:
                if entry:
                    if entry.get("form"):
                        plan.validate_form(entry["form"])
                    if entry.get("preferred_main") and not public_id(entry["preferred_main"]):
                        raise ValueError
                    if not public_id(entry["title"]):
                        raise ValueError
            for key, item in self.state["presets"].items():
                _name(key)
                plan.validate_form(item)
            if self.state["active"]:
                self._activate(self.state["active"])
        except (ValueError, TypeError, KeyError, AttributeError):
            log.error("Model Center configuration unreadable. Original plugin settings retained.")
            self.state = _empty()
            self.corrupt = True

    @property
    def local_text(self):
        active = self.state["active"]
        return bool(active and active["form"]["local_text"])

    def protect(self, patch, *, resets=()):
        if set(resets) & self._managed.keys() or any(
            (k in patch and patch[k] != v) or patch.get(k + "__clear") for k, v in self._managed.items()
        ):
            raise ValueError("部分模型正在跟随统一方案。请到模型中心修改或恢复各插件原配置。")

    def persisted(self, cfg):
        """Unrelated plugin edits must not embed the current live overlay into the native config."""
        self.protect(cfg)
        return {**cfg, **{k: v for k, v in self._native.items() if k in cfg}}

    def effective(self, cfg):
        return {**cfg, **self._managed}

    def _read(self):
        cfg = load_full_core_config(self.sc)
        original = {k: self._native.get(k, str(cfg.get(k) or "")) for k in plan.CORE_KEYS}
        modules = {plan.CORE: original}
        options = {}
        for pid, layer in self.routes.members.items():
            modules[pid] = layer.native()
            options[pid] = layer.options()
        native = plan.flatten(modules)
        current = {**native, **_managed(self.state["active"])}
        return native, current, options, bool(cfg.get("core_local_text"))

    def _snapshot(self):
        pools = discover(self.host.context)
        native, current, options, lock = self._read()
        if plan.WORLD in options:
            options[plan.WORLD].update(service_identity.review_paths(self.host.context, pools))
        revision = _digest([self.state, pools, native, current, options, lock,
                            self.routes.generation, self.sc.config.participation_backend, self.sc.config.routing_backend])
        return pools, _safe_models(native), _safe_models(current), options, lock, revision

    def protect_profiles(self, profiles):
        from ..sdk.model_profiles import _validate, get_profiles
        indexed = _validate(profiles)
        saved = {r["provider_id"]: r for r in get_profiles()}
        for pid in _managed(self.state["active"]).values():
            if saved.get(pid) != indexed.get(pid):
                raise ValueError("方案正在使用该模型，请先切换或恢复原配置，再修改其本地档案。")

    def _activate(self, entry):
        sc = self.sc
        cfg = load_full_core_config(sc)
        native = {**cfg, **self._native}
        values = _group(_managed(entry))
        core = values.pop(plan.CORE, {})
        new_cfg = {**native, **core}
        previous = self.routes.layers
        try:
            self.routes.publish(self.host.handle, values)
            sc.apply_config(CoreConfig.from_mapping(new_cfg), persist=False)
            sync_runtime_tuning(sc, new_cfg)
            sc.runtime_tuning["_models_local_text"] = bool(entry and entry["form"]["local_text"])
            self.host.hub.llm.chat_generation += 1
            if any(k.endswith("embedding_provider_id") for k in _managed(entry) | _managed(self.state["active"])):
                self.host.hub.llm.clear_embed_cache()
        except Exception:
            self.routes.publish(self.host.handle, previous)
            sc.apply_config(CoreConfig.from_mapping(cfg), persist=False)
            sync_runtime_tuning(sc, cfg)
            sc.runtime_tuning["_models_local_text"] = self.local_text
            raise
        self._native = {k: native[k] for k in core}
        self._managed = core

    def _templates(self, form, pools, native):
        preference = (self.state["active"] or {}).get("preferred_main", "")
        return plan.templates(form, pools, native, preference)

    def overview(self):
        pools, native, current, options, lock, revision = self._snapshot()
        active = self.state["active"]
        form = copy.deepcopy(active["form"]) if active else plan.suggest(native, pools, options)
        suggestions = plan.suggest(native, pools, options)
        previous = self.state["previous"]
        messages = []
        plan.check_review(current, pools, options, messages, messages, local=self.local_text)
        inactive = set(_group(_managed(active))) - {plan.CORE, *options}
        if inactive:
            messages.append("部分方案任务的插件未加载。可恢复原配置，或加载对应插件再切换。")
        if self.corrupt:
            messages.append("保存的方案数据无法读取。已保留原配置，请检查数据库备份。")
        for task in plan.metadata():
            key, role = task["key"], task["role"]
            if key not in native or not current.get(key):
                continue
            item = by_id(pools, current[key], "chat" if role in plan.TEXT or role == "vision" else role)
            label = task["group"] + " · " + task["label"]
            if not item:
                messages.append(label + "的服务不可用。")
            elif key == plan.CORE + ".vision_provider" and "astra_vision" in item:
                cfg = self.sc.runtime_tuning
                scope = cfg.get("astra_vision_scope")
                if (scope not in ("groups", "groups_private") or not cfg.get("media_understand_reply_enabled")
                        or cfg.get("media_privacy_strict", True) or lock or self.local_text):
                    messages.append("Astra 图像识别尚未开启或受隐私设置限制。可在配置中心调整。")
                elif item["images"] is not True:
                    messages.append("Astra 当前未声明图片能力，无法识图。")
                elif not item["astra_vision"]:
                    messages.append("所选提供商未通过 Astra 识图检查，请在 AstrBot 核对模型和服务地址。")
                else:
                    where = "群聊和私聊" if scope == "groups_private" else "群聊"
                    video = ""
                    if group_video.enabled(cfg):
                        video = "，群视频会发送采样画面" + ("和音轨" if cfg["astra_group_video"] == "av" else "")
                    messages.append(f"已允许 Astra 处理{where}中选中的图片{video}。内容发送至所选提供商。")
            elif role == "vision" and not item["vision"]:
                messages.append(label + "未通过本地识图检查。")
        return dict(revision=revision, pools=pools, form=form, suggested=suggestions,
                    title=active["title"] if active else "各插件原配置", active=bool(active),
                    previous=previous["title"] if previous else "", presets=copy.deepcopy(self.state["presets"]),
                    templates=self._templates(form, pools, native), tasks=plan.tasks(native, current, form),
                    options=options, protected=lock, warnings=messages, roles=plan.ROLES,
                    repeated=plan.duplicate_count(native), participation=self.sc.config.participation_backend,
                    routing=self.sc.config.routing_backend)

    def _draft(self, payload, snapshot):
        pools, native, current, options, lock, revision = snapshot
        _version(revision, payload.get("revision"))
        action = payload.get("action", "switch")
        if action == "undo":
            if not self.state["previous"]:
                raise ValueError("没有可撤销的切换。")
            proposed = copy.deepcopy(self.state["previous"])
            candidate = proposed if proposed.get("form") else None
        elif action == "release":
            candidate = None
        elif action == "switch":
            form = copy.deepcopy(plan.validate_form(payload.get("form")))
            title = "自定义"
            active = self.state["active"]
            seed = active["form"] if active else plan.suggest(native, pools, options)
            if "template_base" in payload:
                base = plan.validate_form(payload["template_base"])
                # Preserve edited drafts. An untouched local plan follows the command preset.
                restore = (active or {}).get("preferred_main") or native.get(plan.PRIMARY)
                templates = plan.templates(base, pools, native, restore if base == seed else "", draft=True)
            else:
                templates = self._templates(seed, pools, native)
            template = next((t for t in templates if payload.get("template") == t["id"]), None)
            if payload.get("template") and not template:
                raise ValueError("未知的模型预设，请重新选择。")
            if template:
                if template["missing"] or template["form"] != form:
                    raise ValueError("预设条件未满足或已修改，请按自定义选择重新预览。")
                title = template["title"]
            for name, saved in self.state["presets"].items():
                if not template and form == saved and (not payload.get("name") or name == payload["name"]):
                    title = name
            preferred_main = (active or {}).get("preferred_main") or seed["main"]
            candidate = {"form": form, "title": title,
                         "preferred_main": preferred_main if form["local_text"] else form["main"]}
        else:
            raise ValueError("未知的模型操作。")
        if candidate:
            form = candidate["form"]
            checks = plan.inspect_plan(form, native, current, pools, options, core_local=lock)
        else:
            form = {**dict.fromkeys(plan.ROLES, ""), "links": {}, "local_text": False}
            checks = {"notes": ["恢复各插件自己的模型设置，原有独立配置仍会生效。"],
                      "blocked": [], "embedding_change": False}
            plan.check_review(native, pools, options, checks["notes"], checks["notes"])
        items = plan.tasks(native, current, form)
        old = _managed(self.state["active"])
        changes = []
        for item in items:
            linked = item["key"] in old
            if item["after"] != item["before"] or item["managed"] != linked:
                changes.append({**item, "was_managed": linked})
                if item["role"] == "embedding" and item["before"] != item["after"]:
                    checks["embedding_change"] = True
                    if options[item["module"]].get("indexed"):
                        msg = f'{item["group"]}已有向量索引，不能直接切换向量空间。'
                        if not any("索引" in m for m in checks["blocked"]):
                            checks["blocked"].append(msg)
        before = self.state["active"]
        if _managed(candidate) == old and (candidate or {}).get("form") == (before or {}).get("form"):
            checks["blocked"].append("与当前方案一致，无需再次应用。")
        removed = set(_group(old)) | set(_group(_managed(candidate)))
        removed -= {plan.CORE, *options}
        if removed and candidate:
            checks["blocked"].append("请先加载涉及的扩展再修改方案，以核对其本机配置和索引。")
        if removed and not candidate:
            if any(key.split(".", 1)[0] in removed and key.endswith(".embedding_provider_id") for key in old):
                checks["blocked"].append("请先加载使用向量方案的扩展以检查索引。")
            else:
                checks["notes"].append("当前未加载的扩展会在下次启动时恢复原设置。")
        if self.corrupt:
            checks["blocked"].append("保存的方案数据需要修复。")
        if candidate:
            if form["decision"] and self.sc.config.participation_backend != "jev":
                checks["notes"].append("当前未启用 Jev，原生抉择选择会保留，接话策略不会自动切换。")
            if form["local_text"] and not self.local_text:
                checks["notes"].append("未登记或不可用的文本模型会被拒绝，私聊也会受到限制。")
        if self.local_text and not form["local_text"]:
            checks["notes"].append("本次会退出全本地文本限制。其他任务仍遵循各自的隐私设置。")
        if any(c["key"] == plan.PRIVATE and c["before"] != c["after"] for c in changes):
            checks["notes"].append("私聊回复使用的提供商将改变。请核实所选服务可处理私聊内容。")
        title = candidate["title"] if candidate else "各插件原配置"
        checks.update(changes=changes, title=title, action=action,
                      ticket=_digest([revision, action, candidate, changes]), local_text=form["local_text"])
        return checks, candidate

    def preview(self, payload):
        return self._draft(payload, self._snapshot())[0]

    def _write(self, data, action, details, activate=False):
        if self.corrupt or self.host.handle.disposed:
            raise ValueError("请先重新加载当前插件。")
        old = self.state
        data["serial"] = old["serial"] + 1
        published = False
        try:
            with self.store.transaction() as db:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                if self.store.get_kv(_KEY, _empty()) != old:
                    raise ValueError("方案已被其他管理员修改，请刷新。")
                if activate:
                    self._activate(data["active"])
                    published = True
                self.store.set_kv(_KEY, data)
                self.host.record_audit("admin", "core", "model_" + action, details)
        except Exception:
            if published:
                self._activate(old["active"])
            raise
        self.state = data
        self.pending.clear()

    def commit(self, payload):
        checks, target = self._draft(payload, self._snapshot())
        if checks["blocked"]:
            raise ValueError(checks["blocked"][0])
        _version(checks["ticket"], payload.get("ticket"))
        if payload.get("confirm") is not True or (checks["embedding_change"] and payload.get("confirm_embedding") is not True):
            raise ValueError("请确认切换影响范围及向量索引风险。")
        data = copy.deepcopy(self.state)
        data["previous"] = None if checks["action"] == "undo" else (
            data["active"] or {"title": "各插件原配置", "form": None})
        data["active"] = target
        self._write(data, checks["action"], {"tasks": [c["key"] for c in checks["changes"]]}, activate=True)
        return self.overview()

    def preset(self, payload):
        snapshot = self._snapshot()
        _version(snapshot[-1], payload.get("revision"))
        if payload.get("confirm") is not True:
            raise ValueError("保存或移除方案需要确认。")
        data = copy.deepcopy(self.state)
        name = _name(payload.get("name"))
        saved = data["presets"]
        action = payload.get("action", "save")
        if action == "delete" and name in saved:
            del saved[name]
        elif action == "save":
            if name not in saved and len(saved) >= _LIMIT:
                raise ValueError("最多保留 24 个自定义方案。")
            pools, native, current, options, lock, _ = snapshot
            form = plan.validate_form(payload.get("form"))
            checks = plan.inspect_plan(form, native, current, pools, options, core_local=lock)
            if checks["blocked"]:
                raise ValueError(checks["blocked"][0])
            saved[name] = copy.deepcopy(form)
        else:
            raise ValueError("未找到指定方案。")
        self._write(data, "preset_" + action, {"count": len(saved)})
        return self.overview()


def bind_models(host):
    center = host.model_center = ModelCenter(host)
    host.handle.register_api("GET", _PATH, lambda **kw: center.overview(), summary="模型中心与当前任务")
    for suffix, fn, title in (("preview", center.preview, "预览模型变更"),
                              ("apply", center.commit, "应用或撤销模型切换"),
                              ("presets", center.preset, "管理模型预设")):
        def dispatch(body=None, _fn=fn, **kw):
            if not isinstance(body, dict):
                raise ValueError("请提交模型方案。")
            return _fn(body)
        host.handle.register_api("POST", _PATH + "/" + suffix, dispatch, summary=title)
