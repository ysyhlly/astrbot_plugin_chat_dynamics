"""Map authentication failures to non-sensitive, actionable delivery outcomes."""
from __future__ import annotations

import re


class ProviderAuthError(RuntimeError):
    """A rejected generation. A credential change belongs at the provider, not the chat layer."""

    status_code = 401

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"HTTP 401 {reason}")


def auth_failure(exc: BaseException) -> ProviderAuthError | None:
    if isinstance(exc, ProviderAuthError):
        return exc
    # A gateway may wrap a 401 in an error-role response or a host RuntimeError.
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    raw = str(exc).lower()[:1600]
    if status is not None and str(status) != "401":
        return None
    if status is None and type(exc).__name__ != "AuthenticationError" and not re.search(
        r"(?:http(?:/\d\.\d)?|error code|status(?: code)?|upstream(?: status)?)\s*[:=]?\s*401\b|^401\b", raw
    ):
        return None
    invalid = any(k in raw for k in ("token_revoked", "token_invalidated", "invalid_grant", "has been revoked"))
    return ProviderAuthError("upstream_authorization_revoked" if invalid else "provider_auth_failed")
