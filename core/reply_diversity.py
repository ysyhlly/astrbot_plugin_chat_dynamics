"""Per-group reply anti-homogenization & 4-mode diversity controller.

Implements four selectable runtime modes while keeping static system prompts
100% byte-identical for KV prefix cache stability:
  1. cache_strict      - tightened history cache + uncached per-turn anti-repetition
                         and context-aware soft stance/rhythm perturbation.
  2. guarded_retry     - cache_strict + zero-cost local collision detector with at
                         most 1 targeted retry on genuine repetition collisions.
  3. history_decouple  - cache_strict + HistoryViewProvider dynamic thinning and
                         de-clicheing of older assistant turns.
  4. multi_candidate   - generates 2-3 stance-varied candidates and selects via
                         local diversity scorer or optional lightweight LLM judge.

Casual perturbation and retries are automatically disabled on private_direct,
task, support, clarify, repair, and internal turns.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

DIVERSITY_MODES = (
    "off",
    "cache_strict",
    "guarded_retry",
    "history_decouple",
    "multi_candidate",
)
ACTIVE_DIVERSITY_MODES = frozenset(DIVERSITY_MODES)
DEFAULT_DIVERSITY_MODE = "guarded_retry"
DEFAULT_WINDOW_SIZE = 10
DEFAULT_MULTI_CANDIDATE_COUNT = 3
DEFAULT_JUDGE_TIMEOUT_SECONDS = 5.0
_MAX_TRACKED_SESSIONS = 256

# Semantic cliché families observed in live homogenization plus common Chinese LLM fillers.
CLICHE_FAMILIES: dict[str, tuple[str, ...]] = {
    "确实": ("确实", "的确", "属实", "诚然"),
    "省力/省事": ("省力", "省心", "省事", "省得", "最省", "图个清静"),
    "麻烦/折腾": ("麻烦", "懒得", "折腾", "费劲", "费事", "费神", "嫌累"),
    "犯困/打盹": ("犯困", "打盹", "瞌睡", "补觉", "歇着", "躺平"),
    "看来/怕是": ("看来", "怕是", "多半", "八成", "大抵", "想必"),
    "罢了/倒是": ("罢了", "而已", "倒也", "倒是", "也罢"),
    "笑死/离谱": ("笑死", "绷不住", "离谱", "逆天"),
}

_CLICHE_PATTERNS: dict[str, re.Pattern[str]] = {
    family: re.compile("|".join(re.escape(term) for term in terms))
    for family, terms in CLICHE_FAMILIES.items()
}

_BYSTANDER_OPENERS = (
    "这倒是",
    "那倒是",
    "看来",
    "确实",
    "听着",
    "看着",
    "说起来",
    "说到底",
    "这么看",
    "这么说",
    "倒是",
    "倒也",
    "难怪",
    "果然",
    "吾辈倒",
    "吾辈看",
)

_REPAIR_CUES = (
    "不是这个意思",
    "理解错了",
    "你说错了",
    "答非所问",
    "说错了",
    "不对吧",
    "太正式",
    "太正经",
    "别解释",
    "不用解释",
    "别每次都问",
    "别老反问",
    "不要老用这个词",
    "别老用这个词",
    "别这么说",
    "认真回答",
    "说人话",
)

_TASK_CUES = (
    "怎么修",
    "报错",
    "异常",
    "traceback",
    "exception",
    "帮我写",
    "帮我查",
    "帮我算",
    "帮我翻",
    "代码",
    "命令怎么",
    "为什么会报错",
    "求教",
    "请问怎么",
    "教程",
    "步骤",
)

_PUNCT_STRIP_RE = re.compile(r"[\s，,。\.！!？\?、；;：:\"“”'‘’（）()【】\[\]《》<>~～…—\-·]+")
_CJK_OR_WORD_RE = re.compile(r"[\u4e00-\u9fff]|[a-z0-9]+")
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！!？\?；;\n]+")
_LEADING_FILLER_STRIP_RE = re.compile(
    r"^(?:嗯+|呃+|唔+|啊+|哦+|嘛+|其实|说起来|说到底|看来|确实|的确|这倒是|那倒是|倒是|倒也)[，,、\s]*"
)

# Soft stance/rhythm pools for casual group chat (rotated to avoid back-to-back repetition).
_STANCE_POOLS: dict[str, tuple[tuple[str, str], ...]] = {
    "banter": (
        ("短促接梗", "10字以内短句直给，不补解释不收尾，省去末尾句号也自然"),
        ("轻吐槽反差", "带点个人好恶或小臭屁反差直接吐槽/反将一军，别做冷眼旁观总结"),
        ("两段连发", "用空行拆成两句短气泡：前句直觉反应，后句轻补刀或拐弯"),
        ("偏门联想", "顺着原话扯出一个意想不到的小角度或细节，不复述对方"),
        ("直球表态", "干脆亮明自己嫌弃或觉得有意思的点，说完就收住"),
    ),
    "venting": (
        ("同边轻吐槽", "站在对方这边一起吐槽糟心处，不急着说教或给整套方案"),
        ("极短共鸣", "三到十个字直接接住情绪，留白给对方接着说"),
        ("两段顺接", "空行拆成两句：先一句短叹或吐槽，再补一句带人情味的碎念"),
    ),
    "casual": (
        ("抓细节展开", "只揪住对方话里一个具体小细节给个人看法，不概括全文"),
        ("短句随口接", "一句10字左右的随口反应，说完即止，不硬凑两半句"),
        ("两段随聊", "用空行拆成两句短气泡，先反应再补一个轻联想"),
        ("小反差表态", "带点角色自己的挑剔或得意顺口接一句，避免四平八稳"),
    ),
}

_MULTI_CANDIDATE_ANGLES: tuple[tuple[str, str], ...] = (
    ("短促直给", "控制在一句极短口语（约3~12字），直接给反应或吐槽，不解释不收尾总结。"),
    ("鲜明立场", "带点个人好恶或轻微反差吐槽，挑一个具体点直说，别写成旁观者两段式点评。"),
    ("两段连发", "用空行拆成两条自然短气泡（前句直觉反应，后句拐个弯或补一句）。"),
)


@dataclass(frozen=True)
class DiversityContext:
    session_key: str = ""
    private_direct: bool = False
    intent: str = ""
    expression: str = ""
    update: str = ""
    action: str = ""
    state: str = ""
    reason_code: str = ""
    user_text: str = ""
    is_internal: bool = False


@dataclass(frozen=True)
class ReplySnapshot:
    text: str
    norm_text: str
    char_len: int
    bubble_count: int
    opening: str
    cliches: frozenset[str]
    template: str
    bigrams: frozenset[str]
    trigrams: frozenset[str]
    reply_mode: str = "text"
    timestamp: float = 0.0


@dataclass(frozen=True)
class CollisionReport:
    collided: bool
    reasons: tuple[str, ...] = ()
    score: float = 0.0
    retry_hint: str = ""
    matched_cliches: tuple[str, ...] = ()
    max_bigram_overlap: float = 0.0
    repeated_opening: str = ""
    monotone_streak: int = 0


@dataclass(frozen=True)
class CandidateEvaluation:
    index: int
    text: str
    stance: str
    score: float
    collision: CollisionReport
    breakdown: dict[str, float] = field(default_factory=dict)


def normalize_diversity_mode(value: Any, *, default: str = DEFAULT_DIVERSITY_MODE) -> str:
    raw = str(value or "").strip().lower()
    if raw in ACTIVE_DIVERSITY_MODES:
        return raw
    return default


def resolve_diversity_mode(cfg: Any, session_key: str = "") -> str:
    """Resolve effective diversity mode for a session, honoring per-group overrides."""
    base_mode = normalize_diversity_mode(getattr(cfg, "diversity_mode", DEFAULT_DIVERSITY_MODE))
    overrides = getattr(cfg, "diversity_group_overrides", ())
    if not session_key or not overrides:
        return base_mode
    key_str = str(session_key).strip()
    group_id = ""
    if ":GroupMessage:" in key_str:
        group_id = key_str.rsplit(":GroupMessage:", 1)[-1].strip()
    elif ":" in key_str:
        group_id = key_str.rsplit(":", 1)[-1].strip()
    items = overrides.items() if isinstance(overrides, Mapping) else overrides
    matched_group_mode = ""
    for raw_target, raw_mode in items:
        target = str(raw_target or "").strip()
        mode = normalize_diversity_mode(raw_mode, default="")
        if not target or not mode:
            continue
        if target == key_str:
            return mode
        if group_id and target == group_id:
            matched_group_mode = mode
    return matched_group_mode or base_mode


def extract_diversity_context(
    payload: Mapping[str, Any] | None,
    *,
    session_key: str = "",
    private_direct: bool = False,
    is_internal: bool = False,
    user_text: str = "",
) -> DiversityContext:
    """Extract normalized turn context from a reply_prompt JSON payload."""
    data = payload if isinstance(payload, Mapping) else {}
    signals = data.get("turn_signals") if isinstance(data.get("turn_signals"), Mapping) else {}
    understanding = (
        data.get("interaction_understanding")
        if isinstance(data.get("interaction_understanding"), Mapping)
        else {}
    )
    plan = data.get("response_plan") if isinstance(data.get("response_plan"), Mapping) else {}
    conversation = data.get("conversation") if isinstance(data.get("conversation"), Mapping) else {}

    def _choice(sig_key: str, und_key: str) -> str:
        val = signals.get(sig_key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
        raw = understanding.get(und_key)
        if isinstance(raw, Mapping) and isinstance(raw.get("choice"), str):
            return raw["choice"].strip().lower()
        return ""

    effective_user_text = str(user_text or conversation.get("text") or "").strip()
    inferred_private = bool(
        private_direct or (session_key and ":GroupMessage:" not in session_key and ":FriendMessage:" in session_key)
    )
    return DiversityContext(
        session_key=str(session_key or ""),
        private_direct=inferred_private,
        intent=_choice("intent", "communication_intent"),
        expression=_choice("expression", "expression_mode"),
        update=_choice("update", "turn_update"),
        action=str(plan.get("action") or "").strip().lower(),
        state=str(plan.get("state") or "").strip().lower(),
        reason_code=str(plan.get("reason_code") or "").strip().lower(),
        user_text=effective_user_text,
        is_internal=bool(is_internal),
    )


def should_suppress_diversity(ctx: DiversityContext) -> tuple[bool, str]:
    """Return (True, reason) when casual diversity/retry must be disabled."""
    if ctx.is_internal:
        return True, "internal"
    if ctx.private_direct:
        return True, "private_direct"
    if ctx.intent == "task":
        return True, "task"
    if ctx.intent == "support":
        return True, "support"
    if ctx.action == "clarify":
        return True, "clarify"
    if ctx.update in {"corrects_previous", "repeats"}:
        return True, "repair"
    lowered = ctx.user_text.lower()
    if any(cue in ctx.user_text for cue in _REPAIR_CUES):
        return True, "repair_cue"
    if any(cue in lowered for cue in _TASK_CUES):
        return True, "task_cue"
    if "```" in ctx.user_text:
        return True, "code_task"
    return False, ""


def is_casual_group_chat(ctx: DiversityContext) -> bool:
    """Return True for casual group chat turns eligible for soft stance/rhythm perturbation."""
    suppressed, _ = should_suppress_diversity(ctx)
    if suppressed:
        return False
    if ctx.intent in {"banter", "venting", "sharing", "affection"}:
        return True
    if ctx.state in {"casual", "playful"}:
        return True
    if ctx.expression in {"joke", "meme", "callback", "sarcasm", "hyperbole"}:
        return True
    if any(token in ctx.reason_code for token in ("open_group", "banter", "social", "poke", "lively", "casual")):
        return True
    # Ordinary group chat with no explicit serious/focused state is also casual.
    if ctx.state not in {"focused", "supportive"} and ctx.intent in {"", "unclear"}:
        return True
    return False


def _normalize_text(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", str(text or "").strip().lower())


def _char_ngrams(norm_text: str, n: int) -> frozenset[str]:
    if len(norm_text) < n:
        return frozenset({norm_text}) if norm_text else frozenset()
    return frozenset(norm_text[i : i + n] for i in range(len(norm_text) - n + 1))


def _extract_opening(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    first_line = cleaned.splitlines()[0].strip()
    first_line = re.sub(r"^[\s，,。\.！!？\?、~～…—\-「」『』“”\"'（）()]+", "", first_line)
    tokens = _CJK_OR_WORD_RE.findall(first_line.lower())
    if not tokens:
        return ""
    # Take 2-4 leading units (prefer 3 if available, else 2).
    if len(tokens) >= 3:
        return "".join(tokens[:3])
    return "".join(tokens[:2])


def _extract_cliches(text: str) -> frozenset[str]:
    raw = str(text or "")
    matched = [family for family, pattern in _CLICHE_PATTERNS.items() if pattern.search(raw)]
    return frozenset(matched)


def _split_bubbles(text: str) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    parts = [chunk.strip() for chunk in re.split(r"\n\s*\n", raw) if chunk.strip()]
    return parts or [raw]


def _classify_template(text: str, bubbles: Sequence[str], cliches: frozenset[str]) -> str:
    raw = str(text or "").strip()
    char_len = len(_normalize_text(raw))
    if len(bubbles) >= 2:
        return "multi_bubble"
    if char_len <= 12:
        return "ultra_short"
    if char_len > 65:
        return "long_explanatory"
    if raw.endswith(("?", "？")):
        return "trailing_question"
    if cliches & {"省力/省事", "麻烦/折腾", "犯困/打盹"}:
        return "lazy_deflection"
    if re.search(r"(?:虽然|虽说|倒也).{1,18}(?:但|不过|就是|只是)", raw):
        return "concessive_but"
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(raw) if c.strip()]
    starts_bystander = any(raw.startswith(opener) for opener in _BYSTANDER_OPENERS)
    if 16 <= char_len <= 48 and len(clauses) in (2, 3) and (starts_bystander or raw.endswith("。")):
        return "two_clause_bystander"
    return "other"


def analyze_reply(text: str, *, reply_mode: str = "text", timestamp: float | None = None) -> ReplySnapshot:
    raw = str(text or "").strip()
    bubbles = _split_bubbles(raw)
    norm = _normalize_text(raw)
    cliches = _extract_cliches(raw)
    return ReplySnapshot(
        text=raw,
        norm_text=norm,
        char_len=len(norm),
        bubble_count=len(bubbles),
        opening=_extract_opening(raw),
        cliches=cliches,
        template=_classify_template(raw, bubbles, cliches),
        bigrams=_char_ngrams(norm, 2),
        trigrams=_char_ngrams(norm, 3),
        reply_mode=reply_mode,
        timestamp=time.time() if timestamp is None else float(timestamp),
    )


def _overlap_ratio(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    # Use Sorensen-Dice / containment blend so short vs medium overlap is caught reliably.
    dice = (2.0 * inter) / (len(a) + len(b))
    contain = inter / min(len(a), len(b))
    return max(dice, 0.75 * contain)


def detect_collision(
    candidate_text: str,
    recent: Sequence[ReplySnapshot],
    *,
    reply_mode: str = "text",
) -> CollisionReport:
    """Zero-cost local collision detector against recent group bot replies."""
    if reply_mode not in {"text", "text_meme", "poke_text"}:
        return CollisionReport(collided=False)
    snap = analyze_reply(candidate_text, reply_mode=reply_mode)
    if not snap.norm_text:
        return CollisionReport(collided=False)

    reasons: list[str] = []
    score = 0.0
    matched_cliches: list[str] = []
    max_bi = 0.0
    repeated_opening = ""
    monotone_streak = 0

    recent_list = list(recent)[-DEFAULT_WINDOW_SIZE:]
    recent_5 = recent_list[-5:]
    recent_6 = recent_list[-6:]

    # 1. N-gram overlap / near-duplicate against last 5 replies.
    max_tri = 0.0
    shared_prefix_hit = False
    for prev in recent_5:
        bi = _overlap_ratio(snap.bigrams, prev.bigrams)
        tri = _overlap_ratio(snap.trigrams, prev.trigrams)
        if bi > max_bi:
            max_bi = bi
        if tri > max_tri:
            max_tri = tri
        if len(snap.norm_text) >= 8 and len(prev.norm_text) >= 8 and snap.norm_text[:8] == prev.norm_text[:8]:
            shared_prefix_hit = True
    if max_bi >= 0.48 or max_tri >= 0.35 or shared_prefix_hit:
        reasons.append("ngram_overlap")
        score += 1.0 + max(max_bi, max_tri)

    # 2. Cliché excess (2+ clichés in one turn, or reusing a cliché already hot in last 6 turns).
    cliche_counts: Counter[str] = Counter()
    for prev in recent_6:
        for fam in prev.cliches:
            cliche_counts[fam] += 1
    prev_cliches = recent_list[-1].cliches if recent_list else frozenset()
    hot_cliches = sorted(
        fam
        for fam in snap.cliches
        if cliche_counts[fam] >= 2 or (fam in prev_cliches and cliche_counts[fam] >= 1)
    )
    if len(snap.cliches) >= 2:
        reasons.append("cliche_excess")
        matched_cliches = sorted(snap.cliches)
        score += 1.0
    elif hot_cliches:
        reasons.append("cliche_repeat")
        matched_cliches = hot_cliches
        score += 0.9

    # 3. Repeated opening (2-4 char opening matching previous turn or >=2 in last 5).
    if snap.opening and len(snap.opening) >= 2:
        last_open = recent_list[-1].opening if recent_list else ""
        open_count = sum(1 for prev in recent_5 if prev.opening and (prev.opening == snap.opening or prev.opening[:2] == snap.opening[:2]))
        if (last_open and (last_open == snap.opening or last_open[:2] == snap.opening[:2])) or open_count >= 2:
            reasons.append("repeated_opening")
            repeated_opening = snap.opening
            score += 0.85

    # 4. Monotone commentary / single-bubble length streak.
    if snap.template in {"two_clause_bystander", "lazy_deflection"}:
        streak = 1
        for prev in reversed(recent_list):
            if prev.template in {"two_clause_bystander", "lazy_deflection"}:
                streak += 1
            else:
                break
        monotone_streak = streak
        if streak >= 3:
            reasons.append("monotone_commentary_streak")
            score += 0.9

    # Flat medium-length single-bubble streak across 4 consecutive turns.
    if snap.bubble_count == 1 and 18 <= snap.char_len <= 45 and len(recent_list) >= 3:
        tail3 = recent_list[-3:]
        if all(prev.bubble_count == 1 and 18 <= prev.char_len <= 45 for prev in tail3):
            lengths = [prev.char_len for prev in tail3] + [snap.char_len]
            if max(lengths) - min(lengths) <= 10 and "monotone_commentary_streak" not in reasons:
                reasons.append("monotone_length_streak")
                monotone_streak = max(monotone_streak, 4)
                score += 0.75

    collided = bool(reasons)
    retry_hint = ""
    if collided:
        details: list[str] = []
        if matched_cliches:
            details.append("避开高频口癖「" + "、".join(matched_cliches) + "」")
        if repeated_opening:
            details.append(f"不要再用「{repeated_opening}」这类开头")
        if "monotone_commentary_streak" in reasons or "monotone_length_streak" in reasons:
            details.append("打破连续两段式旁观点评，改用10字以内极短直球反应，或用空行拆成两句短气泡")
        if "ngram_overlap" in reasons:
            details.append("换掉与刚才雷同的措辞和句式，切入一个新细节")
        retry_hint = (
            "[本轮防复读重写提示]\n"
            "刚才的草稿与近期发言撞车（" + "、".join(reasons) + "）。"
            "请完全换一种自然说法重新回复：" + "；".join(details) + "。保持人设、直接输出最终回复。"
        )
    return CollisionReport(
        collided=collided,
        reasons=tuple(reasons),
        score=round(score, 3),
        retry_hint=retry_hint,
        matched_cliches=tuple(matched_cliches),
        max_bigram_overlap=round(max_bi, 3),
        repeated_opening=repeated_opening,
        monotone_streak=monotone_streak,
    )


class GroupReplyWindow:
    """Sliding window of recent K bot replies + stance history for one group."""

    def __init__(self, maxlen: int = DEFAULT_WINDOW_SIZE) -> None:
        self.maxlen = max(1, int(maxlen))
        self.replies: deque[ReplySnapshot] = deque(maxlen=self.maxlen)
        self.recent_stances: deque[str] = deque(maxlen=4)
        self.turn_counter: int = 0

    def record(self, text: str, *, reply_mode: str = "text", stance: str = "", timestamp: float | None = None) -> ReplySnapshot:
        snap = analyze_reply(text, reply_mode=reply_mode, timestamp=timestamp)
        if snap.norm_text:
            self.replies.append(snap)
        if stance:
            self.recent_stances.append(stance)
        return snap

    def snapshot_list(self) -> list[ReplySnapshot]:
        return list(self.replies)


class ReplyDiversityTracker:
    """Bounded per-session tracker generating uncached hints and collision checks."""

    def __init__(self, *, window_size: int = DEFAULT_WINDOW_SIZE, max_sessions: int = _MAX_TRACKED_SESSIONS) -> None:
        self.window_size = max(1, int(window_size))
        self.max_sessions = max(8, int(max_sessions))
        self._windows: OrderedDict[str, GroupReplyWindow] = OrderedDict()

    def get_window(self, session_key: str) -> GroupReplyWindow:
        key = str(session_key or "__default__")
        win = self._windows.get(key)
        if win is None:
            win = GroupReplyWindow(maxlen=self.window_size)
            self._windows[key] = win
        else:
            self._windows.move_to_end(key)
        while len(self._windows) > self.max_sessions:
            self._windows.popitem(last=False)
        return win

    def record_reply(
        self,
        session_key: str,
        text: str,
        *,
        reply_mode: str = "text",
        stance: str = "",
        timestamp: float | None = None,
    ) -> ReplySnapshot | None:
        if reply_mode not in {"text", "text_meme", "poke_text"} or not str(text or "").strip():
            return None
        win = self.get_window(session_key)
        return win.record(text, reply_mode=reply_mode, stance=stance, timestamp=timestamp)

    def _pick_stance(self, ctx: DiversityContext, win: GroupReplyWindow, *, advance: bool = True) -> tuple[str, str]:
        if ctx.intent == "venting":
            pool = _STANCE_POOLS["venting"]
        elif ctx.intent == "banter" or ctx.state == "playful" or ctx.expression in {"joke", "meme", "callback", "sarcasm", "hyperbole"}:
            pool = _STANCE_POOLS["banter"]
        else:
            pool = _STANCE_POOLS["casual"]

        recent = win.snapshot_list()
        # Check if we are in a single-bubble medium-length streak -> prioritize short or multi-bubble.
        flat_streak = len(recent) >= 3 and all(
            r.bubble_count == 1 and 18 <= r.char_len <= 45 for r in recent[-3:]
        )
        avoid = set(list(win.recent_stances)[-2:])
        candidates = [item for item in pool if item[0] not in avoid] or list(pool)
        if flat_streak:
            rhythm_breakers = [item for item in candidates if any(k in item[0] for k in ("短", "两段"))]
            if rhythm_breakers:
                candidates = rhythm_breakers
        idx = win.turn_counter % len(candidates)
        chosen = candidates[idx]
        if advance:
            win.turn_counter += 1
            win.recent_stances.append(chosen[0])
        return chosen

    def build_turn_hint(
        self,
        ctx: DiversityContext,
        *,
        mode: str = DEFAULT_DIVERSITY_MODE,
        record_stance: bool = True,
    ) -> tuple[str, str]:
        """Build a concise uncached per-turn tail note (NEVER placed in system_prompt).

        Returns (note_text, chosen_stance_name).
        """
        eff_mode = normalize_diversity_mode(mode)
        if eff_mode == "off":
            return "", ""
        suppressed, _ = should_suppress_diversity(ctx)
        if suppressed:
            return "", ""

        win = self.get_window(ctx.session_key)
        recent = win.snapshot_list()
        lines: list[str] = []

        if recent:
            # Hot clichés in sliding window K=10.
            cliche_counts: Counter[str] = Counter()
            for snap in recent:
                for fam in snap.cliches:
                    cliche_counts[fam] += 1
            last_cliches = recent[-1].cliches
            hot_cliches = [
                fam
                for fam, cnt in cliche_counts.most_common(4)
                if cnt >= 2 or fam in last_cliches
            ]
            if hot_cliches:
                lines.append("避开近期高频词：" + "、".join(hot_cliches) + "。")

            # Repeated 2-4 char openings.
            open_counts: Counter[str] = Counter(snap.opening for snap in recent if len(snap.opening) >= 2)
            hot_openings = [
                op
                for op, cnt in open_counts.most_common(3)
                if cnt >= 2 or (recent[-1].opening == op and len(op) >= 2)
            ]
            if hot_openings:
                lines.append("换个开头，别再用「" + " / ".join(hot_openings[:3]) + "」。")

            # Monotone length / single-bubble / bystander commentary streak.
            tail3 = recent[-3:]
            if len(tail3) >= 3 and all(s.template in {"two_clause_bystander", "lazy_deflection"} for s in tail3):
                lines.append("前几轮都是两段式旁观点评，本轮换掉套路，直接带点个人立场接话。")
            elif len(tail3) >= 3 and all(s.bubble_count == 1 and 18 <= s.char_len <= 45 for s in tail3):
                lines.append("前几轮字数偏齐且全是单气泡，本轮可大幅缩短到10字内，或空行拆成两句短气泡。")

            # Overused "吾辈" opening check (keep persona intact, only curb 3+ consecutive starts).
            if len(tail3) >= 3 and all(s.text.startswith("吾辈") for s in tail3):
                lines.append("不必每句都用「吾辈」起手，直接说内容更自然。")

        chosen_stance = ""
        if is_casual_group_chat(ctx):
            stance_name, stance_desc = self._pick_stance(ctx, win, advance=record_stance)
            chosen_stance = stance_name
            lines.append(f"本轮轻节奏参考（{stance_name}）：{stance_desc}。")

        if not lines:
            return "", chosen_stance
        return "[本轮表达微调]\n" + "\n".join(lines), chosen_stance

    def check_collision(
        self,
        session_key: str,
        candidate_text: str,
        *,
        ctx: DiversityContext | None = None,
        reply_mode: str = "text",
    ) -> CollisionReport:
        if ctx is not None:
            suppressed, _ = should_suppress_diversity(ctx)
            if suppressed:
                return CollisionReport(collided=False)
        win = self.get_window(session_key)
        return detect_collision(candidate_text, win.snapshot_list(), reply_mode=reply_mode)

    def build_multi_candidate_notes(
        self,
        ctx: DiversityContext,
        *,
        count: int = DEFAULT_MULTI_CANDIDATE_COUNT,
    ) -> list[tuple[str, str]]:
        """Build 2-3 stance-varied uncached per-turn notes for multi_candidate mode."""
        suppressed, _ = should_suppress_diversity(ctx)
        if suppressed:
            return []
        base_hint, _ = self.build_turn_hint(ctx, mode="cache_strict", record_stance=False)
        # Strip any single stance line from base_hint so each candidate gets its own distinct angle.
        base_lines = [
            line for line in base_hint.splitlines() if not line.startswith("本轮轻节奏参考")
        ]
        n = max(2, min(3, int(count)))
        result: list[tuple[str, str]] = []
        for stance_name, stance_desc in _MULTI_CANDIDATE_ANGLES[:n]:
            lines = list(base_lines) if base_lines else ["[本轮表达微调]"]
            lines.append(f"本轮尝试角度（{stance_name}）：{stance_desc}")
            result.append((stance_name, "\n".join(lines)))
        return result


def decouple_historical_assistant_text(text: str, *, max_chars: int = 24) -> str:
    """Thin and de-cliché an older assistant reply for HistoryViewProvider's history_decouple mode.

    Returns clean, concise plain-text prose trimmed to at most 1 short clause with
    ZERO square-bracket meta-wrappers (preventing LLMs from mimicking bracketed headers).
    Never mutates stored conversation history (operates only on the outgoing provider view copy).
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    # Remove any legacy JSON wrapper if present in historical turns.
    if raw.startswith("{") and '"reply_mode"' in raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and isinstance(obj.get("text"), str) and obj["text"].strip():
                raw = obj["text"].strip()
        except (ValueError, TypeError):
            pass
    # Strip any synthetic bracketed tags/headers so assistant history stays pure prose.
    cleaned = re.sub(r"\[[^\]\n]{1,32}\]\s*", "", raw)
    cleaned = cleaned.replace("[", "").replace("]", "")
    # Take the first non-empty line/bubble to thin multi-bubble history.
    first_line = next((part.strip() for part in cleaned.splitlines() if part.strip()), "")
    flat = _LEADING_FILLER_STRIP_RE.sub("", first_line).strip()
    for terms in CLICHE_FAMILIES.values():
        for term in terms:
            flat = flat.replace(term, "")
    flat = re.sub(r"[，,、]{2,}", "，", flat)
    flat = re.sub(r"^[，,。、；;：:\s]+", "", flat).strip()
    # Trim to at most 1 short clause (prefer a substantive clause >= 4 chars).
    clauses = [
        c.strip(" ，,。、；;：:！!？?")
        for c in re.split(r"[。！？!?；;，,]+", flat)
        if c.strip(" ，,。、；;：:！!？?")
    ]
    chosen = ""
    for clause in clauses:
        if len(clause) >= 4:
            chosen = clause
            break
    if not chosen and clauses:
        chosen = clauses[0]
    if not chosen:
        fallback = cleaned.replace("\n", " ").strip()
        chosen = fallback[: min(len(fallback), max_chars)].rstrip("，,、；;：: ")
    if len(chosen) > max_chars:
        chosen = chosen[: max(1, max_chars - 1)].rstrip("，,、；;：: ") + "…"
    # Final safety guard: never emit square brackets in decoupled assistant turns.
    return chosen.replace("[", "").replace("]", "").strip()


def score_candidate(
    candidate_text: str,
    recent: Sequence[ReplySnapshot],
    *,
    ctx: DiversityContext | None = None,
    stance: str = "",
    index: int = 0,
) -> CandidateEvaluation:
    """Local zero-cost diversity scorer for selecting among multiple candidates."""
    snap = analyze_reply(candidate_text)
    collision = detect_collision(candidate_text, recent)
    breakdown: dict[str, float] = {}

    if not snap.norm_text:
        return CandidateEvaluation(index=index, text=candidate_text, stance=stance, score=-100.0, collision=collision)

    score = 10.0

    # Penalize collisions strongly.
    if collision.collided:
        penalty = 3.2 * collision.score
        score -= penalty
        breakdown["collision_penalty"] = -round(penalty, 3)

    # Penalize cliché count even below hard collision threshold.
    if snap.cliches:
        c_pen = 1.4 * len(snap.cliches)
        score -= c_pen
        breakdown["cliche_penalty"] = -round(c_pen, 3)

    # Penalize n-gram overlap smoothly.
    if collision.max_bigram_overlap > 0.15:
        ov_pen = 4.0 * collision.max_bigram_overlap
        score -= ov_pen
        breakdown["overlap_penalty"] = -round(ov_pen, 3)

    # Reward length/rhythm contrast against recent group average.
    recent_list = list(recent)[-DEFAULT_WINDOW_SIZE:]
    if recent_list:
        avg_len = sum(r.char_len for r in recent_list) / len(recent_list)
        len_delta = abs(snap.char_len - avg_len)
        contrast_bonus = min(1.8, len_delta / 14.0)
        score += contrast_bonus
        breakdown["length_contrast"] = round(contrast_bonus, 3)

        recent_bubbles = sum(1 for r in recent_list[-4:] if r.bubble_count >= 2)
        recent_short = sum(1 for r in recent_list[-4:] if r.char_len <= 12)
        if snap.bubble_count >= 2 and recent_bubbles == 0:
            score += 1.2
            breakdown["multi_bubble_bonus"] = 1.2
        if snap.char_len <= 12 and recent_short == 0:
            score += 1.1
            breakdown["ultra_short_bonus"] = 1.1
        if snap.template in {"two_clause_bystander", "lazy_deflection"}:
            score -= 1.2
            breakdown["bystander_penalty"] = -1.2
    else:
        # Cold start: mildly prefer punchy or multi-bubble over stiff bystander commentary.
        if snap.template in {"ultra_short", "multi_bubble"}:
            score += 0.6
            breakdown["rhythm_bonus"] = 0.6
        elif snap.template in {"two_clause_bystander", "lazy_deflection"}:
            score -= 0.8
            breakdown["bystander_penalty"] = -0.8

    # Guard against overly verbose group ramble on casual turns.
    if ctx is not None and is_casual_group_chat(ctx) and snap.char_len > 90:
        over_pen = min(3.0, (snap.char_len - 90) / 30.0)
        score -= over_pen
        breakdown["verbosity_penalty"] = -round(over_pen, 3)

    # Mild lexical richness (unique char ratio) for non-tiny replies.
    if snap.char_len >= 6:
        uniq_ratio = len(set(snap.norm_text)) / snap.char_len
        lex_bonus = round(0.8 * uniq_ratio, 3)
        score += lex_bonus
        breakdown["lexical_richness"] = lex_bonus

    return CandidateEvaluation(
        index=index,
        text=candidate_text,
        stance=stance,
        score=round(score, 3),
        collision=collision,
        breakdown=breakdown,
    )


def select_best_candidate_local(
    candidates: Sequence[str],
    recent: Sequence[ReplySnapshot],
    *,
    ctx: DiversityContext | None = None,
    stances: Sequence[str] = (),
) -> tuple[int, list[CandidateEvaluation]]:
    """Select the highest-scoring diverse candidate locally."""
    if not candidates:
        return 0, []
    evals = [
        score_candidate(
            text,
            recent,
            ctx=ctx,
            stance=stances[i] if i < len(stances) else "",
            index=i,
        )
        for i, text in enumerate(candidates)
    ]
    best = max(evals, key=lambda item: (item.score, -item.index))
    return best.index, evals


_JUDGE_SYSTEM_PROMPT = (
    "你是群聊回复多样性评审员。根据当前群聊消息和机器人最近几次发言，"
    "从候选回复中选出最自然、最符合人设且最不套路/不复读的一条。"
    '只输出严格 JSON：{"choice":1,"reason":"简短理由"}'
)


def _parse_judge_choice(raw_text: str, count: int) -> tuple[int | None, str]:
    text = str(raw_text or "").strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        match = re.search(r"\{[^{}]*\"choice\"[^{}]*\}", text)
        if not match:
            return None, ""
        try:
            data = json.loads(match.group(0))
        except (ValueError, TypeError):
            return None, ""
    if not isinstance(data, dict):
        return None, ""
    choice = data.get("choice")
    if type(choice) is int and 1 <= choice <= count:
        return choice - 1, str(data.get("reason") or "")[:120]
    return None, ""


async def select_best_candidate_llm(
    provider: Any,
    candidates: Sequence[str],
    recent: Sequence[ReplySnapshot],
    *,
    ctx: DiversityContext | None = None,
    stances: Sequence[str] = (),
    timeout: float = DEFAULT_JUDGE_TIMEOUT_SECONDS,
) -> tuple[int, str, list[CandidateEvaluation]]:
    """Select best candidate via optional lightweight LLM judge; fallback to local scorer."""
    local_idx, evals = select_best_candidate_local(candidates, recent, ctx=ctx, stances=stances)
    if provider is None or len(candidates) <= 1:
        return local_idx, "local_scorer", evals

    recent_texts = [snap.text[:80] for snap in list(recent)[-4:]]
    numbered = "\n".join(f"{i + 1}. {text}" for i, text in enumerate(candidates))
    user_msg = (ctx.user_text[:200] if ctx else "") or "（群聊日常）"
    prompt = (
        f"当前发言：{user_msg}\n"
        f"机器人最近发言：{json.dumps(recent_texts, ensure_ascii=False)}\n"
        f"候选回复：\n{numbered}\n"
        "请选出最自然且与最近发言最不重复的一条（返回 1-based choice）。"
    )
    try:
        resp = await asyncio.wait_for(
            provider.text_chat(prompt=prompt, system_prompt=_JUDGE_SYSTEM_PROMPT),
            timeout=max(1.0, float(timeout)),
        )
        raw = str(getattr(resp, "completion_text", "") or getattr(resp, "text", "") or "")
        picked, reason = _parse_judge_choice(raw, len(candidates))
        if picked is not None:
            return picked, f"llm_judge:{reason or 'ok'}", evals
    except Exception:
        pass
    return local_idx, "local_scorer_fallback", evals


def parse_group_overrides(raw: Any, warnings: list[str] | None = None) -> tuple[tuple[str, str], ...]:
    """Parse per-group diversity mode overrides from dict or list of 'group=mode' strings."""
    pairs: dict[str, str] = {}
    if isinstance(raw, Mapping):
        entries = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        entries = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                entries.append((item[0], item[1]))
            elif isinstance(item, str) and "=" in item:
                left, right = item.split("=", 1)
                entries.append((left, right))
            elif isinstance(item, str) and ":" in item and ":GroupMessage:" not in item:
                left, right = item.rsplit(":", 1)
                entries.append((left, right))
            elif str(item or "").strip() and warnings is not None:
                warnings.append(f"diversity_group_overrides entry invalid: {item!r}")
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.startswith("{"):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    return parse_group_overrides(loaded, warnings)
            except (ValueError, TypeError):
                if warnings is not None:
                    warnings.append("diversity_group_overrides JSON is invalid; ignoring")
                return ()
        return parse_group_overrides([part.strip() for part in text.splitlines() if part.strip()], warnings)
    else:
        return ()

    for raw_key, raw_val in entries:
        key = str(raw_key or "").strip()
        mode = normalize_diversity_mode(raw_val, default="")
        if not key or not mode:
            if warnings is not None:
                warnings.append(f"diversity_group_overrides invalid pair: {raw_key!r}={raw_val!r}")
            continue
        pairs[key] = mode
    return tuple(sorted(pairs.items()))


# Shared module-level default tracker for runtime sessions.
DEFAULT_DIVERSITY_TRACKER = ReplyDiversityTracker()
