"""Shared-secret management for the built-in PaddleOCR serving endpoint.

The endpoint is registered into the V-Scheduler catalog with this key as the
upstream ``api_key``, so forwarded calls authenticate without any user token.
"""

import os
import secrets
from pathlib import Path

from app.config import get_env_file_path


def _key_file() -> Path:
    """Persist the key beside the runtime env file (/data/.env on VOS)."""
    env_file = Path(get_env_file_path())
    directory = env_file.parent if str(env_file.parent) not in ("", ".") else Path(".")
    return directory / ".ocr-endpoint-key"


def get_or_create_endpoint_key() -> str:
    """Return the endpoint shared secret, creating one on first use.

    ``V_LENS_OCR_ENDPOINT_KEY`` wins when set; otherwise the key is generated
    once and persisted next to the runtime env file so it survives restarts.
    """
    explicit = os.getenv("V_LENS_OCR_ENDPOINT_KEY", "").strip()
    if explicit:
        return explicit
    path = _key_file()
    try:
        if path.is_file():
            key = path.read_text(encoding="utf-8").strip()
            if key:
                # Older deployments may have created it world-readable.
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)
                return key
        key = secrets.token_hex(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key, encoding="utf-8")
        path.chmod(0o600)
        return key
    except OSError:
        # Unwritable storage still leaves the endpoint usable locally.
        return "v-lens-local-ocr"
