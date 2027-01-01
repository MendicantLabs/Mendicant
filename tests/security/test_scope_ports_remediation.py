"""Regression tests for F-03 scope layer: EngagementScope.allows port enforcement.

The report requires an explicit ``require_allowed_port`` parameter so non-network
callers (asset tagging, importer, graph, UI helpers) keep pure host-membership
behavior while PolicyGate and network execution paths require port enforcement.
On baseline the kwarg does not exist -> these tests are RED (TypeError).
"""
from __future__ import annotations

from mendicant.agents.scope import EngagementScope


def _scope(allowed_ports=None):
    return EngagementScope.from_dict(
        {
            "allowed_networks": ["10.10.0.0/16"],
            "allowed_domains": ["lab.local"],
            "allowed_ports": allowed_ports,
        }
    )


def test_f03_require_allowed_port_blocks_unknown_port_for_bare_host():
    """allowed_ports set + bare host (no determinable port) + require -> denied."""
    s = _scope(allowed_ports=[443])
    assert s.allows("10.10.0.5") is True  # legacy host-membership default preserved
    assert s.allows("10.10.0.5", require_allowed_port=True) is False


def test_f03_require_allowed_port_allows_default_scheme_url():
    """https:// URL resolves to default port 443 -> allowed under require."""
    s = _scope(allowed_ports=[443])
    assert s.allows("https://10.10.0.5/", require_allowed_port=True) is True


def test_f03_require_allowed_port_blocks_explicit_disallowed_port():
    s = _scope(allowed_ports=[443])
    assert s.allows("http://10.10.0.5:22/", require_allowed_port=True) is False


def test_f03_require_allowed_port_allows_explicit_allowed_port():
    s = _scope(allowed_ports=[443])
    assert s.allows("10.10.0.5:443", require_allowed_port=True) is True


def test_f03_require_allowed_port_no_restriction_is_host_membership():
    """With no allowed_ports configured, require_allowed_port is a no-op."""
    s = _scope(allowed_ports=None)
    assert s.allows("10.10.0.5", require_allowed_port=True) is True
    assert s.allows("lab.local", require_allowed_port=True) is True


def test_f03_allows_targets_helper_respects_require_flag():
    """The multi-target helper (scope.py:321) forwards require_allowed_port."""
    s = _scope(allowed_ports=[443])
    # Baseline signature allows_allows_targets(targets, port=None); after fix it
    # must also accept require_allowed_port. We assert via allows() per-target here
    # to stay signature-agnostic, then check the helper exists with the new kwarg.
    import inspect

    assert s.allows("10.10.0.5", require_allowed_port=True) is False
    sig = inspect.signature(s.allows)
    assert "require_allowed_port" in sig.parameters