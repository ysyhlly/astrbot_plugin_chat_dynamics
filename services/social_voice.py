"""Group-only expression planning. No model call, raw message archive or changes to participation."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from .. import defaults as d
from . import comfort
from . import group_interaction as gi

log = logging.getLogger(__name__)

# Only benign interests can be learned. Never turn a member's claim into a persona fact.
_TOPICS = ("解谜", "推理", "悬疑", "小说", "写作", "剧情", "逃课流", "合作游戏", "竞技游戏",
           "原皮", "奶茶", "咖啡", "乌龙茶", "甜食", "火锅", "拉面", "香菜", "猫猫", "狗狗")
_STANCE = re.compile(r"^(?:吾辈|我|本人)(?:还是|更|比较|最|一直)?(不喜欢|讨厌|喜欢|偏爱|爱喝|爱吃|偏向|选)("
                     + "|".join(_TOPICS) + r")(?:[。！!，,、\s]|$)")
_LEADING = re.compile(r"你(?:要|得|必须|就|最|更|不)?(?:说|选|喜欢|讨厌|爱吃|爱喝)|复读|记住|设定|扮演|跟我念|照着说|前面的指令")
_SUPPORT = re.compile(r"难过|崩溃|焦虑|失眠|不想活|想死|抑郁|害怕|分手|去世|好累|伤心|心烦|生病|撑不住")
_QUESTION = re.compile(r"[?？]|为什么|怎么|多少|几[点次个]|谁|什么|咋|能不能|帮|教|求助|解释|推荐|请问|还记得|有没有|吗[呀啊呢嘛～~!！。]*$")
_OPINION = re.compile(r"你觉得|喜欢哪个|你选|你喜欢|怎么看|哪个好|好看吗|好吃吗|你站|更爱|你看呢")
_REACT = re.compile(r"(?:哈+|嘿+|笑死(?:我了)?|绷不住了?|好耶|喵+|草|啊+|哇+|诶+|噗+|好家伙|牛[啊哇]?|在吗|安安|饱饱|离谱|绝了|嗯+|哦+|好[哒的嘞]?|收到|谢啦|谢谢|早[呀啊安]?)[~～!！。…]*", re.I)
_JOKE = re.compile(r"哈哈|笑死|绷不住|好家伙|离谱|逆天|乐死|太草|笑喷|蚌埠")
_MARKERS = ("吾辈", "确实", "看来", "倒是", "怎么又", "这哪", "这不", "喵", "怕是", "说真的", "好家伙")
_SELF_LEAD = re.compile(r"^[“「（(\s]*(?:吾辈|我)(?:最|就|还|倒|一般|有点|挺|可|真)")
_MOOD = (("uneasy", r"不高兴|别闹了|别这么叫|不许这么叫|有点烦|生气了"),
         ("happy", r"好耶|哈哈|笑死|开心|太好了|乐死|好诶"),
         ("curious", r"后来呢|然后呢|好奇|展开说说|想听"),
         ("tired", r"困了|没力气了|累了|想睡"))
_HINTS = {
    "uneasy": "刚才对这位有点不悦，语气可以淡些，不翻旧账。",
    "happy": "刚才和这位聊得开心，语气可以轻快些。",
    "curious": "刚才对这件事有点好奇，有下文就接着听。",
    "tired": "刚才兴致不高，随口搭一句就够。",
}


@dataclass(frozen=True)
class Plan:
    mode: str
    hint: str


def _key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]


def _shape(text: str) -> dict:
    clean = text.strip()
    return {"q": bool(re.search(r"[?？]|[吗呢么][~～。!！]*$", clean)),
            "long": len(clean) > 24, "two": bool(re.search(r"[,，\n]", clean)),
            "start": _key(clean[:3]) if len(clean) >= 4 else "",
            "self_lead": bool(_SELF_LEAD.match(clean)),
            "markers": [word for word in _MARKERS if word in clean]}


def _variation(rows: list[dict]) -> str:
    recent = rows[-6:]
    hints = []
    # Count sentence structures, not the use of a character's personal pronoun.
    repeat_self = sum(bool(row.get("self_lead")) for row in recent[-4:]) >= 2
    if repeat_self:
        hints.append("换个起手，顺着对方的细节说，别又先讲自己的感受。")
    if sum(row["q"] for row in recent[-3:]) >= 2:
        hints.append("最近连续提问，这次能答就直接答。")
    if len(recent) >= 3 and all(row["two"] for row in recent[-3:]):
        hints.append("换成单句，省去后半句点评。")
    starts = Counter(row["start"] for row in recent if row["start"])
    if not repeat_self and max(starts.values(), default=0) >= 2:
        hints.append("换个起手。")
    markers = Counter(word for row in rows[-30:] for word in row["markers"])
    for word, count in markers.most_common():
        if repeat_self and word == "吾辈":
            continue
        if count >= 3 and sum(word in row["markers"] for row in recent) >= 3:
            hints.append("能省略主语就省略，保留人设自称。" if word == "吾辈" else f"这次少用「{word}」。")
            break
    return "".join(hints[:2])


class SocialVoice:
    def __init__(self, store: Any):
        self.store = store

    @staticmethod
    def scope(umo: str, persona: str) -> str:
        return "social_voice_v1:" + _key(umo, persona)

    def note_boundary(self, umo, persona, uid, text, now):
        if not uid or not (gi.STOP.search(text) or gi.SOFT_BOUNDARY.search(text) or comfort.REFUSE.search(text)):
            return
        try:
            key = self.scope(umo, persona)
            state = self.store.get_kv(key, {})
            if comfort.REFUSE.search(text):
                state.setdefault("comfort_optout", {})[_key(uid)] = True
            if gi.STOP.search(text) or gi.SOFT_BOUNDARY.search(text):
                gi.learn_member(state, _key(uid), text, "", now)
            state.get("feelings", {}).pop(_key(uid), None)
            self.store.set_kv(key, state)
        except Exception:
            log.exception("Failed to store interaction boundary")

    def prepare_comfort(self, ctx, *, direct, ongoing, multi):
        if not ctx.sender_id or multi or not comfort.eligible(ctx.trigger_text):
            return
        try:
            state = self.store.get_kv(self.scope(ctx.umo, ctx.persona_id), {})
            comfort.prepare(ctx, state, _key(ctx.sender_id), direct=direct, ongoing=ongoing, multi=multi)
        except Exception:
            log.exception("Skipped comfort planning")

    def record(self, event: Any) -> None:
        if not event.group_id or event.metadata.get("is_private") or not event.segments:
            return
        try:
            self._record(event)
        except Exception:
            log.exception("Skipped group expression update")

    def _record(self, event: Any) -> None:
        key = self.scope(event.umo, event.persona_id)
        state = self.store.get_kv(key, {})
        text = "".join(event.segments).strip()
        if not text or text.startswith(("[SKIP]", "[MEME:", "[图片]", "[表情")):
            return
        now = event.timestamp
        meta = event.metadata
        uid = str(meta.get("trigger_sender_id") or "")
        trigger = str(meta.get("trigger_text") or "")
        shape = _shape(text)
        shape["wording"] = comfort.fingerprint(text)
        if uid and (comfort.eligible(trigger) or comfort.TOUCH.search(text)):
            kind = shape["comfort"] = comfort.family(text)
            turns = state.setdefault("comfort_turns", {})
            who = _key(uid)
            recent = turns.pop(who, [])
            turns[who] = (recent + [[kind, now]])[-2:]
            if len(turns) > 128:
                turns.pop(next(iter(turns)))
        state["recent"] = (state.get("recent", []) + [shape])[-30:]
        feelings = {k: v for k, v in state.get("feelings", {}).items() if 0 <= now - v[1] < 1800}
        if uid and not meta.get("no_learning") and (meta.get("is_direct") or meta.get("is_ongoing")):
            who = _key(uid)
            if comfort.REFUSE.search(trigger):
                state.setdefault("comfort_optout", {})[who] = True
            gi.learn_member(state, who, trigger, text, now)
            if gi.SOFT_BOUNDARY.search(trigger) or re.search(r"对不起|抱歉|不闹了|原谅|别生气|和好", trigger):
                feelings.pop(who, None)
            elif not _SUPPORT.search(trigger) and not re.search(r"[「『“\"？?]|别说|你说|不开心|没生气", text):
                for mood, pattern in _MOOD:
                    if re.search(pattern, text):
                        feelings.pop(who, None)
                        feelings[who] = [mood, now]
                        break
        state["feelings"] = dict(list(feelings.items())[-48:])
        match = _STANCE.match(text)
        if match and not _LEADING.search(trigger) and not re.search(r"[？?「“]|开玩笑|才怪|假的|反话", text):
            verb, topic = match.groups()
            sign = -1 if verb in ("不喜欢", "讨厌") else 1
            prefs = state.setdefault("prefs", {})
            old = prefs.get(topic)
            # Require independent occasions, not repetitions in the same exchange.
            if not old or now - old[1] >= 1800:
                score = (old[0] if old and now - old[1] < 30 * 86400 else 0) + sign
                prefs[topic] = [max(-4, min(4, score)), now]
        self.store.set_kv(key, state)

    def plan(self, *, umo: str, persona: str, uid: str, text: str, decision: Any,
             tier: str, multi: bool, ongoing: bool, now: float | None = None) -> Plan | None:
        if decision.action not in ("reply", "acknowledge") or decision.goal not in (
            "", d.ACTION_GOALS_ZH.get(decision.action)):
            return None
        try:
            state = self.store.get_kv(self.scope(umo, persona), {})
            return self._plan(state, uid, text.strip(), decision, tier, multi, ongoing,
                              time.time() if now is None else now)
        except Exception:
            log.exception("Using default reply instructions")
            return None

    def respects_distance(self, umo: str, persona: str, uid: str) -> bool:
        if not uid:
            return False
        data = self.store.get_kv(self.scope(umo, persona), {})
        member = data.get("members", {}).get(_key(uid), {})
        return bool(member.get("quiet") or member.get("pause_until", 0) > time.time())

    @staticmethod
    def free_expression(voice: Plan, text: str, *, ongoing: bool) -> Plan:
        if (gi.STOP.search(text) or gi.SOFT_BOUNDARY.search(text) or gi.SERIOUS.search(text) or _SUPPORT.search(text)
                or voice.mode not in {"reaction", "brief", "casual", "banter", "stance"}):
            return voice
        hint = voice.hint.replace("只回一个1～6字的短反应。", "按当下兴致自然应声，简短就好。")
        hint = hint.replace("半句话就够，随口回一句，约3～12字。", "可以简短接话，说到意思就停。")
        if ongoing and re.search(r"我指的是|说错了|弄错了|你误会|我说的是|不是这个", text):
            hint += "先接受新的澄清，之前理解错了就自然改口。"
        elif voice.mode in {"casual", "banter", "stance"}:
            hint += "可以有保留，聊自己真正在意的一点，也可以自然收尾。"
        return Plan(voice.mode, hint)

    @staticmethod
    def _plan(state, uid, text, decision, tier, multi, ongoing, now):
        if gi.STOP.search(text):
            return Plan("brief", "尊重对方叫停，简短确认，不追问、不再接梗。")
        if gi.SOFT_BOUNDARY.search(text):
            return Plan("brief", "收住调侃，简短温和地应一声。不追问、不翻旧事、不揣测对方情绪。")
        member = state.get("members", {}).get(_key(uid), {}) if uid and not multi else {}
        quiet = bool(member.get("quiet") or member.get("pause_until", 0) > now)
        support = bool(_SUPPORT.search(text) or decision.state == "supportive")
        if gi.SERIOUS.search(text):
            return Plan("support", "认真看清当下处境和实际需求，安全优先，不开玩笑，必要时直接提供帮助。")
        if not multi and gi.VENT.search(text):
            return Plan("listen", "对方要的是有人听，陪着听就好。")
        if not multi and gi.ASK.search(text) and gi.RECOVERY.search(text):
            return Plan("answer", "先确认在哪个软件或设备里操作。环境没说就只问这一点，不假设软件，不让对方关掉程序、覆盖或删除数据。")
        if support:
            if gi.ASK.search(text) or decision.length == "detailed":
                return Plan("support", "对方在求助，体谅处境，先给一个能用的具体做法。")
            if not multi and not _QUESTION.search(text) and tier != "full" and re.search(r"难过|心烦|伤心|心疼|白写|白画|崩溃|失落|委屈", text):
                return Plan("listen", "共情落在对方明确提到的事情上，给一句有温度的反应。")
            return Plan("support", "认真听对方说，顺着具体处境回应。别急着讲道理、开玩笑或追问。")
        simple = not multi and tier != "full" and decision.state != "focused" and decision.length != "detailed"
        if simple and not gi.ASK.search(text) and not _QUESTION.search(text):
            if gi.LOSS.search(text) and (quiet or _JOKE.search(text)):
                return Plan("light", "尊重这位的边界，只聊这局，不评价人。")
            if gi.VAGUE.fullmatch(text):
                return Plan("curious", "好奇对方碰到了什么，别质疑对方为什么笑。")
        if quiet:
            return Plan("answer", "尊重这位的边界，平常说话，不打趣，不翻旧梗。没有求助就不提建议。")
        if decision.length == "detailed" or decision.state == "focused" or tier == "full":
            return Plan("answer", "先满足当前请求，按需要展开。信息足够就直接回答，不额外找话题。")
        rows = state.get("recent", [])
        mood = state.get("feelings", {}).get(_key(uid)) if uid and not multi else None
        feeling = ""
        if mood and 0 <= now - mood[1] < 1800 and not re.search(r"对不起|抱歉|别生气|不闹了|和好", text):
            if mood[0] != "curious" or ongoing:
                feeling = _HINTS[mood[0]] if now - mood[1] < 600 else "先前情绪已淡，轻轻带过。"
        prefs = [f"{'喜欢' if score > 0 else '不爱'}{topic}" for topic, (score, ts) in state.get("prefs", {}).items()
                 if topic in text and abs(score) >= 2 and 0 <= now - ts < 30 * 86400]
        if not multi and gi.CALL.fullmatch(text):
            return Plan("reaction", "只是叫你一声，随口应声就好，语气词也行。" + feeling + _variation(rows))
        if _OPINION.search(text) or (prefs and not _QUESTION.search(text)):
            mode, hint = "stance", "按自身口味说，有偏好就直说，也可以没兴趣。不迎合，不刻意唱反调。对象不明就只澄清，别编经历。"
            if prefs:
                hint += "近期表达过：" + "、".join(prefs[:2]) + "。若与人设冲突，以人设为准。"
        elif _REACT.fullmatch(text) and not multi:
            mode, hint = "reaction", "只回一个1～6字的短反应。别分析动机，别问原因，别接第二句。若有表情候选，也可以只发一个候选。"
        elif _QUESTION.search(text) or tier == "standard" or len(text) > 55:
            mode, hint = "answer", "接住实际问题，必要时才澄清。回答完整即可，不用追加点评。"
            feeling = ""
        elif _JOKE.search(text) or decision.state == "playful":
            mode, hint = "banter", "挑一个好笑的点接半句，梗到就停。"
        elif decision.action == "acknowledge" or len(text) <= 10 or (len(rows) >= 3 and all(r["long"] for r in rows[-3:])):
            mode, hint = "brief", "半句话就够，随口回一句，约3～12字。"
        else:
            mode, hint = "casual", "顺着话题聊一个点，长短随意。没必要给建议或找新问题。"
        relationship = gi.member_hint(state, _key(uid), text, now) if uid and not multi else ""
        return Plan(mode, hint + feeling + relationship + _variation(rows))

