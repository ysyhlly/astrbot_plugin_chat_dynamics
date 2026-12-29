"""Per-request context selection. Never retain a prompt, a participant or a cross-session cache."""

from __future__ import annotations

import re

from ..sdk import ReplyContext
from ..sdk.growth import related, terms
from .tool_profiles import requested_profiles
from .turn_input import named_person_question

# Soft limits in characters. Evidence, recorded feedback and role instructions
# are indivisible. Only optional material competes for the remaining space.
_LIMITS = {
    "minimal": 480,
    "standard": 1440,
    "recall": 2800,
    "tool": 960,
    # Full personal conversations use the source plugins' own limits.
    "full": None,
}
_STYLE = re.compile(r"^- 群聊表达参考[：:]\s*(?:仅在轻松闲聊且意思已说清楚时，可参考：)?(.*)$")
_MEMBER = re.compile(r"(?m)(?=^- (?:当前发言人|被提及群友) )")


def _purpose(ctx: ReplyContext) -> str:
    tier = str(ctx.extra.get("context_tier") or "full").strip().lower()
    if tier == "minimal" or ctx.extra.get("is_private") or not ctx.group_id:
        return "minimal" if tier == "minimal" else "full"
    groups = requested_profiles(ctx.trigger_text, str(ctx.extra.get("reply_text") or ""))
    # A world query needs its selected scene and cues. Other tools mostly need the task itself.
    if ctx.extra.get("world_scene_requested") or groups.keys() & {"world", "home", "recommend", "gift", "explore", "snapshot"}:
        return "full"
    if "recall" in groups:
        return "recall"
    if groups or ctx.extra.get("tool_profile") == "wiki":
        return "tool"
    return "standard" if tier == "standard" else "full"


def _similar(guide: str, feedback: list[str]) -> bool:
    key = re.sub(r"\W+", "", guide).casefold()
    if not key:
        return False
    words = terms(guide)
    return any(
        key in re.sub(r"\W+", "", line).casefold()
        or (len(words) >= 6 and len(words & terms(line)) >= 0.8 * len(words))
        for line in feedback
    )


def _impressions(body: str, ctx: ReplyContext, purpose: str) -> str:
    """Keep whole per-person summaries, never transfer one person's traits to another."""
    if purpose == "full" or not _MEMBER.search(body):
        return body
    quoted = str(ctx.extra.get("reply_sender_id") or ctx.extra.get("reply_to_sender_id") or "")
    sections = [part.strip() for part in _MEMBER.split(body) if part.strip()]
    output = []
    for section in sections:
        head = section.splitlines()[0]
        speaker = head.startswith("- 当前发言人 ")
        target = quoted and f"({quoted})" in head
        if purpose == "recall":
            output.append(section)
        elif speaker or target or (purpose == "standard" and head.startswith("- 被提及群友 ")):
            # Preserve a speaker's only facts, an explicitly relevant detail, or a stop boundary.
            details = section.partition("\n")[2]
            summary = re.search(r"\)(?:（又称：[^）]*）)?：.+", head)
            keep_details = details and (
                not summary or related(ctx.trigger_text, details)
                or re.search(r"边界|不喜欢|不要|拒绝|不愿|禁止|别再|叫停", details)
            )
            output.append(section if keep_details else head)
    return "\n".join(output)


def _tag(raw: str) -> str:
    end = raw.find("]") if raw.startswith("[") else -1
    return raw[1:end].strip() if 1 < end <= 48 and "\n" not in raw[:end] else ""


def select_blocks(ctx: ReplyContext) -> list[tuple[str, str]]:
    """Project the supplied blocks once, without modifying prefetch data or injection ids."""
    purpose = _purpose(ctx)
    blocks = [(_tag(block), block) for raw in ctx.system_blocks if (block := (raw or "").strip())]
    has_specific_history = any(tag in {"shared_moment", "followup_cue"} for tag, _ in blocks)
    feedback = [line for tag, block in blocks if tag == "expression_feedback" for line in block.splitlines()[1:]]
    result: list[tuple[str, str]] = []
    optional: list[tuple[int, str, str]] = []
    remaining = _LIMITS[purpose]
    named_lookup = purpose == "standard" and named_person_question(ctx.trigger_text)
    for tag, block in blocks:
        if tag == "past_exchange" and has_specific_history:
            continue
        if named_lookup and tag == "worldbook" and len(block) <= 680:
            # Keep the complete persona-scoped match including its behavior and spoiler guard.
            result.append((tag, block))
            remaining -= len(block) + 2
            named_lookup = False
            continue
        if tag in {"world_scene", "worldbook", "world_cues", "world_horizons"} and remaining is not None:
            optional.append((len(result), tag, block))
            result.append((tag, ""))
            continue
        if tag == "learning" and block.startswith("[learning]\n"):
            lines = []
            for line in block.splitlines()[1:]:
                style = _STYLE.match(line)
                if style:
                    if purpose in {"tool", "recall"} or _similar(style[1], feedback):
                        continue
                    optional.append((len(result), "style", line))
                else:
                    lines.append(line)
            block = "\n".join(["[learning]", *lines])
        elif tag == "member_impression":
            body = _impressions(block.removeprefix("[member_impression]").strip(), ctx, purpose)
            if not body:
                continue
            block = "[member_impression]\n" + body
        if remaining is not None and tag in {
            "learning", "member_impression", "expression_feedback", "memory", "world_now",
            "followup_cue", "shared_moment", "past_exchange",
        }:
            remaining -= len(block) + 2
        result.append((tag, block))
    # World has already matched the current topic. Prefer it over generic style tips.
    for index, tag, block in sorted(optional, key=lambda item: item[1] == "style"):
        if remaining is not None:
            if len(block) + 2 > remaining:
                continue
            remaining -= len(block) + 2
        if tag == "style":
            result[index] = ("learning", result[index][1] + "\n" + block)
        else:
            result[index] = (tag, block)
    # A card in extra mode stays on the user side, preceding per-turn material.
    order = {"dynamics_style": 0, "world_card": 1}
    return sorted(((tag, block) for tag, block in result if block and block != "[learning]"),
                  key=lambda item: order.get(item[0], 2))


def focused_rows(ctx: ReplyContext, limit: int) -> list[dict]:
    """Reserve room for a displaced speaker and quote, then fill with the latest rows in order."""
    rows = ctx.history
    image = ctx.extra.get("_image_context") or {}
    anchored = any(image.get(k) for k in ("attached_by_msg", "available_by_msg", "attached_count", "text_takes_priority", "blocked"))
    if (len(rows) <= limit or limit < 3 or not ctx.group_id or ctx.extra.get("is_private")
            or ctx.extra.get("multi_speaker_ambient") or anchored):
        return rows[-limit:]
    quote_id = str(ctx.extra.get("reply_to_id") or "")
    quoted = str(ctx.extra.get("reply_sender_id") or ctx.extra.get("reply_to_sender_id") or "")
    keep = {len(rows) - 1}
    for field, key in (("user_id", ctx.sender_id), ("id", quote_id), ("user_id", quoted)):
        if key and len(keep) < limit:
            for index in range(len(rows) - 1, -1, -1):
                if str(rows[index].get(field) or "") == key:
                    keep.add(index)
                    break
    for index in range(len(rows) - 1, -1, -1):
        if len(keep) >= limit:
            break
        keep.add(index)
    return [rows[index] for index in sorted(keep)]
