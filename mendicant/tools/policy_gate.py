"""Deterministic M1 tool policy gate (PRD 6.7).

Hard boundaries (emergency stop, engagement time window for external actions,
and target scope) are evaluated before trust rules or autonomy-mode approval
rules and can never be bypassed by trusted_rules or auto mode.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.scope import EngagementScope
from mendicant.db.models import Engagement, TrustedRule
from mendicant.db.tx import run_read_tx

SAFETY_CLASSES = frozenset(
    {"passive", "active_recon", "high_impact", "local_write", "package_install", "scope_edit"}
)

CATEGORY_POLICY_CLASS: dict[str, str] = {
    "osint-recon": "passive",
    "osint": "passive",
    "web-search": "passive",
    "search": "passive",
    "read": "passive",
    "forensics-reversing": "passive",
    "network-mapping": "active_recon",
    "web-assessment": "active_recon",
    "api-assessment": "active_recon",
    "database-assessment": "active_recon",
    "vulnerability": "active_recon",
    "vulnerability-assessment": "active_recon",
    "recon": "active_recon",
    "active_recon": "active_recon",
    "cloud-container": "active_recon",
    "traffic-assessment": "active_recon",
    "wireless": "active_recon",
    "hardware-radio": "active_recon",
    "mobile": "active_recon",
    "active-directory": "high_impact",
    "password-auditing": "high_impact",
    "bruteforce": "high_impact",
    "credential_attack": "high_impact",
    "exploitation": "high_impact",
    "exploit": "high_impact",
    "dos": "high_impact",
    "destructive": "high_impact",
    "post-exploitation": "high_impact",
    "social-engineering": "high_impact",
    "exhaustion": "high_impact",
    "high_impact": "high_impact",
    "passive": "passive",
    "local_write": "local_write",
    "workspace_write": "local_write",
    "bash": "active_recon",
    "sandbox__bash": "active_recon",
    "package_install": "package_install",
    "package-install": "package_install",
    "scope_edit": "scope_edit",
}

_SCOPE_EDIT_TOOLS = frozenset(
    {
        "edit_scope",
        "update_scope",
        "set_scope",
        "edit_time_window",
        "update_task_scope",
        "task_update_scope",
        "scope_update",
        "update_engagement_scope",
    }
)

_PASSIVE_TOOLS = frozenset(
    {
        "read_artifact",
        "get_facts",
        "get_fact",
        "search_traces",
        "search_facts",
        "list_assets",
        "get_asset",
        "get_graph",
        "get_coverage",
        "read_file",
        "workspace_read",
        "http_get_local",
    }
)

_URL_RE = re.compile(r"https?://[^\s'\"<>|\\`]+", re.IGNORECASE)
_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_DOMAIN_RE = re.compile(r"(?<![\w@.-])(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}(?![\w.-])")
# Broad network-capable executable matcher (F-06): optional sudo/env wrappers and
# optional absolute/relative path prefix so /usr/bin/curl is not evaded. Covers
# network clients and the script interpreters that can open sockets.
_NETWORK_CMD_RE = re.compile(
    r"(?:^|[\s;&|(])(?:(?:sudo|env)\s+)*(?:(?:/[\w.-]+)+/)?"
    r"(?:curl|wget|nmap|nc|netcat|masscan|nikto|sqlmap|ffuf|httpx|nuclei|dig|host|nslookup|"
    r"ping|arp-scan|python[\d.]*|ruby|perl|node|php|ssh|socat|openssl|telnet)\b",
    re.IGNORECASE,
)
# Single shared shell-obfuscation matcher (F-05/F-06): ${...}, $(...), backtick
# command substitution, $VAR expansion, and base64 decode.
_SHELL_OBFUSCATION_RE = re.compile(r"\$\{|\$\(|`|\$\w+|base64\s+(?:-d|--decode)\b")
# Interpreter invoked with inline code (-c/-e/-r): network-capable even with no URL.
_INTERP_INLINE_RE = re.compile(
    r"(?:^|[\s;&|(])(?:(?:sudo|env)\s+)*(?:(?:/[\w.-]+)+/)?"
    r"(?:python[\d.]*|perl|node|php|ruby|bash|sh)\s+(?:-{1,2}\w+\s+)*-(?:c|e|r)(?:\s|$)",
    re.IGNORECASE,
)
# Bash target-source/config flags that pull unverifiable targets from a file/config
# (F-02/F-05): -iL, --input-list, -K, --config, -l, --list.
_BASH_TARGET_SOURCE_RE = re.compile(r"(?:^|\s)(?:-iL|--input-list|-K|--config|-l|--list)\b")
# Armory target-source/config flags inspected on the canonical constructed argv (F-02).
_ARMORY_TARGET_SOURCE_FLAGS = frozenset({"-iL", "--input-list", "-iR", "-l", "--list", "-K", "--config"})
_PORT_SPEC_CHARSET_RE = re.compile(r"[0-9][0-9,\-]*")


def _parse_one_port_spec(part: str) -> tuple[int, int] | None:
    """Parse a single port spec ('22' or '1-100'); None if malformed/out-of-range."""
    part = part.strip()
    if not part:
        return None
    if "-" in part:
        lo_s, hi_s = part.split("-", 1)
        if not (lo_s.isdigit() and hi_s.isdigit()):
            return None
        lo, hi = int(lo_s), int(hi_s)
        if not (1 <= lo <= 65535 and 1 <= hi <= 65535 and lo <= hi):
            return None
        return (lo, hi)
    if part.isdigit():
        p = int(part)
        if 1 <= p <= 65535:
            return (p, p)
        return None
    return None


def _parse_port_spec(spec: str) -> tuple[list[tuple[int, int]], bool]:
    """Parse '22' / '80,443' / '1-100' / '80,443,8080-8090'.

    Returns (intervals, malformed). Any malformed/out-of-range component makes the
    whole spec malformed so callers can fail closed.
    """
    spec = (spec or "").strip()
    if not spec:
        return ([], False)
    out: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        rng = _parse_one_port_spec(part)
        if rng is None:
            return ([], True)
        out.append(rng)
    return (out, False)


def _command_tokens(command: str, argv: list[str] | None) -> list[str]:
    """Token list for port-flag parsing: canonical argv when present, else command."""
    if argv:
        return [str(t) for t in argv]
    return (command or "").split()


def _extract_call_port_specs(tokens: list[str]) -> tuple[list[tuple[int, int]], bool]:
    """Extract port intervals from CLI port flags and nc/netcat host+port forms.

    Handles -p N, -pN, -p N,M, -p 1-100, --port[=s] N / --port[=s]=N, and the
    positional ``nc <host> <port>`` form. Malformed specs are reported so callers
    fail closed.
    """
    intervals: list[tuple[int, int]] = []
    malformed = False
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if tok in ("-p", "--port", "--ports"):
            if i + 1 < n and _PORT_SPEC_CHARSET_RE.fullmatch(tokens[i + 1]):
                ivs, bad = _parse_port_spec(tokens[i + 1])
                malformed = malformed or bad
                intervals.extend(ivs)
        elif tok.startswith("--") and "=" in tok:
            name, val = tok.split("=", 1)
            if name.lstrip("-") in ("port", "ports"):
                ivs, bad = _parse_port_spec(val)
                malformed = malformed or bad
                intervals.extend(ivs)
        elif tok.startswith("-p") and len(tok) > 2 and tok[1] == "p":
            ivs, bad = _parse_port_spec(tok[2:])
            malformed = malformed or bad
            intervals.extend(ivs)
        i += 1
    # nc/netcat positional host+port (only when unambiguous).
    if tokens:
        exe_base = tokens[0].rsplit("/", 1)[-1]
        if exe_base in ("nc", "netcat") and n >= 3 and _PORT_SPEC_CHARSET_RE.fullmatch(tokens[-1]):
            ivs, bad = _parse_port_spec(tokens[-1])
            malformed = malformed or bad
            intervals.extend(ivs)
    return (intervals, malformed)


def _armory_argv_targets(argv: list[str]) -> list[str]:
    """Candidate targets from constructed Armory argv (non-flag + --key=value tokens)."""
    out: list[str] = []
    for tok in argv:
        t = tok.strip()
        if not t:
            continue
        if t.startswith("-"):
            if "=" in t:
                out.extend(_token_to_targets(t.split("=", 1)[1], allow_bare_domain=True, common_tld_only=False))
            continue
        out.extend(_token_to_targets(t, allow_bare_domain=True, common_tld_only=False))
    return out
_PKG_INSTALL_RE = re.compile(
    r"\b(?:apt-get\s+install|apt\s+install|apk\s+add|pip3?\s+install|python3?(?:\.\d+)?\s+-m\s+pip\s+install|"
    r"npm\s+(?:install|ci)|pnpm\s+install|yarn\s+add|go\s+install|cargo\s+install|gem\s+install)\b",
    re.IGNORECASE,
)
_NON_DOMAIN_SUFFIXES = frozenset(
    {
        ".py", ".sh", ".txt", ".md", ".json", ".yaml", ".yml", ".xml", ".csv", ".log", ".conf", ".cfg",
        ".toml", ".html", ".js", ".ts", ".css", ".sql", ".pdf", ".zip", ".gz", ".tar", ".db", ".sqlite",
        ".pem", ".key", ".crt", ".ini", ".env", ".bat", ".ps1", ".rb", ".php", ".c", ".h", ".go", ".rs",
        ".items", ".keys", ".values", ".append", ".split", ".join", ".lower", ".upper", ".encode", ".decode",
    }
)
_COMMON_BARE_DOMAIN_TLDS = frozenset(
    {
        "com", "net", "org", "io", "co", "dev", "app", "info", "biz", "me", "online", "site", "xyz",
        "edu", "gov", "uk", "de", "fr", "jp", "au", "ca", "us", "in", "local", "test", "htb",
        "internal", "lan", "example", "tech", "cloud", "cc", "gg", "ru", "cn", "ai", "shop", "club",
    }
)
_EXPLICIT_TARGET_KEYS = (
    "target", "host", "ip", "url", "domain", "rhost", "address", "hostname", "targets",
    "endpoint", "target_host", "target_url", "ip_address", "server", "host_port", "rhosts",
)
_ARGV_LIST_KEYS = ("argv", "extra_args")
_BASH_HIGH_IMPACT_RE = re.compile(
    r"\b(?:sqlmap|msfconsole|msfcli|hydra|medusa|ncrack|crackmapexec|netexec|ettercap)\b",
    re.IGNORECASE,
)
_BASH_HIGH_RATE_RE = re.compile(
    r"\bmasscan\b|\bnmap\b[^\n;&|]*(?:-p-|--min-rate|-T[45](?:\s|$))",
    re.IGNORECASE,
)
_BASH_WRITE_HTTP_RE = re.compile(
    r"\bcurl\b[^\n;&|]*(?:\s-X\s*(?:POST|PUT|DELETE|PATCH)\b|\s--request(?:=|\s+)(?:POST|PUT|DELETE|PATCH)\b|\s(?:--data|-d)(?:\s|=))",
    re.IGNORECASE,
)
_DOMAIN_TOKEN_FULL_RE = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"
)


@dataclass
class PolicyContext:
    engagement_id: str | None
    scope: EngagementScope
    mode: str = "guided"
    always_ask_categories: list[str] = field(default_factory=list)
    revision: int = 1
    emergency_stop: bool = False
    block_unreviewed_skills: bool = False
    intent_id: str | None = None
    session_id: str | None = None  # F-05: session scope for trusted rules


@dataclass
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str
    safety_class: str
    category: str
    targets: list[str] = field(default_factory=list)
    blocked_by_scope: bool = False
    status: str = "allowed"


def _normalize_ip_token(tok: str) -> str | None:
    t = tok.strip().strip("[]")
    if re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}", t):
        val = int(t, 16)
        if val < 2**32:
            try:
                return str(ipaddress.IPv4Address(val))
            except ValueError:
                return None
        return None
    if re.fullmatch(r"\d{6,10}", t):
        val = int(t)
        if 65536 <= val < 2**32:
            try:
                return str(ipaddress.IPv4Address(val))
            except ValueError:
                return None
        return None
    try:
        ip = ipaddress.ip_address(t)
        if ip.version == 6:
            mapped = getattr(ip, "ipv4_mapped", None)
            if mapped is not None:
                return str(mapped)
        return str(ip)
    except ValueError:
        return None


def _format_host_target(host: str, port: int | None) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}" if port else f"[{host}]"
    return f"{host}:{port}" if port else host


def _is_domain_text(host: str, *, allow_any_alpha_tld: bool, common_tld_only: bool = False) -> bool:
    h = host.strip().rstrip(".").lower()
    if not _DOMAIN_TOKEN_FULL_RE.fullmatch(h):
        return False
    if any(h.endswith(sfx) for sfx in _NON_DOMAIN_SUFFIXES):
        return False
    tld = h.rsplit(".", 1)[1]
    if common_tld_only and tld not in _COMMON_BARE_DOMAIN_TLDS:
        return False
    if allow_any_alpha_tld and not tld.isalpha():
        return False
    return True


def _token_to_targets(raw: str, *, allow_bare_domain: bool, common_tld_only: bool = True) -> list[str]:
    tok = str(raw).strip().strip("'\"`(),;")
    if not tok:
        return []
    if tok.startswith("-"):
        if "=" in tok:
            rhs = tok.split("=", 1)[1]
            return _token_to_targets(rhs, allow_bare_domain=allow_bare_domain, common_tld_only=common_tld_only)
        return []
    out: list[str] = []
    if tok.lower().startswith(("http://", "https://")):
        clean = tok.rstrip("),.;]")
        if " " not in clean:
            out.append(clean)
        return out
    if "://" in tok:
        try:
            host = urlsplit(tok).hostname
        except ValueError:
            host = None
        if host:
            ip_s = _normalize_ip_token(host)
            chost = ip_s or host.lower()
            if ip_s or _is_domain_text(chost, allow_any_alpha_tld=True):
                out.append(_format_host_target(chost, None))
        return out

    nip = _normalize_ip_token(tok)
    if nip is not None:
        return [_format_host_target(nip, None)]

    if ":" in tok or tok.startswith("["):
        try:
            u = urlsplit("//" + tok)
            host = u.hostname
            port = u.port
        except ValueError:
            host, port = None, None
        if host and port is not None:
            if not (1 <= port <= 65535):
                return []
            chost_ip = _normalize_ip_token(host)
            chost = chost_ip or host.lower()
            if chost_ip or _is_domain_text(chost, allow_any_alpha_tld=allow_bare_domain, common_tld_only=common_tld_only):
                out.append(_format_host_target(chost, port))
            return out

    if allow_bare_domain and _is_domain_text(tok, allow_any_alpha_tld=True, common_tld_only=common_tld_only):
        out.append(tok.rstrip(".").lower())
    return out


def _target_has_explicit_port(target: str) -> bool:
    try:
        u = urlsplit(target if "://" in target else "//" + target)
        return u.port is not None
    except ValueError:
        return True


def extract_targets_extended(
    args: dict,
    tool_name: str = "",
    target_fields: list[str] | None = None,
) -> list[str]:
    """Extract explicit target fields, argv host tokens, and URLs/IPs/domains in shell text.

    Never appends raw shell command strings as targets. Normalizes hex and 32-bit
    decimal IPv4 tokens to canonical dotted-quad form before scope evaluation.
    """
    out: list[str] = []

    def _push(items: list[str]) -> None:
        for item in items:
            v = item.strip()
            if v and v not in out:
                out.append(v)

    explicit_keys = list(_EXPLICIT_TARGET_KEYS)
    for k in target_fields or []:
        ks = str(k)
        if ks and ks not in explicit_keys:
            explicit_keys.append(ks)
    explicit_set = set(explicit_keys)

    for key in explicit_keys:
        value = (args or {}).get(key)
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            raw = item.strip()
            if raw.lower().startswith(("http://", "https://")) and " " not in raw:
                _push([raw])
                continue
            for tok in re.split(r"[\s,]+", raw):
                _push(_token_to_targets(tok, allow_bare_domain=True, common_tld_only=False))

    for key, value in (args or {}).items():
        if key in explicit_set or key in ("command", "cmd"):
            continue
        if isinstance(value, (list, tuple)) and key in _ARGV_LIST_KEYS:
            for item in value:
                if isinstance(item, str) and item.strip():
                    _push(
                        _token_to_targets(
                            item.strip(), allow_bare_domain=True, common_tld_only=True
                        )
                    )
        elif isinstance(value, str):
            v = value.strip()
            if v.lower().startswith(("http://", "https://")) and " " not in v:
                _push([v])
            elif "://" in v:
                for u in _URL_RE.findall(v):
                    _push([u.rstrip("),.;]")])
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    _push(
                        _token_to_targets(
                            item.strip(), allow_bare_domain=False, common_tld_only=True
                        )
                    )

    command = (args or {}).get("command") or (args or {}).get("cmd") or ""
    if isinstance(command, str) and command:
        for match in _URL_RE.findall(command):
            cleaned = match.rstrip("),.;]")
            if cleaned:
                _push([cleaned])
        for ip in _IPV4_RE.findall(command):
            parts = ip.split(".")
            if all(0 <= int(part) <= 255 for part in parts):
                _push([ip])
        for tok in re.findall(r"(?<![\w])(?:0[xX][0-9a-fA-F]{5,8}|\d{7,10})(?![\w])", command):
            nip = _normalize_ip_token(tok)
            if nip:
                _push([nip])
        for dom in _DOMAIN_RE.findall(command):
            low = dom.lower()
            if _is_domain_text(low, allow_any_alpha_tld=True, common_tld_only=True):
                _push([low])
    # F-01: custom tools can carry targets in arbitrary placeholder keys or template
    # argv values. Scan every string/list value for target-like tokens so scope
    # enforcement cannot be bypassed via a non-standard key name.
    if tool_name.startswith("custom__"):
        for key, value in (args or {}).items():
            if key in ("command", "cmd"):
                continue
            if isinstance(value, str):
                v = value.strip()
                if not v:
                    continue
                if v.lower().startswith(("http://", "https://")) and " " not in v:
                    _push([v])
                    continue
                for tok in re.split(r"[\s,]+", v):
                    _push(_token_to_targets(tok, allow_bare_domain=True, common_tld_only=False))
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if isinstance(item, str) and item.strip():
                        _push(_token_to_targets(item.strip(), allow_bare_domain=True, common_tld_only=False))
    return out


def _is_network_touching(tool_name: str, safety_class: str, targets: list[str], command: str) -> bool:
    if tool_name in ("bash", "sandbox__bash") or "bash" in tool_name:
        return bool(targets) or bool(_NETWORK_CMD_RE.search(command))
    return safety_class in ("active_recon", "high_impact", "package_install") or bool(targets)


def _rule_get(rule: Any, key: str) -> Any:
    if isinstance(rule, dict):
        return rule.get(key)
    return getattr(rule, key, None)


def _rule_applies_to_session(rule: Any, session_id: str | None) -> bool:
    """F-05: a session-scoped trusted rule only applies inside its own session.

    Rules with no ``session_id`` (engagement-wide / legacy rows) always apply.
    A rule carrying a ``session_id`` applies only when the caller is in that
    same session; otherwise it is skipped so a grant in session A cannot
    auto-approve commands in session B.
    """
    rule_session = _rule_get(rule, "session_id")
    if not rule_session:
        return True
    return bool(session_id) and str(rule_session) == str(session_id)


def _rule_is_expired(rule: Any, now: datetime) -> bool:
    """F-05: honour the ``expires_at`` TTL backstop on trusted rules."""
    expires_at = _rule_get(rule, "expires_at")
    if expires_at is None:
        return False
    if not isinstance(expires_at, datetime):
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= now


def _rules_for_context(rules: list[Any], session_id: str | None) -> list[Any]:
    """F-05: keep only trusted rules valid for ``session_id`` and not expired."""
    now = datetime.now(timezone.utc)
    return [
        r for r in rules
        if _rule_applies_to_session(r, session_id) and not _rule_is_expired(r, now)
    ]


_MANDATORY_METADATA_IPS = frozenset({"169.254.169.254", "169.254.170.2", "fd00:ec2::254"})


def _is_mandatory_metadata_or_link_local_target(target: str) -> bool:
    text = str(target or "").strip()
    if not text:
        return False
    try:
        if "://" in text:
            host = urlsplit(text).hostname or ""
        else:
            parsed = urlsplit("//" + text)
            host = parsed.hostname or text.split("/")[0]
    except ValueError:
        return False
    host = host.strip("[]").lower().rstrip(".")
    if host == "metadata.google.internal":
        return True
    try:
        addr = ipaddress.ip_address(host)
        mapped = getattr(addr, "ipv4_mapped", None) or addr
    except ValueError:
        return False
    return str(mapped) in _MANDATORY_METADATA_IPS or bool(mapped.is_link_local)


class PolicyGate:
    def __init__(self, session_factory=None) -> None:
        self.session_factory = session_factory

    async def evaluate(
        self,
        *,
        tool_name: str,
        args: dict,
        safety_class: str | None = None,
        category: str = "custom",
        context: PolicyContext,
        session: AsyncSession | None = None,
        trusted_rules: list[dict] | None = None,
        low_impact: bool = True,
        target_fields: list[str] | None = None,
    ) -> PolicyDecision:
        args = dict(args or {})
        scope = context.scope if context.scope is not None else EngagementScope()
        command = str(args.get("command") or args.get("cmd") or "")
        is_bash = tool_name in ("bash", "sandbox__bash") or tool_name.endswith("__bash")

        # F-02: evaluate Armory tools on the canonical constructed argv so flags,
        # argv, and extra_args are all inspected and ignored args fields are not
        # phantom-checked. armory_argv.py only imports catalog + re (no cycle).
        armory_argv: list[str] | None = None
        if tool_name.startswith("armory__"):
            from mendicant.tools.armory_argv import build_armory_argv, get_armory_spec

            _tid = tool_name.split("armory__", 1)[1]
            _spec = get_armory_spec(_tid)
            if _spec is not None:
                try:
                    armory_argv = build_armory_argv(_spec, args)
                except ValueError:
                    armory_argv = None

        # 1. Emergency stop, including persisted policy_stopped in SQLite.
        if not context.emergency_stop and self.session_factory is not None and context.engagement_id:
            stopped = await self._read_policy_stopped(context.engagement_id)
            if stopped:
                context.emergency_stop = True

        mapped = CATEGORY_POLICY_CLASS.get(category)
        sc = safety_class or mapped or (category if category in SAFETY_CLASSES else None)
        if sc not in SAFETY_CLASSES:
            sc = "passive" if tool_name in _PASSIVE_TOOLS else "active_recon"
        if category == "package_install" or (is_bash and _PKG_INSTALL_RE.search(command)):
            sc = "package_install"
        if is_bash and command and sc not in ("scope_edit",):
            if _BASH_HIGH_IMPACT_RE.search(command):
                sc = "high_impact"
                if category in ("shell", "bash", "custom"):
                    category = "exploit"
            elif (_BASH_HIGH_RATE_RE.search(command) or _BASH_WRITE_HTTP_RE.search(command)) and sc == "active_recon":
                low_impact = False

        if context.emergency_stop:
            return PolicyDecision(
                False, False, "emergency_stop", sc, category, [], False, "blocked"
            )
        scope_edit = category == "scope_edit" or tool_name in _SCOPE_EDIT_TOOLS or sc == "scope_edit"
        raw_targets = extract_targets_extended(args, tool_name, target_fields=target_fields)
        if armory_argv is not None:
            raw_targets = raw_targets + _armory_argv_targets(armory_argv)
        targets = [t for t in raw_targets if not any(ch in t for ch in ("$", "{", "}", "`"))]

        # F-03: extract CLI port constraints from the command / canonical argv.
        call_port_intervals, call_ports_malformed = _extract_call_port_specs(_command_tokens(command, armory_argv))

        local_shell = is_bash and not targets and not _NETWORK_CMD_RE.search(command) and not _SHELL_OBFUSCATION_RE.search(command)
        if local_shell and safety_class is None and category in ("custom", "bash") and sc not in ("package_install", "high_impact", "scope_edit"):
            sc = "local_write"

        network_touching = False if (sc == "local_write" and not is_bash) else _is_network_touching(tool_name, sc, targets, command)

        # Outside time window blocks external actions, not internal read tools.
        if network_touching and not scope.in_window():
            return PolicyDecision(
                False, False, "outside_engagement_window", sc, category, targets, False, "blocked"
            )

        # F-03: enforce allowed_ports from CLI port flags. Malformed or disallowed
        # port specs fail closed (bounded interval-membership check, no expansion).
        if scope.allowed_ports:
            if call_ports_malformed:
                return PolicyDecision(
                    False, False, "out_of_scope", sc, category, targets, True, "blocked"
                )
            _allowed_ports = set(scope.allowed_ports)
            for _lo, _hi in call_port_intervals:
                if not all(_p in _allowed_ports for _p in range(_lo, _hi + 1)):
                    return PolicyDecision(
                        False, False, "out_of_scope", sc, category, targets, True, "blocked"
                    )

        # Scope checks for explicit targets on network-touching or shell calls.
        # F-01: custom tools are scope-checked even when classified local_write
        # (local_write is an approval exemption, not a scope exemption).
        if targets and (network_touching or sc != "local_write" or tool_name.startswith("custom__")):
            for t in targets:
                has_explicit_port = _target_has_explicit_port(t)
                port: int | None = None
                if not has_explicit_port:
                    raw_port = args.get("port")
                    if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
                        port = raw_port
                    elif call_port_intervals:
                        # A CLI port flag is the determinable port for this target.
                        port = call_port_intervals[0][0]
                # F-03: require port enforcement for network-touching checks so an
                # unknown effective port fails closed instead of skipping the rule.
                require_port = network_touching
                if _is_mandatory_metadata_or_link_local_target(t) or not scope.allows(t, port=port, require_allowed_port=require_port):
                    return PolicyDecision(
                        False, False, "out_of_scope", sc, category, targets, True, "blocked"
                    )

        # F-02: Armory target-source/config flags reference files that live in the
        # sandbox mount namespace and cannot be verified here. Fail closed: -iR
        # (random internet targets) is fundamentally out-of-scope; file-based target
        # lists require explicit human approval in every mode.
        if armory_argv is not None:
            _src_present = set()
            for _tok in armory_argv:
                if _tok in _ARMORY_TARGET_SOURCE_FLAGS:
                    _src_present.add(_tok)
                elif _tok.startswith("--") and "=" in _tok and _tok.split("=", 1)[0] in _ARMORY_TARGET_SOURCE_FLAGS:
                    _src_present.add(_tok.split("=", 1)[0])
            if "-iR" in _src_present:
                return PolicyDecision(
                    False, False, "out_of_scope", sc, category, targets, True, "blocked"
                )
            if _src_present:
                return PolicyDecision(
                    True, True, "armory_target_source_requires_approval", sc, category, targets, False, "approval_required"
                )

        # Fail-safe on opaque shell network commands that bypass lexical extraction.
        # F-06: match path-qualified binaries and interpreter inline code, and unify
        # obfuscation detection (including $(...) and backticks).
        opaque_shell = False
        if is_bash:
            _net = bool(_NETWORK_CMD_RE.search(command))
            _interp_inline = bool(_INTERP_INLINE_RE.search(command))
            _obf = bool(_SHELL_OBFUSCATION_RE.search(command))
            if (_net or _interp_inline) and (not targets or _obf):
                opaque_shell = True
            elif _obf and not local_shell and targets:
                opaque_shell = True

        # Scope edit always requires explicit human approval, trusted rules never bypass.
        if scope_edit:
            return PolicyDecision(
                True, True, "scope_edit_requires_approval", sc, category, targets, False, "approval_required"
            )

        # Trusted rules (passed in or persisted for this engagement).
        # F-05: session-scoped rules apply only inside their own session and
        # expired rules are ignored, in both the persisted and injected paths.
        ctx_session = getattr(context, "session_id", None)
        rules = trusted_rules
        if rules is None:
            rules = await self._load_trusted_rules(
                context.engagement_id, session, session_id=ctx_session
            )
        else:
            rules = _rules_for_context(rules, ctx_session)
        trusted_match = self._matches_trusted_rule(rules or [], tool_name, command)

        opaque_obfuscated = bool(_SHELL_OBFUSCATION_RE.search(command))
        # F-05: a trusted rule must never waive an opaque-shell approval when the
        # command is obfuscated or pulls targets from a file/config flag.
        target_source_flag = bool(_BASH_TARGET_SOURCE_RE.search(command))
        if opaque_shell and (not trusted_match or opaque_obfuscated or target_source_flag):
            return PolicyDecision(
                True, True, "opaque_shell_network_target", sc, category, targets, False, "approval_required"
            )

        mode = (context.mode or "guided").lower()
        mode = {"chat_recon": "recon", "chat_guided": "guided", "chat_auto": "auto"}.get(mode, mode)

        # F-02 safety net: Armory network tools with no verifiable targets must not
        # silently policy_allow in guided/recon modes.
        if tool_name.startswith("armory__") and not targets and sc in ("active_recon", "high_impact") and mode in ("guided", "recon"):
            return PolicyDecision(
                True, True, "armory_targets_unverifiable", sc, category, targets, False, "approval_required"
            )

        requires = False
        reason = "policy_allow"
        if sc == "passive":
            requires = False
        elif sc == "local_write":
            requires = False
        elif sc == "package_install":
            requires = mode != "auto"
        elif sc == "active_recon":
            requires = mode == "recon" and not low_impact
        elif sc == "high_impact":
            requires = mode != "auto"
            ask = set(context.always_ask_categories or [])
            if category in ask or tool_name in ask or sc in ask or "high_impact" in ask:
                requires = True
        else:
            requires = mode != "auto"

        ask = set(context.always_ask_categories or [])
        if sc in ("high_impact", "package_install", "active_recon") and (category in ask or tool_name in ask or sc in ask):
            requires = True
        if sc in ("high_impact", "package_install", "active_recon") and requires and trusted_match:
            # F-05: a tool-wide bash rule must not waive high_impact or
            # package_install approvals; only active_recon (and non-bash tools)
            # may be auto-cleared by a matching trusted rule.
            if not (is_bash and sc in ("high_impact", "package_install")):
                requires = False
                reason = "trusted_rule"
        if requires:
            if reason in ("", "policy_allow"):
                reason = "always_ask_category" if (category in ask or tool_name in ask or sc in ask) else "policy_requires_approval"
            return PolicyDecision(
                True, True, reason, sc, category, targets, False, "approval_required"
            )
        return PolicyDecision(True, False, "policy_allow" if not trusted_match else "trusted_rule", sc, category, targets, False, "allowed")

    async def _read_policy_stopped(self, engagement_id: str) -> bool:
        async def _q(s: AsyncSession) -> bool:
            row = (
                await s.execute(select(Engagement.policy_stopped).where(Engagement.id == engagement_id))
            ).scalar_one_or_none()
            return bool(row)

        return await run_read_tx(self.session_factory, _q)

    async def _load_trusted_rules(
        self, engagement_id: str | None, session: AsyncSession | None, session_id: str | None = None
    ) -> list[Any]:
        if not engagement_id:
            return []
        stmt = select(TrustedRule).where(TrustedRule.engagement_id == engagement_id)
        if session is not None:
            rows = list((await session.execute(stmt)).scalars().all())
        elif self.session_factory is None:
            return []
        else:
            async def _q(s: AsyncSession) -> list[Any]:
                return list((await s.execute(stmt)).scalars().all())
            rows = await run_read_tx(self.session_factory, _q)
        # F-05: keep only rules that apply to this session and have not expired.
        return _rules_for_context(rows, session_id)

    @staticmethod
    def _matches_trusted_rule(rules: list[Any], tool_name: str, command: str) -> bool:
        for rule in rules:
            rtype = _rule_get(rule, "rule_type")
            rvalue = _rule_get(rule, "rule_value") or ""
            rtool = _rule_get(rule, "tool_name")
            if rtype == "tool":
                if rvalue == tool_name or rtool == tool_name:
                    return True
            elif rtype == "command_prefix" and rvalue and command:
                # F-05: match on a token boundary so a prefix rule for "nmap" does
                # not match "nmapping", and bind rtool to the tool when present.
                prefix = rvalue.strip()
                if prefix and (command == prefix or command.startswith(prefix.rstrip() + " ")) and (not rtool or rtool == tool_name):
                    return True
        return False
