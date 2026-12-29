"""Bounded error messages for model telemetry and logs."""

from __future__ import annotations

import re

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)(api[_-]?key|authorization|x-api-key|access[_-]?token|secret|token)(\s*[:=]\s*[\"']?)[^\s\"',;{}]+([\"']?)"),
        r"\1\2[REDACTED]\3",
    ),
)


def sanitize_error_text(text: str, *, max_len: int = 240) -> str:
    """Redact credentials/tokens and collapse whitespace for safe error storage & display."""
    cleaned = str(text or "").strip()
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _format_exc(exc: BaseException, *, timeout: float | None = None) -> str:
    detail = sanitize_error_text(str(exc), max_len=240)
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) and timeout is not None:
        return f"{name} (timeout={timeout}s): {detail}" if detail else f"{name} (timeout={timeout}s)"
    return f"{name}: {detail}" if detail else name
