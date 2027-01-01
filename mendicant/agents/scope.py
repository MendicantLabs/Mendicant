"""Engagement target scope validation and enforcement.

Scope rules are deterministic and local: CIDR containment/overlap, label-exact
IDNA domain suffixes, explicit deny precedence, allowed port restrictions, and
an optional half-open engagement time window. Network-touching tool calls are
hard-blocked before approval or execution when outside scope.
"""

from __future__ import annotations

import ipaddress
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

TARGET_ARG_KEYS = (
    "target",
    "host",
    "ip",
    "url",
    "domain",
    "rhost",
    "address",
    "hostname",
)

_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _canonical_host(raw: str, *, allow_single_label: bool = True) -> str:
    value = (raw or "").strip()
    if not value or any(ch.isspace() for ch in value):
        raise ValueError(f"invalid target host: {raw!r}")
    if "/" in value:
        raise ValueError(f"unexpected CIDR in host: {raw!r}")
    try:
        addr = ipaddress.ip_address(value)
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr)
    except ValueError:
        pass
    ascii_name = value.encode("idna").decode("ascii").lower()
    if ascii_name.endswith("."):
        ascii_name = ascii_name[:-1]
    if not ascii_name or len(ascii_name) > 253 or ":" in ascii_name:
        raise ValueError(f"invalid domain: {raw!r}")
    labels = ascii_name.split(".")
    if any(not _DOMAIN_LABEL.match(label) for label in labels):
        raise ValueError(f"invalid domain labels: {raw!r}")
    if not allow_single_label and len(labels) < 2:
        raise ValueError(f"domain must contain a dot: {raw!r}")
    return ascii_name


def _normalize_ip_or_domain(raw: str) -> tuple[str, object]:
    """Return (kind, canonical) where kind is ip, cidr, or domain."""
    value = (raw or "").strip()
    if not value:
        raise ValueError("target must not be empty")
    if "/" in value and "://" not in value:
        net = ipaddress.ip_network(value, strict=False)
        return "cidr", net
    try:
        addr = ipaddress.ip_address(value.strip("[]"))
        mapped = getattr(addr, "ipv4_mapped", None)
        return "ip", mapped if mapped is not None else addr
    except ValueError:
        pass
    return "domain", _canonical_host(value)


def _parse_dt(value: datetime | str | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid ISO datetime: {value!r}") from exc
    elif isinstance(value, datetime):
        dt = value
    else:
        raise ValueError(f"unsupported datetime value: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _url_host_port(target: str) -> tuple[str, int | None, bool, str | None]:
    """Extract (host, explicit_port, invalid_port, scheme) from target text."""
    text = (target or "").strip()
    if "://" in text:
        try:
            parts = urlsplit(text)
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            # Invalid port syntax still exposes hostname when possible, but is unsafe.
            try:
                host = urlsplit(text).hostname or ""
            except ValueError:
                return "", None, True, None
            return host, None, True, None
        if not host:
            return "", None, True, parts.scheme.lower()
        scheme = parts.scheme.lower()
        return host, port, False, scheme
    # Bracketed IPv6 with optional port.
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return text.strip("[]"), None, True, None
        host = text[1:end]
        rest = text[end + 1 :]
        if not rest:
            return host, None, False, None
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
            if 1 <= port <= 65535:
                return host, port, False, None
            return host, None, True, None
        return host, None, True, None
    try:
        addr = ipaddress.ip_address(text)
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr), None, False, None
    except ValueError:
        pass
    if text.count(":") == 1:
        host, port_s = text.rsplit(":", 1)
        if port_s.isdigit():
            port = int(port_s)
            if 1 <= port <= 65535:
                return host, port, False, None
            return host, None, True, None
        return host, None, True, None
    return text, None, False, None


def _matches_domain(host: str, rule: str) -> bool:
    return host == rule or host.endswith("." + rule)


@dataclass
class EngagementScope:
    """Authorized scope rules for one engagement (backward compatible)."""

    allowed_networks: list[str] = field(default_factory=list)
    allowed_domains: list[str] = field(default_factory=list)
    denied_targets: list[str] = field(default_factory=list)
    allowed_ports: list[int] | None = None
    starts_at: datetime | str | None = None
    ends_at: datetime | str | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        compiled = self._compile(
            self.allowed_networks,
            self.allowed_domains,
            self.denied_targets,
            self.allowed_ports,
            self.starts_at,
            self.ends_at,
        )
        self._apply_compiled(compiled)

    @staticmethod
    def _compile(
        allowed_networks: list[str] | None,
        allowed_domains: list[str] | None,
        denied_targets: list[str] | None,
        allowed_ports: list[int] | None,
        starts_at: datetime | str | None,
        ends_at: datetime | str | None,
    ) -> dict:
        nets = []
        norm_networks: list[str] = []
        for cidr in allowed_networks or []:
            try:
                net = ipaddress.ip_network(str(cidr).strip(), strict=False)
            except ValueError as exc:
                raise ValueError(f"invalid CIDR in scope: {cidr!r}") from exc
            if net.prefixlen == 0:
                raise ValueError("wildcard-all CIDR 0.0.0.0/0 or ::/0 is not allowed in scope")
            nets.append(net)
            norm_networks.append(str(net))

        domains: list[str] = []
        for dom in allowed_domains or []:
            norm = _canonical_host(str(dom), allow_single_label=True)
            domains.append(norm)

        denied_nets = []
        denied_domains: list[str] = []
        norm_denied: list[str] = []
        for item in denied_targets or []:
            text = str(item).strip()
            if not text:
                raise ValueError("denied_targets entries must not be empty")
            kind, parsed = _normalize_ip_or_domain(text)
            if kind == "cidr":
                denied_nets.append(parsed)
                norm_denied.append(str(parsed))
            elif kind == "ip":
                net = ipaddress.ip_network(f"{parsed}/{parsed.max_prefixlen}", strict=False)
                denied_nets.append(net)
                norm_denied.append(str(parsed))
            else:
                denied_domains.append(parsed)
                norm_denied.append(parsed)

        if allowed_ports is None:
            ports = None
        else:
            ports = []
            for p in allowed_ports:
                if isinstance(p, bool) or not isinstance(p, int) or not (1 <= p <= 65535):
                    raise ValueError(f"allowed port must be an integer 1..65535: {p!r}")
                if p not in ports:
                    ports.append(p)
            ports = list(ports)

        start_dt = _parse_dt(starts_at)
        end_dt = _parse_dt(ends_at)
        if start_dt is not None and end_dt is not None and end_dt <= start_dt:
            raise ValueError("ends_at must be strictly after starts_at")

        return {
            "allowed_networks": norm_networks,
            "allowed_domains": list(domains),
            "denied_targets": norm_denied,
            "allowed_ports": ports,
            "starts_at": start_dt,
            "ends_at": end_dt,
            "nets": nets,
            "denied_nets": denied_nets,
            "denied_domains": denied_domains,
        }

    def _apply_compiled(self, data: dict) -> None:
        self.allowed_networks = data["allowed_networks"]
        self.allowed_domains = data["allowed_domains"]
        self.denied_targets = data["denied_targets"]
        self.allowed_ports = data["allowed_ports"]
        self.starts_at = data["starts_at"]
        self.ends_at = data["ends_at"]
        self._allowed_nets = data["nets"]
        self._denied_nets = data["denied_nets"]
        self._denied_domains = data["denied_domains"]

    def allows(self, target: str, port: int | None = None, require_allowed_port: bool = False) -> bool:
        with self._lock:
            if not isinstance(target, str) or not target.strip():
                return False
            if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535)):
                return False

            raw_host, explicit_port, invalid_port, scheme = _url_host_port(target)
            if invalid_port or not raw_host:
                return False
            effective_port = port
            if effective_port is None:
                effective_port = explicit_port
            if effective_port is None and scheme in ("http", "https") and "://" in target:
                effective_port = 443 if scheme == "https" else 80

            # F-03: enforce allowed_ports. When a port restriction is configured and
            # the effective port is unknown (bare host, no explicit port, no default
            # scheme), fail closed only if the caller requires port enforcement;
            # non-network callers (asset tagging, importer, graph, UI) keep pure
            # host-membership behavior via the default.
            if self.allowed_ports:
                if effective_port is not None and effective_port not in self.allowed_ports:
                    return False
                if effective_port is None and require_allowed_port:
                    return False

            # CIDR target handling (no URL).
            if "://" not in target and "/" in raw_host:
                try:
                    net = ipaddress.ip_network(target.strip(), strict=False)
                except ValueError:
                    try:
                        net = ipaddress.ip_network(raw_host, strict=False)
                    except ValueError:
                        return False
                if net.prefixlen == 0:
                    return False
                for dnet in self._denied_nets:
                    if net.version == dnet.version and net.overlaps(dnet):
                        return False
                return any(net.version == anet.version and net.subnet_of(anet) for anet in self._allowed_nets)

            try:
                kind, canon = _normalize_ip_or_domain(raw_host)
            except ValueError:
                return False

            if kind == "cidr":
                net = canon
                if net.prefixlen == 0:
                    return False
                for dnet in self._denied_nets:
                    if net.version == dnet.version and net.overlaps(dnet):
                        return False
                return any(net.version == anet.version and net.subnet_of(anet) for anet in self._allowed_nets)

            if kind == "ip":
                addr = canon
                for dnet in self._denied_nets:
                    if addr.version == dnet.version and addr in dnet:
                        return False
                return any(addr.version == anet.version and addr in anet for anet in self._allowed_nets)

            host = canon
            for ddom in self._denied_domains:
                if _matches_domain(host, ddom):
                    return False
            if not self.allowed_domains:
                return False
            return any(_matches_domain(host, d) for d in self.allowed_domains)

    def allows_all(self, targets: list[str], port: int | None = None) -> bool:
        return all(self.allows(t, port=port) for t in targets)

    def replace(
        self,
        allowed_networks: list[str] | None = None,
        allowed_domains: list[str] | None = None,
        denied_targets: list[str] | None = None,
        allowed_ports: list[int] | None = None,
        starts_at: datetime | str | None = None,
        ends_at: datetime | str | None = None,
    ) -> None:
        """Atomically replace all rules in place; bad rules leave old state intact."""
        data = self._compile(
            allowed_networks or [],
            allowed_domains or [],
            denied_targets or [],
            allowed_ports,
            starts_at,
            ends_at,
        )
        with self._lock:
            self._apply_compiled(data)

    def in_window(self, now: datetime | None = None) -> bool:
        current = _parse_dt(now) if now is not None else datetime.now(timezone.utc)
        assert current is not None
        with self._lock:
            if self.starts_at is not None and current < self.starts_at:
                return False
            if self.ends_at is not None and current >= self.ends_at:
                return False
        return True

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "allowed_networks": list(self.allowed_networks),
                "allowed_domains": list(self.allowed_domains),
                "denied_targets": list(self.denied_targets),
                "allowed_ports": list(self.allowed_ports) if self.allowed_ports is not None else None,
                "starts_at": self.starts_at.isoformat() if isinstance(self.starts_at, datetime) else None,
                "ends_at": self.ends_at.isoformat() if isinstance(self.ends_at, datetime) else None,
            }

    @classmethod
    def from_dict(cls, data: dict | None) -> "EngagementScope":
        d = data or {}
        if isinstance(d.get("scope"), dict) and not any(k in d for k in ("allowed_networks", "allowed_domains")):
            d = d["scope"]
        return cls(
            allowed_networks=list(d.get("allowed_networks") or []),
            allowed_domains=list(d.get("allowed_domains") or []),
            denied_targets=list(d.get("denied_targets") or []),
            allowed_ports=list(d["allowed_ports"]) if d.get("allowed_ports") is not None else None,
            starts_at=d.get("starts_at"),
            ends_at=d.get("ends_at"),
        )


def extract_targets(args: dict) -> list[str]:
    """Pull target-looking values out of tool arguments (backward compatible)."""
    targets: list[str] = []
    for key, value in (args or {}).items():
        if isinstance(value, str) and (key.lower() in TARGET_ARG_KEYS or key.lower() == "targets" or _looks_like_target(value)):
            targets.append(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and (
                    key.lower() in TARGET_ARG_KEYS or key.lower() == "targets" or _looks_like_target(item)
                ):
                    targets.append(item)
    return list(dict.fromkeys(targets))


def _host_of(target: str) -> str:
    raw_host, _port, invalid, _scheme = _url_host_port(target)
    if invalid or not raw_host:
        return ""
    try:
        addr = ipaddress.ip_address(raw_host.strip("[]"))
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr)
    except ValueError:
        pass
    return raw_host.strip("[]").lower().rstrip(".")


def _looks_like_target(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if "://" in value:
        return bool(_host_of(value))
    host = _host_of(value)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return "." in host and all(c.isalnum() or c in ".-_:" for c in host)
