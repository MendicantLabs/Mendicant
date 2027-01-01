"""Environment-variable hygiene helpers (H-05).

Single source of truth for the secret/blocklist predicate used by the
subprocess environment sanitizers in :mod:`mendicant.tools.executors` and
:mod:`mendicant.tools.mcp_runtime`, so the two cannot drift apart.

Both sanitizers start from a minimal allowlist and only merge caller-supplied
``extra`` variables through this predicate, so the failure mode is "a benign
variable is dropped", never "a secret leaks" -- the predicate errs toward
blocking.
"""

from __future__ import annotations

import re

# Exact names that must never be injected into a child/subprocess environment:
# dynamic-loader hijacks and the app's own database credential.
_BLOCKED_EXACT = frozenset({"LD_PRELOAD", "LD_LIBRARY_PATH", "DATABASE_URL"})

# Prefixes owned by the application config/secrets.
_BLOCKED_PREFIXES = ("MENDICANT_",)

# Common secret-bearing suffixes: <anything>_TOKEN / _SECRET / _KEY /
# _PASSWORD / _PASS / _CREDENTIAL(S). The leading ``(?:^|_)`` boundary keeps
# words like MONKEY / TURNKEY / BYPASS from matching.
_SECRET_SUFFIX_RE = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|KEY|PASSWORD|PASS|CREDENTIALS?)$",
    re.IGNORECASE,
)


def is_secret_env_key(key: str) -> bool:
    """True if ``key`` matches a blocked/secret environment-variable pattern.

    Deliberately conservative: a false positive merely drops a benign variable
    from the sanitized child env (the sanitizers already start from a minimal
    allowlist), whereas a false negative could leak a secret into a subprocess.
    """
    k = str(key or "").strip().upper()
    if not k:
        return True  # empty/malformed keys are never allowed through
    if k in _BLOCKED_EXACT:
        return True
    if any(k.startswith(p) for p in _BLOCKED_PREFIXES):
        return True
    return bool(_SECRET_SUFFIX_RE.search(k))