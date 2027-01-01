"""Deterministic M1 tool policy gate (PRD 6.7).

Hard boundaries (emergency stop, engagement time window for external actions,
and target scope) are evaluated before trust rules or autonomy-mode approval
rules and can never be bypassed by trusted_rules or auto mode.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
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
_NETWORK_CMD_RE = re.compile(
    r"(?:^|[\s;&|/(])(curl|wget|nmap|nc|netcat|masscan|nikto|sqlmap|ffuf|httpx|nuclei|dig|host|nslookup|ping|arp-scan|ruby|python3?)\b",
    re.IGNORECASE,
)
_NETWORK_TOOLS_ONLY_RE = re.compile(
    r"(?:^|[;&|]\s*|\(\s*)(?:(?:sudo|env)\s+)*(curl|wget|nmap|nc|netcat|masscan|nikto|sqlmap|ffuf|httpx|nuclei|dig|nslookup|ping|arp-scan)\b",
    re.IGNORECASE,
)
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
    return out


def _is_network_touching(tool_name: str, safety_class: str, targets: list[str], command: str) -> bool:
    if tool_name in ("bash", "sandbox__bash") or "bash" in tool_name:
        return bool(targets) or bool(_NETWORK_TOOLS_ONLY_RE.search(command))
    return safety_class in ("active_recon", "high_impact", "package_install") or bool(targets)


def _rule_get(rule: Any, key: str) -> Any:
    if isinstance(rule, dict):
        return rule.get(key)
    return getattr(rule, key, None)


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
        targets = [t for t in raw_targets if not any(ch in t for ch in ("$", "{", "}", "`"))]

        local_shell = is_bash and not targets and not _NETWORK_TOOLS_ONLY_RE.search(command) and not re.search(r"(?:\$\{|\$\w+|base64\s+-d)", command)
        if local_shell and safety_class is None and category in ("custom", "bash") and sc not in ("package_install", "high_impact", "scope_edit"):
            sc = "local_write"

        network_touching = False if (sc == "local_write" and not is_bash) else _is_network_touching(tool_name, sc, targets, command)

        # Outside time window blocks external actions, not internal read tools.
        if network_touching and not scope.in_window():
            return PolicyDecision(
                False, False, "outside_engagement_window", sc, category, targets, False, "blocked"
            )

        # Scope checks for explicit targets on network-touching or shell calls.
        if targets and (network_touching or sc != "local_write"):
            for t in targets:
                raw_port = args.get("port")
                port = (
                    raw_port
                    if isinstance(raw_port, int) and not isinstance(raw_port, bool) and not _target_has_explicit_port(t)
                    else None
                )
                if _is_mandatory_metadata_or_link_local_target(t) or not scope.allows(t, port=port):
                    return PolicyDecision(
                        False, False, "out_of_scope", sc, category, targets, True, "blocked"
                    )

        # Fail-safe on opaque shell network commands that bypass lexical extraction.
        opaque_shell = False
        if is_bash and (_NETWORK_TOOLS_ONLY_RE.search(command) or re.search(r"(?:\$\{|\$\w+|base64\s+(?:-d|--decode))", command)):
            has_obfuscation = bool(re.search(r"(?:\$\{|\$\w+|base64\s+(?:-d|--decode))", command))
            if _NETWORK_TOOLS_ONLY_RE.search(command) and (not targets or has_obfuscation):
                opaque_shell = True
            elif has_obfuscation and not local_shell and targets:
                opaque_shell = True

        # Scope edit always requires explicit human approval, trusted rules never bypass.
        if scope_edit:
            return PolicyDecision(
                True, True, "scope_edit_requires_approval", sc, category, targets, False, "approval_required"
            )

        # Trusted rules (passed in or persisted for this engagement).
        rules = trusted_rules
        if rules is None:
            rules = await self._load_trusted_rules(context.engagement_id, session)
        trusted_match = self._matches_trusted_rule(rules or [], tool_name, command)

        opaque_obfuscated = bool(re.search(r"(?:\$\{|\$\w+|base64\s+(?:-d|--decode))", command))
        if opaque_shell and (not trusted_match or opaque_obfuscated):
            return PolicyDecision(
                True, True, "opaque_shell_network_target", sc, category, targets, False, "approval_required"
            )

        mode = (context.mode or "guided").lower()
        mode = {"chat_recon": "recon", "chat_guided": "guided", "chat_auto": "auto"}.get(mode, mode)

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

    async def _load_trusted_rules(self, engagement_id: str | None, session: AsyncSession | None) -> list[Any]:
        if not engagement_id:
            return []
        stmt = select(TrustedRule).where(TrustedRule.engagement_id == engagement_id)
        if session is not None:
            return list((await session.execute(stmt)).scalars().all())
        if self.session_factory is None:
            return []

        async def _q(s: AsyncSession) -> list[Any]:
            return list((await s.execute(stmt)).scalars().all())

        return await run_read_tx(self.session_factory, _q)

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
                if command.startswith(rvalue) and (not rtool or rtool == tool_name):
                    return True
        return False
