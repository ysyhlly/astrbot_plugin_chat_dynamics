"""Keep model scratch text out of the message pipeline, before any bubble is split."""

from __future__ import annotations

import re

# Keep examples inside code intact. A split, dangling close (observed with some
# providers) makes the entire preceding part untrustworthy, including newlines.
_TAG = re.compile(r"<\s*(/?)\s*(think(?:ing)?|reasoning|analysis)\s*>", re.I)
_CODE = re.compile(r"```[\s\S]*?```|`[^`\r\n]+`")
_INCOMPLETE = re.compile(r"<\s*/?\s*(?:think(?:ing)?|reasoning|analysis)\s*$", re.I)
_DRAFT = re.compile(r"(?im)^(?:我(?:就|会|的)?输出|最终(?:回答|回复)|final answer)\s*[:：]")
_PLANNING = re.compile(
    r"(?:选一个[，, ]*输出|字数(?:限制|控制|约)?\s*\d+|(?:需要|应该|我要|我得)(?:用|回复|输出).{0,12}(?:语气|字|口吻))"
)


def public_text(value: str) -> str:
    """Extract final text only. No raw draft is logged or used as a fallback."""
    text = value or ""
    if not text or ("<" not in text and not _DRAFT.search(text)):
        return text
    # Do not let a fence in a draft mask a closing tag outside the fence. Only
    # protect well-formed inline/fenced examples for ordinary replies.
    masked = _CODE.sub(lambda m: " " * len(m[0]), text) if "`" in text else text
    depth = last = 0
    for match in _TAG.finditer(masked):
        if match[1]:
            depth = max(0, depth - 1)
            last = match.end()
        else:
            depth += 1
    if depth or _INCOMPLETE.search(masked):
        return ""
    result = text[last:].strip() if last else text
    if _DRAFT.search(masked[last:]) and _PLANNING.search(masked[last:]):
        return ""
    return result
