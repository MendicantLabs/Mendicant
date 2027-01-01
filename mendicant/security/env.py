"""Environment-variable hygiene helpers (H-05).

Single source of truth for the blocklist predicate used by the subprocess
environment sanitizers in :mod:`mendicant.tools.executors` and
:mod:`mendicant.tools.mcp_runtime`, so the two cannot drift apart.

H-05 concern: **interpreter / dynamic-loader injection** env vars. A child
process (MCP stdio server, local dev executor) that inherits ``BASH_ENV``,
``PYTHONPATH``, ``NODE_OPTIONS``, ``DYLD_*``, ``LD_PRELOAD``, etc. can be
made to load or execute attacker-chosen code at startup. Those are stripped.

Deliberately NOT secret-suffix based: legitimate application config that MCP
servers require -- API keys such as ``GITHUB_TOKEN`` / ``OPENAI_API_KEY`` --
is preserved (the report calls this out explicitly). Only the app's own
config/secrets (``MENDICANT_*``, ``DATABASE_URL``) and the injection family
are blocked. Both sanitizers start from a minimal allowlist and merge
caller-supplied ``extra`` variables through this predicate, so the failure
mode is "a benign variable is dropped", never "an injection var leaks".
"""

from __future__ import annotations

# Exact names that enable interpreter / loader code injection, plus the app's
# own database credential (never needed by an MCP/child process).
_BLOCKED_EXACT = frozenset(
    {
        "BASH_ENV",          # bash sources this file on startup
        "ENV",               # POSIX sh sources this file on startup
        "PYTHONPATH",        # Python module search-path injection
        "PYTHONHOME",        # Python home / stdlib injection
        "PYTHONSTARTUP",     # Python interactive startup file
        "PYTHONBREAKPOINT",  # Python pdb startup hook
        "NODE_OPTIONS",      # Node.js --require / eval injection
        "PERL5LIB",          # Perl library path injection
        "PERL5OPT",          # Perl option injection
        "RUBYOPT",           # Ruby option injection
        "LD_PRELOAD",        # Linux dynamic-loader injection
        "LD_LIBRARY_PATH",   # Linux loader search path
        "LD_AUDIT",          # Linux loader audit library
        "DATABASE_URL",      # app DB credential
    }
)

# Prefixes for whole families of injection variables / app config.
_BLOCKED_PREFIXES = (
    "MENDICANT_",  # application config & secrets
    "DYLD_",       # macOS dynamic loader (DYLD_INSERT_LIBRARIES, ...)
    "LD_",         # Linux loader family beyond the exact names above
)


def is_blocked_env_key(key: str) -> bool:
    """True if ``key`` must be stripped from a sanitized child environment.

    Covers interpreter/loader injection variables and the app's own config.
    Legitimate API keys that MCP servers require (GITHUB_TOKEN,
    OPENAI_API_KEY, ...) are intentionally preserved.
    """
    k = str(key or "").strip().upper()
    if not k:
        return True  # empty/malformed keys never pass through
    if k in _BLOCKED_EXACT:
        return True
    return any(k.startswith(p) for p in _BLOCKED_PREFIXES)