"""Pattern redaction plus process-registered exact secret values (FR-SEC-03)."""

from __future__ import annotations

import threading
from typing import Any

from mendicant.agents.redaction import redact, redact_obj, redact_url, scan

_PLACEHOLDER = "<redacted>"
_lock = threading.Lock()
_known_secrets: set[str] = set()


def register_secret_value(value: str | None) -> None:
    if value and len(value.strip()) >= 6:
        with _lock:
            _known_secrets.add(value.strip())


def unregister_secret_value(value: str | None) -> None:
    if value:
        with _lock:
            _known_secrets.discard(value.strip())


def clear_registered_secrets() -> None:
    with _lock:
        _known_secrets.clear()


def redact_text(text: str) -> str:
    if not isinstance(text, str):
        return text
    with _lock:
        known = sorted(_known_secrets, key=len, reverse=True)
    for secret in known:
        if secret in text:
            text = text.replace(secret, _PLACEHOLDER)
    return redact(text)


def redact_data(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(v) for v in value]
    return value


__all__ = [
    "clear_registered_secrets",
    "redact",
    "redact_data",
    "redact_obj",
    "redact_text",
    "redact_url",
    "register_secret_value",
    "scan",
    "unregister_secret_value",
]
