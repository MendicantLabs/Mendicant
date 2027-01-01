"""H-05 regression tests: subprocess environment sanitization.

The report's H-05 concern is interpreter / dynamic-loader INJECTION env vars
(BASH_ENV, PYTHONPATH, NODE_OPTIONS, DYLD_*, LD_PRELOAD, ...) that would let
a child process load/execute attacker code. These must be stripped from both
sanitizers (mendicant.tools.executors._clean_local_env and
mendicant.tools.mcp_runtime.sanitize_mcp_env) via the shared predicate
mendicant.security.env.is_blocked_env_key.

Crucially, legitimate MCP config -- API keys such as GITHUB_TOKEN /
OPENAI_API_KEY -- must be PRESERVED (the report calls this out explicitly);
a secret-suffix blocklist would break real integrations and is wrong here.
"""
from __future__ import annotations

import pytest

from mendicant.security.env import is_blocked_env_key
from mendicant.tools.executors import _clean_local_env
from mendicant.tools.mcp_runtime import sanitize_mcp_env

# Interpreter / loader injection vars + app config -- must be stripped.
INJECTION_KEYS = [
    "BASH_ENV",
    "ENV",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "NODE_OPTIONS",
    "PERL5LIB",
    "PERL5OPT",
    "RUBYOPT",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "MENDICANT_DATABASE_URL",
    "MENDICANT_SECRET_KEY",
    "DATABASE_URL",
    # case-insensitive variants
    "pythonpath",
    "node_options",
    "dyld_insert_libraries",
]

# Legitimate MCP config that must be preserved (report-explicit).
PRESERVED_KEYS = [
    "GITHUB_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "MY_VAR",
    "EDITOR",
    "NO_COLOR",
    "MONKEY",  # must NOT match a naive *_KEY suffix
    "TURNKEY",
    "BYPASS",
]


@pytest.mark.parametrize("key", INJECTION_KEYS)
def test_h05_injection_keys_blocked(key):
    assert is_blocked_env_key(key) is True


@pytest.mark.parametrize("key", PRESERVED_KEYS)
def test_h05_legitimate_keys_preserved(key):
    assert is_blocked_env_key(key) is False


def test_h05_local_executor_env_strips_injection_preserves_api_keys(tmp_path):
    extra = {k: "x" for k in INJECTION_KEYS}
    extra.update({k: "ok" for k in PRESERVED_KEYS})
    env = _clean_local_env(tmp_path, extra)
    for k in INJECTION_KEYS:
        assert k not in env, f"{k} leaked into the sanitized subprocess env"
    for k in PRESERVED_KEYS:
        assert env.get(k) == "ok", f"{k} was wrongly stripped (must be preserved)"
    assert "PATH" in env  # minimal allowlist base preserved


def test_h05_mcp_env_strips_injection_preserves_api_keys(tmp_path):
    extra = {k: "x" for k in INJECTION_KEYS}
    extra.update({k: "ok" for k in PRESERVED_KEYS})
    env = sanitize_mcp_env(extra)
    for k in INJECTION_KEYS:
        assert k not in env, f"{k} leaked into the sanitized MCP subprocess env"
    for k in PRESERVED_KEYS:
        assert env.get(k) == "ok", f"{k} was wrongly stripped (must be preserved)"