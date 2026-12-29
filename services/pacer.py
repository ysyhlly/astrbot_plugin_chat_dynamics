"""Natural segmented pacing delivery & style shaping backing the `chat.pacer` slot."""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from dataclasses import dataclass

from ..defaults import (
    DEFAULT_BASE_THINKING_DELAY,
    DEFAULT_CHARS_PER_SECOND,
    DEFAULT_INTER_BURST_INTERVAL,
    DEFAULT_MAX_FRAGMENT_CHARS,
    DEFAULT_MAX_REPLY_FRAGMENTS,
    DEFAULT_MAX_TYPING_DELAY,
    DEFAULT_MIN_FRAGMENT_CHARS,
    DEFAULT_MIN_TYPING_DELAY,
    DEFAULT_OPENING_FLOOR_WAIVE_ON_SLOW_GEN,
    DEFAULT_PRIVATE_DELAY_SCALE,
    LENGTH_MAX_FRAGMENTS,
)
from ..models import DecisionInput, GroupChatMode, PacedPlan, PacedSegment, ParticipationDecision
from . import group_interaction as gi

_ROBOTIC_SIGNOFFS = (
    re.compile(r"如果您?还有(?:其他|其它)?(?:任何)?问题[，,]?(?:请)?随时(?:问我|告诉我|找我|联系我)[。!！]?", re.I),
    re.compile(r"希望(?:这个|这些|我的)?(?:回答|解释|建议|内容|信息)?(?:能够|能|可以)?(?:帮到|帮助|对)(?:您|你)(?:有所帮助|有所启发|有用)?[。!！]?", re.I),
    re.compile(r"如果还有疑问[，,]?(?:欢迎|可以)继续提问[。!！]?", re.I),
    re.compile(r"祝(?:您|你)生活愉快[！!。]?", re.I),
    re.compile(r"作为(?:一个)?(?:AI|人工智能)(?:助手)?[，,]?", re.I),
    re.compile(r"随时乐意(?:为(?:您|你))?效劳[。!！]?", re.I),
    re.compile(r"很高兴能为(?:您|你)解答[。!！]?", re.I),
)
_PROTECTED_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`|\$\$[\s\S]*?\$\$|\$[^$\s][^$\n]*?\$|https?://\S+)")
_LATEX_RE = re.compile(r"\$\$[\s\S]+?\$\$|\$[^$\s][^$\n]*?\$")
_STRUCTURE_LINE_RE = re.compile(r"(?m)^\s*(?:[-*+] |\d+[.)] |\|)")
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"(?:"
    r"\[\s*(?:图片|图像|照片|表情包|动画表情|表情|贴纸|语音|视频|转发消息|合并转发|卡片消息"
    r"|image|img|photo|picture|sticker|meme|gif)"
    r"(?:\s*[:：][^\]\n]{0,80})?\s*\]"
    r"|"
    r"【\s*(?:图片|图像|表情包|动画表情|表情|贴纸)"
    r"(?:\s*[:：][^】\n]{0,80})?\s*】"
    r")",
    re.IGNORECASE,
)
_QUOTE_PAIRS: dict[str, str] = {"“": "”", "「": "」", "『": "』", '"': '"', "'": "'", "‘": "’"}


def _clean_placeholder_line(body: str) -> tuple[bool, str]:
    removed = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal removed
        start, end = match.span()
        if start > 0 and end < len(body) and _QUOTE_PAIRS.get(body[start - 1]) == body[end]:
            return match.group(0)
        removed = True
        return "\ue002"

    replaced = _MEDIA_PLACEHOLDER_RE.sub(_repl, body)
    if not removed:
        return False, body
    cleaned_body = re.sub(
        r"[ \t]*(?:\ue002[ \t]*)+",
        lambda m: " " if _needs_ascii_space(replaced, m.span()) else "",
        replaced,
    )
    return True, cleaned_body.strip(" \t")


def _clean_unprotected_media_placeholders(segment: str) -> str:
    """Strip unquoted media placeholder tags from one unprotected prose segment."""
    if not segment or not _MEDIA_PLACEHOLDER_RE.search(segment):
        return segment
    out_lines: list[str] = []
    changed_any = False
    for line in segment.splitlines(keepends=True):
        nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: len(line) - len(nl)] if nl else line
        removed_on_line, cleaned_body = _clean_placeholder_line(body)
        if not removed_on_line:
            out_lines.append(line)
            continue
        changed_any = True
        if cleaned_body:
            out_lines.append(cleaned_body + nl)
    if not changed_any:
        return segment
    return re.sub(r"(?:\r?\n){3,}", "\n\n", "".join(out_lines))


def _needs_ascii_space(text: str, span: tuple[int, int]) -> bool:
    start, end = span
    if start <= 0 or end >= len(text):
        return False
    left, right = text[start - 1], text[end]
    return left.isascii() and right.isascii() and (left.isalnum() or left == "_") and (right.isalnum() or right == "_")


def scale_delay(delay: float, factor: float = 1.0) -> float:
    clamped = max(0.5, min(2.5, float(factor)))
    return round(max(0.0, float(delay) * clamped), 3)


@dataclass(frozen=True, slots=True)
class ReplyRhythm:
    """Per-turn multipliers for the built-in pacer. Never shared across rooms or recipients."""

    opening: float = 1.0
    followup: float = 1.0


def reply_rhythm(inp: DecisionInput, decision: ParticipationDecision, *, multi: bool = False) -> ReplyRhythm:
    if inp.is_private or not decision.should_reply or decision.action not in ("reply", "acknowledge", "clarify"):
        return ReplyRhythm()
    direct = inp.explicit_mention or inp.explicit_reply_to_bot or inp.vocative_mention
    addressed = not multi and (direct or inp.ongoing_bot_thread)
    if addressed and (gi.SERIOUS.search(inp.text) or gi.ASK.search(inp.text) or decision.reason == "addressed_question"):
        return ReplyRhythm(0.75, 0.80)
    if decision.state == "supportive" or gi.VENT.search(inp.text):
        # Acknowledge promptly, then leave space to read the rest.
        return ReplyRhythm(0.80, 1.0) if addressed else ReplyRhythm()

    blocks = inp.context_blocks if isinstance(inp.context_blocks, dict) else {}
    world = blocks.get("world_state")
    busy = isinstance(world, dict) and world.get("state") in ("busy", "sleep")
    if busy:
        return ReplyRhythm(0.90, 1.0) if direct and addressed else ReplyRhythm()

    fast = inp.vibe_mode == GroupChatMode.FAST_BANTER
    if not addressed:
        return ReplyRhythm(1.0, 0.85) if fast and decision.state == "playful" else ReplyRhythm()
    extra = inp.extra if isinstance(inp.extra, dict) else {}
    familiarity = extra.get("familiarity", blocks.get("familiarity"))
    familiar = bool(inp.user_id and isinstance(familiarity, dict) and familiarity.get("level") == "high")
    if fast and (decision.state == "playful" or gi.PLAY.search(inp.text)):
        return ReplyRhythm(0.80, 0.70)
    if familiar and inp.ongoing_bot_thread:
        return ReplyRhythm(0.82, 0.80)
    return ReplyRhythm(0.90, 0.90) if direct else ReplyRhythm()


class StyleShaper:
    """Degrades overly formal AI assistant boilerplate into natural group chat prose."""

    def __init__(self, *, strip_markdown_in_banter: bool = True) -> None:
        self.strip_markdown_in_banter = strip_markdown_in_banter

    def clean_media_placeholders(self, text: str) -> str:
        """Strip unquoted hallucinated media placeholders (e.g. `[图片]`, `[表情包]`) while preserving code/quotes."""
        raw = str(text or "")
        if not raw:
            return ""
        parts = _PROTECTED_RE.split(raw)
        for idx in range(0, len(parts), 2):
            parts[idx] = _clean_unprotected_media_placeholders(parts[idx])
        return re.sub(r"(?:\r?\n){3,}", "\n\n", "".join(parts)).strip()

    def clean_robotic_signoffs(self, text: str) -> str:
        parts = _PROTECTED_RE.split(text or "")
        for idx in range(0, len(parts), 2):
            for pat in _ROBOTIC_SIGNOFFS:
                parts[idx] = pat.sub("", parts[idx])
        return re.sub(r"[\s\n]+$", "", "".join(parts)).strip()

    def strip_markdown(self, text: str) -> str:
        saved: list[str] = []
        marker = f"\ue000CD{uuid.uuid4().hex}X{{}}\ue001"

        def _save(match: re.Match[str]) -> str:
            saved.append(match.group(0))
            return marker.format(len(saved) - 1)

        out = _PROTECTED_RE.sub(_save, text)
        out = re.sub(r"^#{1,6}\s+", "", out, flags=re.MULTILINE)
        out = re.sub(r"\*\*([^*]+)\*\*", r"\1", out)
        out = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]*?\S)\*(?![\w*])", r"\1", out)
        out = re.sub(r"__([^_]+)__", r"\1", out)
        out = re.sub(r"(?<![A-Za-z0-9])_([^_\n]+)_(?![A-Za-z0-9])", r"\1", out)
        out = re.sub(r"~~([^~]+)~~", r"\1", out)
        out = re.sub(r"^>\s+", "", out, flags=re.MULTILINE)
        for i, block in enumerate(saved):
            out = out.replace(marker.format(i), block, 1)
        return out.strip()

    def adapt(self, text: str, mode: GroupChatMode) -> str:
        cleaned = self.clean_media_placeholders(text)
        cleaned = self.clean_robotic_signoffs(cleaned)
        if mode in {GroupChatMode.FAST_BANTER, GroupChatMode.CHILL_FADE} and self.strip_markdown_in_banter:
            cleaned = self.strip_markdown(cleaned)
        return cleaned.strip()


class BuiltinPacer:
    """Builtin `chat.pacer` slot provider: segments replies and computes human typing delays."""

    def __init__(
        self,
        *,
        style_shaper: StyleShaper | None = None,
        chars_per_second: float = DEFAULT_CHARS_PER_SECOND,
        base_thinking_delay: float = DEFAULT_BASE_THINKING_DELAY,
        min_typing_delay: float = DEFAULT_MIN_TYPING_DELAY,
        max_typing_delay: float = DEFAULT_MAX_TYPING_DELAY,
        inter_burst_interval: float = DEFAULT_INTER_BURST_INTERVAL,
        max_fragments: int = DEFAULT_MAX_REPLY_FRAGMENTS,
        max_fragment_chars: int = DEFAULT_MAX_FRAGMENT_CHARS,
        private_delay_scale: float = DEFAULT_PRIVATE_DELAY_SCALE,
        min_opening_floor: float | None = None,
        waive_floor_on_slow_gen: bool = DEFAULT_OPENING_FLOOR_WAIVE_ON_SLOW_GEN,
    ) -> None:
        self.style_shaper = style_shaper or StyleShaper()
        self.chars_per_second = max(1.0, float(chars_per_second))
        self.base_thinking_delay = max(0.0, float(base_thinking_delay))
        self.min_typing_delay = max(0.0, float(min_typing_delay))
        self.max_typing_delay = max(self.min_typing_delay, float(max_typing_delay))
        self.inter_burst_interval = max(0.0, float(inter_burst_interval))
        self.default_max_fragments = max(1, min(10, int(max_fragments)))
        self.default_max_fragment_chars = max(30, min(600, int(max_fragment_chars)))
        self.private_delay_scale = max(0.0, min(2.0, float(private_delay_scale)))
        self.min_opening_floor = (
            self.min_typing_delay if min_opening_floor is None else max(0.0, float(min_opening_floor))
        )
        self.waive_floor_on_slow_gen = bool(waive_floor_on_slow_gen)

    def configure(
        self,
        *,
        chars_per_second: float | None = None,
        base_thinking_delay: float | None = None,
        min_typing_delay: float | None = None,
        max_typing_delay: float | None = None,
        inter_burst_interval: float | None = None,
        max_fragments: int | None = None,
        max_fragment_chars: int | None = None,
        strip_markdown_in_banter: bool | None = None,
        private_delay_scale: float | None = None,
        min_opening_floor: float | None = None,
        waive_floor_on_slow_gen: bool | None = None,
    ) -> None:
        if chars_per_second is not None:
            self.chars_per_second = max(1.0, float(chars_per_second))
        if base_thinking_delay is not None:
            self.base_thinking_delay = max(0.0, float(base_thinking_delay))
        if min_typing_delay is not None:
            self.min_typing_delay = max(0.0, float(min_typing_delay))
            if self.max_typing_delay < self.min_typing_delay:
                self.max_typing_delay = self.min_typing_delay
        if max_typing_delay is not None:
            self.max_typing_delay = max(self.min_typing_delay, float(max_typing_delay))
        if inter_burst_interval is not None:
            self.inter_burst_interval = max(0.0, float(inter_burst_interval))
        if max_fragments is not None:
            self.default_max_fragments = max(1, min(10, int(max_fragments)))
        if max_fragment_chars is not None:
            self.default_max_fragment_chars = max(30, min(600, int(max_fragment_chars)))
        if strip_markdown_in_banter is not None:
            self.style_shaper.strip_markdown_in_banter = bool(strip_markdown_in_banter)
        if private_delay_scale is not None:
            self.private_delay_scale = max(0.0, min(2.0, float(private_delay_scale)))
        if min_opening_floor is not None:
            self.min_opening_floor = max(0.0, float(min_opening_floor))
        if waive_floor_on_slow_gen is not None:
            self.waive_floor_on_slow_gen = bool(waive_floor_on_slow_gen)

    @staticmethod
    def _preserve_structure(text: str) -> bool:
        return (
            any(tok in text for tok in ("`", "http://", "https://"))
            or _LATEX_RE.search(text) is not None
            or _STRUCTURE_LINE_RE.search(text) is not None
        )

    @staticmethod
    def _limit_fragments(parts: list[str], max_fragments: int) -> list[str]:
        cap = max(1, min(int(max_fragments), 10))
        if len(parts) <= cap:
            return list(parts)
        return [*parts[: cap - 1], "\n\n".join(parts[cap - 1 :])]

    def shape_and_fragment(
        self,
        text: str,
        mode: GroupChatMode,
        *,
        max_fragments: int = DEFAULT_MAX_REPLY_FRAGMENTS,
        min_fragment_chars: int = DEFAULT_MIN_FRAGMENT_CHARS,
        max_fragment_chars: int = DEFAULT_MAX_FRAGMENT_CHARS,
    ) -> list[str]:
        raw = self.style_shaper.clean_media_placeholders(text or "")
        if not raw:
            return []
        if self._preserve_structure(raw):
            return [self.style_shaper.clean_robotic_signoffs(raw) or raw]

        paragraphs = [p.strip() for p in re.split(r"\r?\n(?:[^\S\r\n]*\r?\n)+", raw) if p.strip()]
        if len(paragraphs) > 1:
            adapted_paras = [self.style_shaper.adapt(p, mode) for p in paragraphs]
            adapted_paras = [p for p in adapted_paras if p]
            return self._limit_fragments(adapted_paras, max_fragments)

        adapted = self.style_shaper.adapt(raw, mode)
        if not adapted:
            return []
        if mode == GroupChatMode.SERIOUS_INQUIRY and len(adapted) <= max_fragment_chars * 2:
            return [adapted]
        if len(adapted) < 35:
            return [adapted]

        cap = max(1, min(int(max_fragments), 10))
        target_chars = max(max_fragment_chars, math.ceil(len(adapted) / cap))
        chunks = self._split_preserving(adapted, r"[。？！?!]\s*|\n+")
        if len(chunks) <= 1:
            chunks = self._split_preserving(adapted, r"[；;，,]\s*")

        expanded: list[str] = []
        for chunk in chunks:
            while len(chunk) > target_chars:
                window = chunk[: target_chars + 1]
                pos = max(window.rfind(tok) for tok in (" ", "，", ",", "；", ";", "：", ":"))
                split_at = target_chars if pos < int(target_chars * 0.6) else pos + 1
                expanded.append(chunk[:split_at])
                chunk = chunk[split_at:]
            if chunk:
                expanded.append(chunk)

        fragments: list[str] = []
        curr = ""
        for part in expanded:
            if not curr:
                curr = part
            elif len(curr) + len(part) < min_fragment_chars or len(fragments) >= cap - 1:
                curr += part
            else:
                fragments.append(curr.strip())
                curr = part
        if curr.strip():
            fragments.append(curr.strip())
        return [f for f in self._limit_fragments(fragments, cap) if f]

    @staticmethod
    def _split_preserving(text: str, pattern: str) -> list[str]:
        chunks: list[str] = []
        start = 0
        for match in re.finditer(pattern, text):
            chunks.append(text[start : match.end()])
            start = match.end()
        if start < len(text):
            chunks.append(text[start:])
        return chunks

    def _resolve_max_fragments(self, target_length: str = "", max_fragments: int | None = None) -> int:
        if max_fragments is not None:
            return max(1, min(10, int(max_fragments)))
        key = (target_length or "").strip().lower()
        if key not in LENGTH_MAX_FRAGMENTS:
            return self.default_max_fragments
        cap = LENGTH_MAX_FRAGMENTS[key]
        if key == "brief":
            return cap
        if key == "normal":
            return min(self.default_max_fragments, cap)
        if key == "detailed":
            if self.default_max_fragments <= 2:
                return self.default_max_fragments
            return min(max(self.default_max_fragments, cap), cap)
        return min(self.default_max_fragments, cap)

    def opening_delay(
        self,
        *,
        first_fragment: str,
        input_text: str,
        mode: GroupChatMode,
        mpm: float = 0.0,
        elapsed_gen_seconds: float = 0.0,
        delay_scale: float = 1.0,
        jitter_seed: str = "",
        is_private: bool = False,
        rhythm: ReplyRhythm | None = None,
    ) -> float:
        if float(delay_scale) <= 0.0:
            return 0.0
        clean_in = (input_text or "").strip()
        clean_frag = (first_fragment or "").strip()
        read_time = min(2.4, len(clean_in) / 45.0)
        typing_time = min(2.4, len(clean_frag) / max(5.0, self.chars_per_second))
        target = self.base_thinking_delay + read_time + typing_time
        if mode == GroupChatMode.FAST_BANTER or mpm >= 12.0:
            target *= 0.85
        elif mode == GroupChatMode.CHILL_FADE or 0.0 < mpm <= 2.5:
            target *= 1.08
        if rhythm and not is_private:
            target *= rhythm.opening
        digest = hashlib.sha1(f"{jitter_seed}:{len(clean_in)}:{len(clean_frag)}:{clean_frag[:24]}".encode()).digest()
        jitter = 0.88 + (digest[0] / 255.0) * 0.24
        bounded = max(self.min_typing_delay, min(self.max_typing_delay, target * jitter))
        priv_factor = self.private_delay_scale if is_private else 1.0
        scaled_target = scale_delay(bounded * priv_factor, delay_scale)
        elapsed = max(0.0, float(elapsed_gen_seconds))
        if self.waive_floor_on_slow_gen and elapsed >= scaled_target:
            return 0.0
        # Subtract already-elapsed LLM generation latency while preserving a small natural floor on fast replies.
        floor = 0.0
        if target > 0.0 and self.base_thinking_delay > 0.0 and self.min_opening_floor > 0.0:
            floor_mult = 1.03 + (digest[1] / 255.0) * 0.62
            floor_raw = scale_delay(self.min_opening_floor * priv_factor * floor_mult, delay_scale)
            max_cap = scale_delay(self.max_typing_delay * priv_factor, delay_scale)
            floor = min(floor_raw, max_cap)
        remaining = max(floor, scaled_target - elapsed)
        return round(remaining, 3)

    def inter_burst_delay(
        self,
        *,
        fragment_text: str,
        mode: GroupChatMode,
        mpm: float = 0.0,
        delay_scale: float = 1.0,
        jitter_seed: str = "",
        is_private: bool = False,
        rhythm: ReplyRhythm | None = None,
    ) -> float:
        if self.inter_burst_interval <= 0.0 or float(delay_scale) <= 0.0:
            return 0.0
        clean = (fragment_text or "").strip()
        typing_time = len(clean) / max(5.0, self.chars_per_second)
        # Only shorten the pause between bubbles. Longer explanations still need typing time.
        pause = self.inter_burst_interval * 0.65
        if rhythm and not is_private:
            pause *= rhythm.followup
        base = max(0.2, pause) + typing_time
        if mpm >= 12.0 or mode == GroupChatMode.FAST_BANTER:
            base *= 0.90
        elif mode == GroupChatMode.CHILL_FADE or 0.0 < mpm <= 3.0:
            base *= 1.08
        digest = hashlib.sha1(f"{jitter_seed}:{clean[:40]}".encode()).digest()
        ratio = 0.88 + (digest[0] / 255.0) * 0.24
        cap = max(4.5, self.inter_burst_interval * 2.5)
        bounded = max(0.2, min(cap, base * ratio))
        if is_private:
            bounded *= self.private_delay_scale
        return scale_delay(bounded, delay_scale)

    def __call__(
        self,
        *,
        text: str,
        mode: GroupChatMode = GroupChatMode.CHILL_FADE,
        input_text: str = "",
        mpm: float = 0.0,
        elapsed_gen_seconds: float = 0.0,
        delay_scale: float = 1.0,
        max_fragments: int | None = None,
        max_fragment_chars: int | None = None,
        jitter_seed: str = "",
        target_length: str = "",
        is_private: bool = False,
        rhythm: ReplyRhythm | None = None,
    ) -> PacedPlan:
        frags_cap = self._resolve_max_fragments(target_length, max_fragments)
        chars_cap = self.default_max_fragment_chars if max_fragment_chars is None else max_fragment_chars
        fragments = self.shape_and_fragment(text, mode, max_fragments=frags_cap, max_fragment_chars=chars_cap)
        segments: list[PacedSegment] = []
        total = 0.0
        for idx, frag in enumerate(fragments):
            if idx == 0:
                delay = self.opening_delay(
                    first_fragment=frag,
                    input_text=input_text,
                    mode=mode,
                    mpm=mpm,
                    elapsed_gen_seconds=elapsed_gen_seconds,
                    delay_scale=delay_scale,
                    jitter_seed=jitter_seed,
                    is_private=is_private,
                    rhythm=rhythm,
                )
            else:
                delay = self.inter_burst_delay(
                    fragment_text=frag,
                    mode=mode,
                    mpm=mpm,
                    delay_scale=delay_scale,
                    jitter_seed=f"{jitter_seed}:{idx}",
                    is_private=is_private,
                    rhythm=rhythm,
                )
            total += delay
            segments.append(PacedSegment(text=frag, delay_seconds=delay))
        return PacedPlan(segments=segments, mode=mode.value, total_delay_seconds=round(total, 3), backend="builtin")
