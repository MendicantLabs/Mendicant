"""Proxy upstream ACL tests: loopback literal scope rules and internal denials.

Loopback targets are permitted only when an explicit literal IP is in scope,
never on reserved proxy control ports (8791/8792) or extra operator-configured
loopback deny ports, and never via DNS resolution to loopback. Metadata,
link-local, control-net, and multicast/unspecified denials apply on all ports.
"""
from __future__ import annotations

import pytest

from mendicant.proxy.policy import ProxyUpstreamACL, ScopeRules
from mendicant.proxy.service import _ingest_subnet_cidr, parse_extra_loopback_deny_ports


def _acl(
    control_cidrs=None,
    resolver=None,
    allowed_networks=None,
    allowed_domains=None,
    resolve_dns=True,
    extra_loopback_deny_ports=None,
    allowed_ports=None,
):
    scope = ScopeRules(
        allowed_networks=list(allowed_networks or []),
        allowed_domains=list(allowed_domains or []),
        allowed_ports=allowed_ports,
    )
    return ProxyUpstreamACL(
        scope,
        control_cidrs=list(control_cidrs or []),
        resolver=resolver,
        resolve_dns=resolve_dns,
        extra_loopback_deny_ports=extra_loopback_deny_ports,
    )


def test_loopback_literal_in_scope_allows_lab_service_ports():
    acl = _acl(allowed_networks=["127.0.0.1/32"])
    for port in (22, 53, 445, 3389, 6667):
        assert acl.check("127.0.0.1", port).allowed is True


def test_loopback_literal_respects_scope_allowed_ports():
    acl = _acl(allowed_networks=["127.0.0.1/32"], allowed_ports=[445])
    assert acl.check("127.0.0.1", 445).allowed is True
    dec = acl.check("127.0.0.1", 22)
    assert dec.allowed is False
    assert dec.code == "loopback_forbidden"


def test_loopback_literal_denied_by_default_when_not_in_scope():
    acl = _acl(allowed_networks=["10.10.0.0/16"])
    dec = acl.check("127.0.0.1", 445)
    assert dec.allowed is False
    assert dec.code == "loopback_forbidden"


@pytest.mark.parametrize("port", [8791, 8792])
def test_loopback_reserved_control_ports_always_denied(port):
    acl = _acl(allowed_networks=["127.0.0.0/8"])
    dec = acl.check("127.0.0.1", port)
    assert dec.allowed is False
    assert dec.code == "loopback_forbidden"


def test_loopback_extra_deny_ports_block_and_preserve_reserved():
    acl = _acl(allowed_networks=["127.0.0.0/8"], extra_loopback_deny_ports={4444, 8791})
    for port in (4444, 8791, 8792):
        dec = acl.check("127.0.0.1", port)
        assert dec.allowed is False
        assert dec.code == "loopback_forbidden"
    assert acl.check("127.0.0.1", 445).allowed is True


def test_parse_extra_loopback_deny_ports_validation():
    assert parse_extra_loopback_deny_ports("") == set()
    assert parse_extra_loopback_deny_ports(None) == set()
    assert parse_extra_loopback_deny_ports(" 4444, 3389 ,,22") == {4444, 3389, 22}
    for bad in ("0", "65536", "-1", "abc", "80.5"):
        with pytest.raises(ValueError):
            parse_extra_loopback_deny_ports(bad)


def test_loopback_not_allowed_via_unspecified_or_multicast():
    acl = _acl(allowed_networks=["0.0.0.0/1", "128.0.0.0/1"])
    for ip in ("0.0.0.0", "224.0.0.1"):
        assert acl._check_ip(ip, 445).allowed is False


def test_metadata_denied_on_all_ports():
    acl = _acl()
    for port in (22, 53, 80, 445):
        dec = acl._check_ip("169.254.169.254", port)
        assert dec is not None and not dec.allowed and dec.code == "metadata_forbidden"


def test_control_net_denied_for_all_ports():
    acl = _acl(control_cidrs=["10.99.0.0/16"])
    for port in (22, 53, 80, 445, 6667, 8791):
        dec = acl._check_ip("10.99.0.5", port)
        assert dec is not None and not dec.allowed and dec.code == "control_net_forbidden"


def test_link_local_denied():
    acl = _acl()
    dec = acl._check_ip("169.254.1.1", 80)
    assert dec is not None and not dec.allowed and dec.code == "link_local_forbidden"


def test_in_scope_public_target_sensitive_ports_allowed():
    acl = _acl(allowed_networks=["203.0.113.0/24"])
    assert acl._check_ip("203.0.113.5", 445) is None
    assert acl._check_ip("203.0.113.5", 22) is None


def test_dns_rebinding_to_loopback_denied_on_all_ports():
    for port in (53, 80, 445):
        acl = _acl(
            allowed_domains=["pivot.example.com"],
            resolver=lambda host, port: ["127.0.0.1"],
            resolve_dns=True,
        )
        dec = acl.check("pivot.example.com", port)
        assert dec is not None and not dec.allowed and dec.code == "loopback_forbidden"


def test_dns_to_loopback_with_loopback_in_scope_still_denied():
    acl = _acl(
        allowed_domains=["pivot.example.com"],
        allowed_networks=["127.0.0.0/8"],
        resolver=lambda host, port: ["127.0.0.1"],
        resolve_dns=True,
    )
    dec = acl.check("pivot.example.com", 445)
    assert dec is not None and not dec.allowed and dec.code == "loopback_forbidden"


def test_dns_to_in_scope_target_ports_allowed():
    acl = _acl(
        allowed_domains=["pivot.example.com"],
        allowed_networks=["203.0.113.0/24"],
        resolver=lambda host, port: ["203.0.113.5"],
        resolve_dns=True,
    )
    assert acl.check("pivot.example.com", 445).allowed is True


def test_ingest_subnet_helper_degrades_gracefully():
    assert _ingest_subnet_cidr("not-an-ip") is None
    assert _ingest_subnet_cidr("") is None
    assert _ingest_subnet_cidr("::1") is None
    assert _ingest_subnet_cidr("240.0.0.1") is None
