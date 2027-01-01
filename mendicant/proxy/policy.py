"""Proxy upstream ACL and standalone scope rules (pure stdlib).

Stand-alone implementation of Mendicant's scope semantics so the proxy image
never imports ``mendicant.agents`` (whose package init pulls agent runtime
dependencies). Parity against ``EngagementScope.allows`` is enforced in tests.

Mandatory network denials apply regardless of engagement scope:
- Cloud metadata IPs/hostnames and link-local ranges.
- Internal service names (app, sandbox-manager, proxy, host.docker.internal).
- Control-net CIDRs when provided.
- Loopback targets unless explicitly in scope CIDR and not proxy control ports.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

METADATA_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)
METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.google"})
FORBIDDEN_UPSTREAM_HOSTS = frozenset(
    {
        "app",
        "sandbox-manager",
        "proxy",
        "proxy-ingest",
        "localhost",
        "host.docker.internal",
        "gateway.docker.internal",
        *METADATA_HOSTS,
    }
)
RESERVED_PROXY_PORTS = frozenset({8791, 8792})

# H-02: well-known sensitive / internal-service ports that must never be
# reachable as a proxy upstream ON INTERNAL/RESERVED ADDRESSES (loopback,
# link-local, control nets, multicast, unspecified, metadata). These are
# classic control-plane / C2 / exfiltration channels.
#
# Scope note: the block is deliberately limited to internal/reserved address
# classes. In-scope assessment targets on public or RFC1918 networks are NOT
# restricted here -- blocking, e.g., SSH/SMB on a real target would break
# legitimate assessments. The concern H-02 addresses is the proxy reaching its
# own management/control-plane-adjacent services.
SENSITIVE_INTERNAL_PORTS = frozenset(
    {
        22,     # SSH   -- management channel on internal addresses
        53,     # DNS   -- tunneling/exfil, internal resolvers
        135,    # MS RPC
        137,    # NetBIOS name service
        139,    # NetBIOS session service
        445,    # SMB/CIFS
        514,    # syslog
        6667,   # IRC   -- classic C2/exfil channel
        6668,   # IRC   (alternate)
        6669,   # IRC   (alternate)
        3389,   # RDP   -- management channel on internal addresses
    }
)

_RESOLVER = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mendicant-proxy-dns")


def _canonical_host(raw: str) -> str:
    value = (raw or "").strip()
    if not value or any(ch.isspace() for ch in value):
        raise ValueError(f"invalid host: {raw!r}")
    if "/" in value:
        raise ValueError(f"unexpected CIDR in host: {raw!r}")
    try:
        addr = ipaddress.ip_address(value.strip("[]"))
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr)
    except ValueError:
        pass
    ascii_name = value.encode("idna").decode("ascii").lower().rstrip(".")
    if not ascii_name or len(ascii_name) > 253 or ":" in ascii_name:
        raise ValueError(f"invalid domain: {raw!r}")
    labels = ascii_name.split(".")
    if any(not _DOMAIN_LABEL.match(label) for label in labels):
        raise ValueError(f"invalid domain labels: {raw!r}")
    return ascii_name


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    elif isinstance(value, datetime):
        dt = value
    else:
        raise ValueError(f"unsupported datetime: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _matches_domain(host: str, rule: str) -> bool:
    return host == rule or host.endswith("." + rule)


class ScopeRules:
    """Mirrors EngagementScope host/port allow semantics (pure stdlib)."""

    def __init__(
        self,
        allowed_networks: list[str] | None = None,
        allowed_domains: list[str] | None = None,
        denied_targets: list[str] | None = None,
        allowed_ports: list[int] | None = None,
        starts_at: Any = None,
        ends_at: Any = None,
    ) -> None:
        nets = []
        for cidr in allowed_networks or []:
            net = ipaddress.ip_network(str(cidr).strip(), strict=False)
            if net.prefixlen == 0:
                raise ValueError("0.0.0.0/0 or ::/0 scope is not allowed")
            nets.append(net)
        denied_nets: list[Any] = []
        denied_domains: list[str] = []
        for item in denied_targets or []:
            text = str(item).strip()
            if not text:
                continue
            if "/" in text and "://" not in text:
                denied_nets.append(ipaddress.ip_network(text, strict=False))
                continue
            try:
                addr = ipaddress.ip_address(text.strip("[]"))
                addr = getattr(addr, "ipv4_mapped", None) or addr
                denied_nets.append(ipaddress.ip_network(f"{addr}/{addr.max_prefixlen}", strict=False))
            except ValueError:
                denied_domains.append(_canonical_host(text))

        self.allowed_nets = nets
        self.allowed_domains = [_canonical_host(d) for d in (allowed_domains or [])]
        self.denied_nets = denied_nets
        self.denied_domains = denied_domains
        self.allowed_ports = list(allowed_ports) if allowed_ports is not None else None
        self.starts_at = _parse_dt(starts_at)
        self.ends_at = _parse_dt(ends_at)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ScopeRules":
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

    def in_window(self) -> bool:
        now = datetime.now(timezone.utc)
        if self.starts_at is not None and now < self.starts_at:
            return False
        if self.ends_at is not None and now >= self.ends_at:
            return False
        return True

    def allows_ip(self, addr: Any, port: int | None) -> bool:
        if self.allowed_ports and port is not None and port not in self.allowed_ports:
            return False
        for dnet in self.denied_nets:
            if addr.version == dnet.version and addr in dnet:
                return False
        return any(addr.version == anet.version and addr in anet for anet in self.allowed_nets)

    def allows_host(self, host: str, port: int | None) -> bool:
        if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535)):
            return False
        if self.allowed_ports and port is not None and port not in self.allowed_ports:
            return False
        try:
            canon = _canonical_host(host)
        except ValueError:
            return False
        if "/" in canon:
            return False
        try:
            addr = ipaddress.ip_address(canon)
            mapped = getattr(addr, "ipv4_mapped", None)
            return self.allows_ip(mapped or addr, port)
        except ValueError:
            pass
        for ddom in self.denied_domains:
            if _matches_domain(canon, ddom):
                return False
        if not self.allowed_domains:
            return False
        return any(_matches_domain(canon, d) for d in self.allowed_domains)


@dataclass(frozen=True)
class AclDecision:
    allowed: bool
    code: str
    reason: str


class ProxyUpstreamACL:
    def __init__(
        self,
        scope: ScopeRules,
        *,
        control_cidrs: list[str] | None = None,
        resolver: Callable[[str, int], list[str]] | None = None,
        resolve_dns: bool = True,
        extra_loopback_deny_ports: set[int] | None = None,
    ) -> None:
        self.scope = scope
        self.control_nets = [ipaddress.ip_network(c, strict=False) for c in (control_cidrs or [])]
        self._resolver = resolver
        self.resolve_dns = resolve_dns
        self.extra_loopback_deny_ports = set(extra_loopback_deny_ports or ()) | set(RESERVED_PROXY_PORTS)

    def _resolve_host(self, host: str, port: int) -> list[str]:
        if self._resolver is not None:
            return self._resolver(host, port)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return sorted({info[4][0].split("%")[0] for info in infos})

    def _is_internal_or_reserved(self, addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        """H-02: True for address classes treated as internal / control-plane.

        Loopback, link-local, multicast, unspecified, cloud-metadata, and any
        address inside a configured control net. Used to gate sensitive ports
        so the proxy can never reach its own management-adjacent services.
        """
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            return True
        if addr in METADATA_IPS:
            return True
        return any(addr.version == cnet.version and addr in cnet for cnet in self.control_nets)

    def _check_ip(self, ip_str: str, port: int, *, literal_host: str | None = None) -> AclDecision | None:
        try:
            addr = ipaddress.ip_address(ip_str)
            mapped = getattr(addr, "ipv4_mapped", None)
            if mapped is not None:
                addr = mapped
        except ValueError:
            return AclDecision(False, "invalid_ip", f"Unparseable IP {ip_str!r}")
        if addr in METADATA_IPS:
            return AclDecision(False, "metadata_forbidden", "Cloud metadata endpoint is blocked in all modes")
        if addr.is_link_local:
            return AclDecision(False, "link_local_forbidden", "Link-local ranges are blocked in all modes")
        for cnet in self.control_nets:
            if addr.version == cnet.version and addr in cnet:
                return AclDecision(False, "control_net_forbidden", "Control plane subnet is unreachable from proxies")
        # H-02: internal/reserved addresses must never be reachable on
        # well-known sensitive service ports. Metadata/link-local/control are
        # already denied above for every port; this closes the loopback escape
        # hatch (and any other internal class) against sensitive ports.
        if self._is_internal_or_reserved(addr) and port in SENSITIVE_INTERNAL_PORTS:
            return AclDecision(
                False,
                "sensitive_internal_port",
                f"Sensitive internal port {port} is not reachable on internal/reserved addresses",
            )
        if addr.is_loopback:
            # Explicit literal IP inside scope CIDR only, and never proxy control ports.
            if (
                literal_host is not None
                and not isinstance(port, bool)
                and port not in self.extra_loopback_deny_ports
            ):
                try:
                    lh = ipaddress.ip_address(literal_host)
                    if lh == addr and self.scope.allows_ip(addr, port) and self.scope.in_window():
                        return None
                except ValueError:
                    pass
            return AclDecision(False, "loopback_forbidden", "Loopback targets are blocked unless explicit in-scope literal IP")
        if addr.is_unspecified or addr.is_multicast:
            return AclDecision(False, "non_unicast_forbidden", "Unspecified or multicast targets are blocked")
        return None

    def check(self, host: str, port: int) -> AclDecision:
        if not isinstance(host, str) or not host.strip():
            return AclDecision(False, "missing_host", "Missing destination host")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            return AclDecision(False, "invalid_port", "Invalid destination port")
        try:
            canon = _canonical_host(host)
        except Exception:
            return AclDecision(False, "invalid_host", "Destination host failed canonicalization")

        if canon in FORBIDDEN_UPSTREAM_HOSTS:
            return AclDecision(False, "internal_service_forbidden", f"Internal service host {canon} is never a proxy upstream target")

        try:
            literal_ip = ipaddress.ip_address(canon)
        except ValueError:
            literal_ip = None

        literal_str = str(literal_ip) if literal_ip is not None else None
        if literal_ip is not None:
            ip_dec = self._check_ip(literal_str, port, literal_host=literal_str)
            if ip_dec is not None:
                return ip_dec
            if not self.scope.in_window():
                return AclDecision(False, "outside_engagement_window", "Engagement scope time window is not active")
            if not self.scope.allows_ip(literal_ip, port):
                code = "port_out_of_scope" if (self.scope.allowed_ports and port not in self.scope.allowed_ports) else "out_of_scope"
                return AclDecision(False, code, f"{canon}:{port} is outside engagement scope")
            return AclDecision(True, "allowed", "Allowed by scope")

        # Domain target: mandatory DNS resolution checks fail closed.
        if not self.scope.in_window():
            return AclDecision(False, "outside_engagement_window", "Engagement scope time window is not active")
        if not self.scope.allows_host(canon, port):
            code = "port_out_of_scope" if (self.scope.allowed_ports and port not in self.scope.allowed_ports) else "out_of_scope"
            return AclDecision(False, code, f"{canon}:{port} is outside engagement scope")

        if self.resolve_dns or self._resolver is not None:
            try:
                fut = _RESOLVER.submit(self._resolve_host, canon, port)
                resolved = fut.result(timeout=3.0)
            except Exception:
                return AclDecision(False, "dns_resolution_failed", "Destination DNS resolution failed; proxy fails closed")
            if not resolved:
                return AclDecision(False, "dns_resolution_empty", "Destination resolved to zero addresses")
            for ip_text in resolved:
                ip_dec = self._check_ip(ip_text, port, literal_host=None)
                if ip_dec is not None:
                    return ip_dec
            # Also enforce CIDR containment when only allowed_networks (no allowed_domains) matched?
            # Scope.allows_host already enforced domain rules or rejected; CIDR-only scopes have
            # allowed_domains == [] and therefore allows_host returned False above.
        return AclDecision(True, "allowed", "Allowed by domain scope rules")
