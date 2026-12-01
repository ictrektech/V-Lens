"""Per-call VOS access token passed to the V-Scheduler gateway.

The backend never stores the VOS token: it lives only for the duration of one
invoice processing call and is read by the ``v_scheduler`` LLM provider as the
bearer credential. V-Scheduler answers ``public`` models for any caller and
``private`` models according to the current VOS user's permissions, so no
service key or admin credential is involved.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from pathlib import Path
from typing import Mapping, Optional

_vos_token: ContextVar[Optional[str]] = ContextVar("vos_access_token", default=None)

# Admin-privileged identity the VOS platform injects into every app container
# (V-Scheduler mounts the same file). Used for management actions that run at
# startup, e.g. registering the bundled OCR endpoint with the gateway.
CONTEXT_TOKEN_FILE = "/var/lib/vos-context/access-token"


def access_token_from_headers(headers: Mapping[str, str]) -> Optional[str]:
    """Extract a bearer token from request headers without storing it."""
    header = headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header[len("Bearer ") :].strip() or None


def set_vos_token(token: Optional[str]) -> Token:
    return _vos_token.set(token)


def reset_vos_token(handle: Token) -> None:
    _vos_token.reset(handle)


def get_vos_token() -> str:
    return (_vos_token.get() or "").strip()


def read_context_token() -> str:
    """Return the platform-injected admin token, or '' when not on VOS."""
    try:
        return Path(CONTEXT_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
