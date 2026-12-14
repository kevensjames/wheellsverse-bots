"""Temporary admin auth: shared-secret header.

Stage 11 replaces this with real `admin_users` table auth.
"""
import hmac
import logging

from fastapi import Header, HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)

# Public values (backend/.env.example) that must never open an admin route.
_PLACEHOLDER_TOKENS = frozenset({"change_me_to_a_long_random_string"})
_MIN_TOKEN_LEN = 32
_warned: set[str] = set()


def _unusable_reason(expected: str) -> str | None:
    if not expected:
        return "ADMIN_TOKEN is not set"
    if expected.strip().lower() in _PLACEHOLDER_TOKENS:
        return "ADMIN_TOKEN is the .env.example placeholder"
    if len(expected) < _MIN_TOKEN_LEN:
        return f"ADMIN_TOKEN is shorter than {_MIN_TOKEN_LEN} characters"
    return None


def require_admin_token(x_admin_token: str | None = Header(default=None)) -> None:
    """X-Admin-Token must equal settings.admin_token (ADMIN_TOKEN only; the
    JWT_SECRET_KEY fallback is gone). An empty, placeholder or short
    ADMIN_TOKEN opens nothing: every admin route answers 403."""
    expected = settings.admin_token
    reason = _unusable_reason(expected)
    if reason and reason not in _warned:
        _warned.add(reason)
        logger.warning("Admin routes are closed: %s (needs 32+ random characters).", reason)
    # Constant-time compare (bytes, so a non-ASCII header is a 403, not a 500).
    if not x_admin_token or reason or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin token required",
        )
