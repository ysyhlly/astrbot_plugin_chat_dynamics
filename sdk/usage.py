"""Provider-independent token accounting used by the SDK and per-turn metrics."""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any


def estimate_tokens(text: str) -> int:
    """Fast CJK + Latin token estimator (zero heavy dependencies)."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3040 <= code <= 0x30FF or 0xAC00 <= code <= 0xD7AF or 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
            cjk += 1
        elif not ch.isspace():
            other += 1
    if cjk == 0 and other == 0:
        return 0
    return max(1, math.ceil(cjk * 0.85 + other / 4.0))


def _read_attr_or_key(obj: Any, *names: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return next((obj[n] for n in names if n in obj and obj[n] is not None), None)
    for name in names:
        try:
            value = getattr(obj, name, None)
        except Exception:
            continue
        if value is not None:
            return value
    return None


def _as_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


@dataclass(slots=True)
class TokenUsageRecord:
    """Normalized LLM / Rerank / Embedding token usage event emitted by ``LLMGateway``."""

    plugin_id: str
    call_type: str  # "chat" | "rerank" | "embed"
    provider_id: str = ""
    model: str = ""
    umo: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    estimated: bool = True
    ok: bool = True
    error: str = ""
    created_at: float = field(default_factory=time.time)

    cached_tokens: int | None = None
    background: bool | None = None
    locality: str = "unknown"
    estimated_cost: float | None = None
    usage_source: str = "unknown"
    reported_total_tokens: int | None = None
    total_source: str = "unknown"
    usage_scope: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def token_total(p: int, c: int, total: Any, estimated: bool = False) -> tuple[int, int | None, str]:
    """Keep a conservative budget count separately from the provider's original total."""
    if total is None:
        return p + c, None, ("estimated" if estimated else "derived") if p or c else "unknown"
    try:
        reported = int(total)
        if isinstance(total, bool) or (isinstance(total, float) and not total.is_integer()) or abs(reported) >= 2**63:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return p + c, None, "inconsistent"
    if reported < 0 or (p + c and reported != p + c):
        return max(p + c, reported), reported, "inconsistent"
    return reported, reported, "reported" if reported else "unknown"


def parse_usage(raw: Any, prompt: str = "", output: str = ""):
    read = _read_attr_or_key
    inner = read(raw, "raw_completion", "raw_response", "response")
    model = ""
    for obj in (inner, raw):
        name = read(obj, "model", "model_version", "model_name", "model_id", "modelVersion")
        if isinstance(name, str) and name.strip():
            model = name.strip()
            break
    best = None
    reported_totals = []
    for obj in (inner, raw):
        for key in ("usage", "usage_metadata", "usageMetadata", "token_usage"):
            usage = read(obj, key)
            if usage is None:
                continue
            p = _as_nonneg_int(read(usage, "prompt_tokens", "input_tokens", "prompt_token_count", "promptTokenCount", "input"))
            c = _as_nonneg_int(read(usage, "completion_tokens", "output_tokens", "candidates_token_count", "candidatesTokenCount", "output"))
            total = read(usage, "total_tokens", "total_token_count", "totalTokenCount", "total")
            cached = read(usage, "input_cached", "cached_tokens", "cached_content_token_count", "cachedContentTokenCount",
                          "prompt_cache_hit_tokens", "cache_read_input_tokens")
            if cached is None:
                cached = read(read(usage, "prompt_tokens_details", "input_tokens_details"), "cached_tokens")
            if read(usage, "cache_read_input_tokens", "cache_creation_input_tokens") is not None:
                p += _as_nonneg_int(cached) + _as_nonneg_int(read(usage, "cache_creation_input_tokens"))
            elif not p:
                p = _as_nonneg_int(read(usage, "input_other")) + _as_nonneg_int(read(usage, "input_cached"))
            if total is not None:
                reported_totals.append(total)
            try:
                cache = int(cached) if not isinstance(cached, bool) and 0 <= int(cached) <= p else None
            except (ValueError, TypeError, OverflowError):
                cache = None
            if best is None and p + c:
                best = (p, c, cache)
            elif best and best[2] is None and cache is not None and best[0] == p:
                best = (*best[:2], cache)
    # A native response may supply only a total and its wrapper only the breakdown.
    # Prefer the native report, retaining a conflicting total if either layer reports one.
    p, c, cache = best or (0, 0, None)
    t, reported, source = token_total(p, c, None)
    for raw_total in reported_totals:
        candidate = token_total(p, c, raw_total)
        if reported is None or candidate[2] == "inconsistent":
            t, reported, source = candidate
        if source == "inconsistent":
            break
    if t or source == "inconsistent":
        return p, c, t, False, model, cache, reported, source
    p, c = estimate_tokens(prompt), estimate_tokens(output)
    return p, c, p + c, True, model, None, None, "estimated" if p or c else "unknown"


def usage_details(raw: Any, prompt: str = "", output: str = "") -> tuple[int, int, int, bool, str, int | None]:
    return parse_usage(raw, prompt, output)[:6]


def extract_or_estimate_usage(raw_resp: Any, prompt_text: str = "", output_text: str = "") -> tuple[int, int, int, bool, str]:
    """Keep the SDK five-field interface. A total alone cannot identify input or output."""
    return usage_details(raw_resp, prompt_text, output_text)[:5]
