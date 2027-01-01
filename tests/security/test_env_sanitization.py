"""H-05 regression tests: subprocess environment sanitization.

Asserts the blocked variables never appear in the sanitized child env for
both sanitizers (mendicant.tools.executors._clean_local_env and
mendicant.tools.mcp_runtime.sanitize_mcp_env), via the shared predicate
mendicant.security.env.is_secret_env_key.
"""
from __future__ import annotations

import pytest

from mendicant.security.env import is_secret_env_key
from mendicant.tools.executors import _clean_local_env
from mendicant.tools.mcp_runtime import sanitize_mcp_env

SECRET_KEYS = [
    "GITHUB_TOKEN",
    "API_SECRET",
    "AWS_SECRET_ACCESS_KEY",
    "SSH_PRIVATE_KEY",
    "DB_PASSWORD",
    "DB_PASS",
    "VAULT_CREDENTIAL",
    "VAULT_CREDENTIALS",
    "DATABASE_URL",
    "MENDICANT_DATABASE_URL",
    "MENDICANT_ADMIN_TOKEN",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    # case-insensitive variants
    "github_token",
    "api_secret",
]

BENIGN_KEYS = ["EDITOR", "MY_VAR", "NO_COLOR", "MONKEY", "TURNKEY", "BYPASS", "KEYRING"]


@pytest.mark.parametrize("key", SECRET_KEYS)
def test_h05_secret_keys_blocked(key):
    assert is_secret_env_key(key) is True


@pytest.mark.parametrize("key", BENIGN_KEYS)
def test_h05_benign_keys_not_blocked(key):
    assert is_secret_env_key(key) is False


def test_h05_local_executor_env_drops_secrets(tmp_path):
    extra = {k: "leak-me" for k in SECRET_KEYS}
    extra.update({k: "ok" for k in BENIGN_KEYS})
    env = _clean_local_env(tmp_path, extra)
    for k in SECRET_KEYS:
        assert k not in env, f"{k} leaked into the sanitized subprocess env"
    for k in BENIGN_KEYS:
        assert env.get(k) == "ok"
    # Minimal allowlist base is preserved.
    assert "PATH" in env


def test_h05_mcp_env_drops_secrets(tmp_path):
    extra = {k: "leak-me" for k in SECRET_KEYS}
    extra.update({k: "ok" for k in BENIGN_KEYS})
    env = sanitize_mcp_env(extra)
    for k in SECRET_KEYS:
        assert k not in env, f"{k} leaked into the sanitized MCP subprocess env"
    for k in BENIGN_KEYS:
        assert env.get(k) == "ok"