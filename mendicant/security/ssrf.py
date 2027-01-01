"""Outbound URL and archive safety validation (FR-SEC-04)."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

_METADATA_V6 = ipaddress.ip_network("fd00:ec2::/32")

# H-01: cloud-metadata hostnames that resolve to link-local metadata IPs.
# Blocked at the hostname level even when DNS resolution is disabled
# (resolve_dns=False), because the hostname itself identifies the metadata
# service -- a DNS lookup would only confirm what the name already says.
_FORBIDDEN_METADATA_HOSTNAMES = frozenset({"metadata.google.internal", "metadata.goog"})


class UnsafeURLError(ValueError):
    """Raised when an outbound URL violates scheme or metadata rules."""


def _ip_is_forbidden(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    if ip.version == 4 and ip == ipaddress.IPv4Address("169.254.169.254"):
        return True
    if ip.version == 6 and ip in _METADATA_V6:
        return True
    return False


def validate_outbound_url(
    url: str,
    *,
    allow_private: bool = True,
    allow_loopback: bool = True,
    allow_userinfo: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate an http/https URL and return its normalized form.

    Loopback and RFC1918 targets are permitted by default because operators
    run local Strata/vLLM/Ollama endpoints, but cloud metadata/link-local
    addresses are always blocked.
    """
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("URL must be a non-empty string")
    raw = url.strip()
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise UnsafeURLError(f"invalid URL: {exc}") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UnsafeURLError(f"unsupported URL scheme {scheme or '<missing>'!r}: only http/https allowed")
    if not allow_userinfo and (parts.username is not None or parts.password is not None):
        raise UnsafeURLError("userinfo credentials in URL are not allowed here")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("URL must include a hostname")
    host_clean = host.rstrip(".").lower()
    # H-01: block known cloud-metadata hostnames regardless of DNS resolution.
    if host_clean in _FORBIDDEN_METADATA_HOSTNAMES:
        raise UnsafeURLError(f"cloud metadata hostname is forbidden: {host_clean}")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError(f"invalid URL port: {exc}") from exc
    if not (1 <= port <= 65535):
        raise UnsafeURLError("URL port out of range")

    try:
        literal = ipaddress.ip_address(host_clean)
    except ValueError:
        literal = None
    if literal is not None:
        if _ip_is_forbidden(literal):
            raise UnsafeURLError(f"link-local or cloud metadata address is forbidden: {host_clean}")
        if literal.is_loopback and not allow_loopback:
            raise UnsafeURLError("loopback URL not allowed here")
        if literal.is_private and not literal.is_loopback and not allow_private:
            raise UnsafeURLError("private network URL not allowed here")
    elif resolve_dns:
        try:
            infos = socket.getaddrinfo(host_clean, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UnsafeURLError(f"could not resolve URL host {host_clean!r}") from exc
        for info in infos:
            ip_str = str(info[4][0])
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _ip_is_forbidden(ip):
                raise UnsafeURLError(f"resolved address {ip} is link-local or cloud metadata")
            if ip.is_loopback and not allow_loopback:
                raise UnsafeURLError("resolved loopback address not allowed here")

    default_port = 443 if scheme == "https" else 80
    netloc = host_clean if port == default_port else f"{host_clean}:{port}"
    if ":" in host_clean and not host_clean.startswith("["):
        netloc = f"[{host_clean}]" if port == default_port else f"[{host_clean}]:{port}"
    return urlunsplit((scheme, netloc, parts.path or "", parts.query, parts.fragment))






