#!/usr/bin/env python3
"""Render Caddy HTTPS configuration and non-secret Compose environment values."""

from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path
import re
import shlex
import socket
import sys

CADDY_IMAGE = "caddy:2.10.2@sha256:c3d7ee5d2b11f9dc54f947f68a734c84e9c9666c92c88a7f30b9cba5da182adb"
LOCAL_DOMAIN_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa", ".test", ".invalid")


def _default_local_ip() -> str:
    # UDP connect selects the route source address without sending a packet.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            value = sock.getsockname()[0]
            if value and not value.startswith("127."):
                return value
    except OSError:
        pass
    return "127.0.0.1"


def _parse_port(value: str, label: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer port") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{label} must be in 1..65535")
    return port


def _normalize_domain(raw: str) -> tuple[str, str]:
    value = raw.strip()
    if not value or "://" in value or any(ch.isspace() for ch in value):
        raise ValueError("domain must be a bare DNS name or IP address, without scheme or whitespace")
    candidate = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        ip = ipaddress.ip_address(candidate)
        if ip.version != 4:
            raise ValueError("IPv6 literal domains are not supported; use an IPv4 address or DNS name")
        return ip.compressed, ip.compressed
    except ValueError as exc:
        if "IPv6 literal" in str(exc):
            raise
        # Not an IP literal: validate as a DNS name below.
        pass
    domain = value.rstrip(".").lower()
    if len(domain) > 253 or not re.fullmatch(r"[a-z0-9.-]+", domain):
        raise ValueError("domain contains invalid characters")
    labels = domain.split(".")
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels):
        raise ValueError("domain labels are invalid")
    return domain, domain


def _host_for_url(value: str) -> str:
    return f"[{value}]" if ":" in value else value


def _select_mode(domain: str, requested: str) -> str:
    mode = requested.strip().lower()
    if mode not in ("auto", "internal", "public"):
        raise ValueError("TLS mode must be auto, internal, or public")
    if mode != "auto":
        return mode
    try:
        ipaddress.ip_address(domain)
        return "internal"
    except ValueError:
        pass
    if domain == "localhost" or domain.endswith(LOCAL_DOMAIN_SUFFIXES):
        return "internal"
    return "public"



def _validate_host_routes(subnet: ipaddress.IPv4Network, route_text: str | None = None) -> None:
    if route_text is None:
        path = Path("/proc/net/route")
        if not path.is_file():
            return
        route_text = path.read_text(encoding="utf-8")
    for line in route_text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        flags = int(fields[3], 16)
        dest_raw = int(fields[1], 16)
        mask_raw = int(fields[7], 16)
        iface = fields[0]
        # Docker bridge routes are checked precisely via `docker network inspect`
        # during full installation. Skipping them here prevents re-runs from
        # conflicting with this deployment's already-existing bridge route.
        if not (flags & 1) or dest_raw == 0 or iface == "lo" or iface.startswith(("br-", "docker0")):
            continue
        dest = ipaddress.IPv4Address(dest_raw.to_bytes(4, "little"))
        mask = ipaddress.IPv4Address(mask_raw.to_bytes(4, "little"))
        route_net = ipaddress.IPv4Network(f"{dest}/{mask}", strict=False)
        if route_net.overlaps(subnet):
            raise ValueError(f"HTTPS edge subnet {subnet} overlaps host route {route_net}; pass --edge-subnet with an unused range")


def render(domain_raw: str, mode_raw: str, bind_host: str, https_port_raw: str, http_port_raw: str, subnet_raw: str) -> dict[str, str]:
    domain, _ = _normalize_domain(domain_raw)
    mode = _select_mode(domain, mode_raw)
    try:
        bind_ip = ipaddress.IPv4Address(bind_host)
    except ipaddress.AddressValueError as exc:
        raise ValueError("HTTPS bind host must be an IPv4 address such as 0.0.0.0 or 192.168.1.50") from exc
    https_port = _parse_port(https_port_raw, "HTTPS port")
    http_port = _parse_port(http_port_raw, "HTTP port")
    try:
        subnet = ipaddress.IPv4Network(subnet_raw, strict=True)
    except ValueError as exc:
        raise ValueError("HTTPS edge subnet must be a valid IPv4 network in CIDR form") from exc
    if subnet.num_addresses < 4:
        raise ValueError("HTTPS edge subnet must contain at least 4 addresses")
    if http_port == https_port:
        raise ValueError("HTTP redirect port and HTTPS port must be different")
    _validate_host_routes(subnet)

    if mode == "public":
        if domain == "localhost" or domain.endswith(LOCAL_DOMAIN_SUFFIXES):
            raise ValueError(f"{domain} is not eligible for public ACME TLS; use internal mode")
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            pass
        else:
            raise ValueError("IP addresses use internal CA mode, not public ACME HTTP/TLS-ALPN certificates here")
        if https_port != 443 or http_port != 80:
            raise ValueError("public ACME mode requires external HTTPS port 443 and HTTP port 80")

    host_url = _host_for_url(domain)
    origin = f"https://{host_url}" + ("" if https_port == 443 else f":{https_port}")
    edge_ip = str(subnet.network_address + 2)
    site_address = origin

    global_block = "{\n    admin off\n}\n\n"
    tls_line = "    tls internal\n" if mode == "internal" else ""
    caddyfile = (
        global_block
        + f"{site_address} {{\n"
        + tls_line
        + "    encode zstd gzip\n"
        + "    header {\n"
        + '        Strict-Transport-Security "max-age=31536000"\n'
        + "    }\n"
        + "    reverse_proxy http://app:8787 {\n"
        + "        header_up X-Forwarded-Proto https\n"
        + "    }\n"
        + "}\n"
    )
    return {
        "domain": domain,
        "mode": mode,
        "public_origin": origin,
        "site_address": site_address,
        "bind_host": str(bind_ip),
        "https_port": str(https_port),
        "http_port": str(http_port),
        "edge_subnet": str(subnet),
        "edge_ip": edge_ip,
        "caddyfile": caddyfile,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", default="")
    parser.add_argument("--mode", default="")
    parser.add_argument("--bind-host", default="")
    parser.add_argument("--https-port", default="")
    parser.add_argument("--http-port", default="")
    parser.add_argument("--edge-subnet", default="")
    parser.add_argument("--output-dir", type=Path, default=Path(".mendicant-https"))
    args = parser.parse_args()

    try:
        domain_default = _default_local_ip()
        rendered = render(
            args.domain or domain_default,
            args.mode or "auto",
            args.bind_host or "0.0.0.0",
            args.https_port or "443",
            args.http_port or "80",
            args.edge_subnet or "192.168.250.0/24",
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    caddyfile = output / "Caddyfile"
    caddyfile.write_text(rendered["caddyfile"], encoding="utf-8")
    caddyfile.chmod(0o644)

    values = {
        "MENDICANT_PUBLIC_ORIGIN": rendered["public_origin"],
        "MENDICANT_HTTPS_BIND_HOST": rendered["bind_host"],
        "MENDICANT_HTTPS_PORT": rendered["https_port"],
        "MENDICANT_HTTP_PORT": rendered["http_port"],
        "MENDICANT_HTTPS_EDGE_SUBNET": rendered["edge_subnet"],
        "MENDICANT_CADDY_EDGE_IP": rendered["edge_ip"],
        "MENDICANT_CADDYFILE_PATH": str(caddyfile),
    }
    env_path = output / "https.env"
    env_path.write_text("".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items()), encoding="utf-8")
    env_path.chmod(0o600)

    summary = {k: v for k, v in rendered.items() if k != "caddyfile"}
    summary.update({"caddyfile_path": str(caddyfile), "env_path": str(env_path), "caddy_image": CADDY_IMAGE})
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
