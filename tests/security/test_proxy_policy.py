"""H-02 regression tests: proxy upstream ACL internal/reserved hardening.

Covers the two H-02 fixes from the security review report:
- ProxyUpstreamACL._check_ip blocks well-known sensitive service ports on
  internal/reserved address classes (loopback escape hatch, control nets,
  link-local, metadata, multicast, unspecified) -- including via the DNS
  resolution path (rebinding a scoped domain to loopback).
- In-scope assessment targets on public/RFC1918 networks are NOT over-blocked
  (blocking SSH/SMB on a real target would break legitimate assessments).
- service._ingest_subnet_cidr degrades gracefully (never raises) so the
  control_nets seeding in main_async cannot break proxy startup.
"""
from __future__ import annotations

import pytest

from mendicant.proxy.policy import SENSITIVE_INTERNAL_PORTS, ProxyUpstreamACL, ScopeRules
from mendicant.proxy.service import _ingest_subnet_cidr


def _acl(
    control_cidrs=None,
    resolver=None,
    allowed_networks=None,
    allowed_domains=None,
    resolve_dns=True,
):
    scope = ScopeRules(
        allowed_networks=list(allowed_networks or []),
        allowed_domains=list(allowed_domains or []),
    )
    return ProxyUpstreamACL(
        scope,
        control_cidrs=list(control_cidrs or []),
        resolver=resolver,
        resolve_dns=resolve_dns,
    )


# ------------------------------------------------------- _check_ip (the ask)
def test_h02_loopback_sensitive_port_denied():
    """The loopback escape hatch must not reach sensitive ports."""
    acl = _acl(allowed_networks=["127.0.0.0/8"])
    dec = acl._check_ip("127.0.0.1", 53, literal_host="127.0.0.1")
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "sensitive_internal_port"


@pytest.mark.parametrize("port", sorted(SENSITIVE_INTERNAL_PORTS))
def test_h02_every_sensitive_port_denied_on_loopback(port):
    acl = _acl(allowed_networks=["127.0.0.0/8"])
    dec = acl._check_ip("127.0.0.1", port, literal_host="127.0.0.1")
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "sensitive_internal_port"


def test_h02_loopback_non_sensitive_in_scope_still_allowed():
    """Control: the loopback escape hatch still works for ordinary ports."""
    acl = _acl(allowed_networks=["127.0.0.0/8"])
    assert acl._check_ip("127.0.0.1", 8080, literal_host="127.0.0.1") is None


def test_h02_metadata_denied_before_sensitive_check():
    """Metadata IPs keep their specific deny code (checked first)."""
    acl = _acl()
    dec = acl._check_ip("169.254.169.254", 53)
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "metadata_forbidden"


def test_h02_control_net_denied_for_all_ports():
    acl = _acl(control_cidrs=["10.99.0.0/16"])
    for port in (53, 80, 6667):
        dec = acl._check_ip("10.99.0.5", port)
        assert dec is not None
        assert dec.allowed is False
        assert dec.code == "control_net_forbidden"


def test_h02_link_local_denied():
    acl = _acl()
    dec = acl._check_ip("169.254.1.1", 80)
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "link_local_forbidden"


def test_h02_in_scope_public_target_sensitive_port_not_blocked():
    """Control: real assessment targets are NOT over-blocked on sensitive ports."""
    acl = _acl(allowed_networks=["203.0.113.0/24"])
    # _check_ip allows; scope.allows_ip is enforced separately in check().
    assert acl._check_ip("203.0.113.5", 445) is None
    assert acl._check_ip("203.0.113.5", 22) is None


# --------------------------------------------------- check() / DNS path
def test_h02_check_literal_loopback_sensitive_denied():
    acl = _acl(allowed_networks=["127.0.0.0/8"])
    dec = acl.check("127.0.0.1", 6667)
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "sensitive_internal_port"


def test_h02_dns_rebinding_to_loopback_sensitive_denied():
    """A scoped domain resolving to loopback on a sensitive port is denied."""
    acl = _acl(
        allowed_domains=["pivot.example.com"],
        resolver=lambda host, port: ["127.0.0.1"],
        resolve_dns=True,
    )
    dec = acl.check("pivot.example.com", 53)
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "sensitive_internal_port"


def test_h02_dns_to_loopback_ordinary_port_denied():
    """Control: the DNS path never smuggles loopback (literal_host is None)."""
    acl = _acl(
        allowed_domains=["pivot.example.com"],
        allowed_networks=["127.0.0.0/8"],
        resolver=lambda host, port: ["127.0.0.1"],
        resolve_dns=True,
    )
    dec = acl.check("pivot.example.com", 8080)
    assert dec is not None
    assert dec.allowed is False
    assert dec.code == "loopback_forbidden"


def test_h02_dns_to_in_scope_target_sensitive_port_allowed():
    """Control: a scoped domain resolving to an in-scope target is NOT over-blocked."""
    acl = _acl(
        allowed_domains=["pivot.example.com"],
        allowed_networks=["203.0.113.0/24"],
        resolver=lambda host, port: ["203.0.113.5"],
        resolve_dns=True,
    )
    dec = acl.check("pivot.example.com", 445)
    assert dec is not None
    assert dec.allowed is True


# ------------------------------------------------- ingest subnet helper
def test_h02_ingest_subnet_helper_degrades_gracefully():
    """_ingest_subnet_cidr must never raise; undeterminable inputs return None."""
    assert _ingest_subnet_cidr("not-an-ip") is None
    assert _ingest_subnet_cidr("") is None
    assert _ingest_subnet_cidr("::1") is None  # non-IPv4
    assert _ingest_subnet_cidr("240.0.0.1") is None  # matches no local interface