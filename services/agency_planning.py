"""Bounded choices for a single life or conversation. No access to transport."""

from __future__ import annotations

from typing import Any

from ..sdk.agency import KINDS, PLACES, SAFE_CHAIN, SIGNS, labels, words
from ..sdk.growth import plain

OPS = {
    "taste": "给自己的日常口味留一个暂时判断，填 topic、text、disposition、sources、cues",
    "mood": "短暂的兴致或厌倦，字段同 taste，三天淡出",
    "pattern": "从不同成果认识自己，填 topic、text、cues、supports（至少两个 p 编号，含当前目标）",
    "reconsider": "改掉一个旧想法，填 facet_id 和该类新内容及依据",
    "forget": "放下不再适用的个人偏好或自我认识，填 facet_id",
    "browse": "从本群找一段获准回看的相关材料，query 填 2 至 24 字的事物，不查人",
    "revisit": "重新打开旧稿或自己的收藏，填 item_id",
    "link": "将两份不同材料联系起来，填 sources 和 text，仅记为自己的联想",
    "collect": "做一件自己的纪念物，填 work_title、text、position，不当作他人赠送",
    "arrange": "移动或重新布置自己的物件，填 object_id 和 position",
    "redesign": "修改自己的纪念物，填 object_id、work_title 和 text，保留原位置",
    "shelve": "收起一件藏品，填 object_id",
    "pastime": "随兴写一句给自己看的东西，填 topic 和 text，可以没有用途",
    "discard": "丢掉自己的私人随记，填 facet_id",
}
_PROVEN = {"read", "compare", "write", "revise", "collect", "consider", "reflect", "continue_project",
           "wiki_search", "link", "revisit", "browse"}
_NOTICE = (
    "你可以暂时改变主意或什么都不做。可额外填 attention 对象，pull 为0至3的整数（0只顺其自然，3很想继续），"
    "question 是没解决的疑问，cues 是一到五个可能让你想起它的事物或场景短语，不写人名，"
    "pause_reason 是搁置原因，plan 是最多三条可以随时推翻的想法。after_hours 是希望隔多久回顾。"
    "新建或转向后有兴趣马上试一步，可填 again=true。"
    "标有 feedback 的材料是对具体版本的回应，可能是纠正、分歧或玩笑，不等于赞同。"
    "喜欢、厌倦和习惯都只描述自己，不给别人定性，不能覆盖核心身份或正式观点。"
)


def enrich(frame: dict, material: dict, admit: Any, goals: dict) -> dict:
    if not frame.get("agency"):
        return {}
    facets, objects = {}, {}
    ids = {g["thread_id"] for g in goals.values()}
    ranked = sorted(frame.get("facets", []),key=lambda row:row["thread_id"] not in ids)
    for f in ranked:
        if f["kind"] == "pastime" or len(facets) >= 6 or not admit(f):
            continue
        facets["f"+str(len(facets)+1)] = f
    for obj in frame.get("objects", []):
        if obj["thread_id"] in ids and len(objects) < 6 and admit(obj):
            objects["o"+str(len(objects)+1)] = obj
    material["可选意愿"] = _NOTICE
    material["近期倾向，仅供参考"] = {
        k: [f["kind"], f["topic"], SIGNS[f["disposition"]], f["content"], f["strength"]]
        for k, f in facets.items()
    }
    material["自己的藏品"] = {
        k: [o["name"], PLACES[o["position"]]] for k, o in objects.items()
    }
    if not frame["umo"]:
        material["闲暇"] = ("可以 choice=wander 随意留下只给自己看的文字，填 title、text，不必给它设目标。"
                           "也可以 choice=daydream 回看、改写或丢掉私人随记，此轮不能对外分享。")
    return {"agency": True, "facets": facets, "objects": objects, "active_count":material["目前的目标数"],
            "private_notes": [x for x in frame.get("facets", []) if x["kind"] == "pastime"][:8]}


def intention(obj: dict, data: dict, ctx: dict) -> None:
    if not ctx.get("agency"):
        return
    info = obj.get("attention")
    if info and not isinstance(info, dict):
        raise ValueError("invalid_attention")
    if info:
        safe = {}
        if "pull" in info:
            if type(info["pull"]) is not int or info["pull"] not in range(4):
                raise ValueError("invalid_attention")
            safe["pull"] = info["pull"]
        for key in ("question", "pause_reason"):
            if key in info:
                safe[key] = words(info[key], 100, required=False)
        if "cues" in info:
            safe["cues"] = labels(info["cues"])
        if "plan" in info:
            safe["plan"] = labels(info["plan"], 3, 90)
        data["attention"] = {**data.get("attention", {}), **safe}
    if data["operation"] == "pause" and data.get("reason"):
        data.setdefault("attention", {}).setdefault("pause_reason", data["reason"])
    if data["operation"] == "resume":
        data.setdefault("attention", {})["pause_reason"] = ""
    if obj.get("again") is True and data["operation"] in SAFE_CHAIN | {"create", "reshape", "resume"}:
        data["again"] = True


def menu(ctx: dict, ops: set, extra: dict) -> None:
    g = ctx["selected"]
    tid = g["thread_id"]
    editable = {k: row for k, row in ctx["facets"].items() if row["thread_id"] == tid}
    own = {k: row for k, row in ctx["objects"].items() if row["thread_id"] == tid}
    ctx.update(editable=editable, own=own)
    if g["status"] == "active":
        ops.add("collect")
        if g["umo"]:
            ops.add("browse")
        else:
            ops.add("pastime")
        if ctx["sources"]:
            ops.update({"taste", "mood"})
        if len(ctx["sources"]) >= 2:
            ops.add("link")
        if editable:
            ops.update({"reconsider", "forget"})
            extra["可改的倾向"] = list(editable)
        if own:
            ops.update({"arrange", "redesign", "shelve"})
            extra["可布置的藏品"] = {k: [v["name"],v["description"],PLACES[v["position"]]] for k,v in own.items()}
        eligible = {row["thread_id"] for row in ctx["goals"].values()
                    if row["status"] in {"active", "completed"} and not row["share_blocked"]}
        history = [e for e in ctx["events"] if e["thread_id"] in eligible and e["operation"] in _PROVEN][:8]
        ctx["experiences"] = {f"p{i}": x for i, x in enumerate(history, 1)}
        if len({x["signature"] for x in history}) >= 2 and any(x["thread_id"] == tid for x in history):
            ops.add("pattern")
            extra["自我认识的依据"] = {k: [v["operation"], plain(v["result"], 90)]
                                    for k, v in ctx["experiences"].items()}
        library = {k: (o["name"], o["description"]) for k, o in ctx["objects"].items()}
        library.update({k: (row["work_title"], row["work_text"]) for k, row in ctx["goals"].items()
                        if row["work_text"] and not row["share_blocked"]})
        ctx["library"] = library
        if library:
            ops.add("revisit")
            extra["可回顾的条目"] = {k: v[0] for k, v in library.items()}
        extra["位置"] = PLACES
        extra["口味选项"] = SIGNS
    if "offer" in ops:
        extra["可以分享给"] = ctx.get("audiences", {})
        extra["分享规则"] = "多个候选时须按意愿填 audience 编号，拿不准就留着。"
    if ctx.get("chain"):
        ops.intersection_update(SAFE_CHAIN | {"leave"})
        # Require new information or a different operation between two identical steps.
        ops.discard(ctx["chain"][0])
        extra["刚才确实完成"] = ctx["chain"]
    if ctx.get("steps_left", 0) > 1:
        extra["继续探索"] = "需要根据这一步的实际结果再选一步时，额外写 again=true，随时可以停止。"
    extra["可用能力"].update({k: OPS[k] for k in sorted(ops) if k in OPS})
    extra["可用能力"] = {k: v for k, v in extra["可用能力"].items() if k in ops}


def parse(obj: dict, data: dict, ctx: dict, selected: list) -> None:
    op = data["operation"]
    data.pop("again", None)
    intention(obj, data, ctx)
    if op == "offer":
        targets = ctx.get("targets", {})
        target_key = str(obj.get("audience") or "")
        if not target_key and len(targets) == 1:
            target_key = next(iter(targets))
        if target_key not in targets:
            raise ValueError("invalid_audience")
        data.update(target_umo=targets[target_key], proactive=True, audience=target_key)
    if op == "browse":
        data["query"] = words(obj.get("query"), 24)
        if len(data["query"]) < 2:
            raise ValueError("invalid_lookup")
    if op == "revisit":
        item = ctx["library"].get(str(obj.get("item_id")))
        if not item:
            raise ValueError("unknown_item")
        data["result"] = "重看自己的创作《"+item[0]+"》："+plain(item[1], 240)
    if op == "link":
        if len({r["ref"] for r in selected}) < 2:
            raise ValueError("missing_sources")
        data["perspective"] = words(obj.get("text"), 160)
        data["result"] = "联想到（不确定）"+data["perspective"]
    if op in {"arrange", "redesign", "shelve"}:
        item = ctx["own"].get(str(obj.get("object_id")))
        if not item:
            raise ValueError("unknown_object")
        data.update(object_id=item["object_id"], object_revision=item["revision"])
    if op in {"collect", "redesign"}:
        data.update(work_title=words(obj.get("work_title"), 48), text=words(obj.get("text"), 180))
    if op in {"arrange", "collect"}:
        pos = str(obj.get("position") or "album")
        if pos not in PLACES:
            raise ValueError("unknown_place")
        data["position"] = pos
    kind = op
    if op in {"forget", "reconsider"}:
        facet = ctx["editable"].get(str(obj.get("facet_id")))
        if not facet:
            raise ValueError("unknown_facet")
        data.update(facet_id=facet["facet_id"], facet_revision=facet["revision"])
        kind = facet["kind"] if op == "reconsider" else op
    if kind in KINDS:
        sign = str(obj.get("disposition") or "unsure")
        if sign not in SIGNS:
            raise ValueError("invalid_disposition")
        data.update(topic=words(obj.get("topic"), 36), text=words(obj.get("text"), 160),
                    disposition=sign, cues=labels(obj.get("cues") or []))
        if kind in {"mood", "taste"}:
            if not selected:
                raise ValueError("missing_basis")
            data["basis"] = [r["ref"] for r in selected]
        if kind == "pattern":
            ids = obj.get("supports")
            if (not isinstance(ids, list) or not 2 <= len(ids) <= 4 or
                    any(not isinstance(i, str) or i not in ctx["experiences"] for i in ids) or len(set(ids)) != len(ids)):
                raise ValueError("invalid_proof")
            data["supports"] = [ctx["experiences"][i]["event_id"] for i in ids]


def private_note(obj: dict, ctx: dict) -> dict:
    if not ctx.get("agency") or ctx["lane"]:
        raise ValueError("private_scope_required")
    if obj.get("choice") == "daydream":
        return {"operation": "daydream" if ctx["private_notes"] else "leave"}
    return {"operation": "pastime", "topic": words(obj.get("title"), 36),
            "text": words(obj.get("text"), 160), "private_only": True}
