"""H-01 regression tests: outbound HTTP hardening (SSRF / metadata / proxy env).

Covers the two concrete H-01 fixes from the security review report:
- validate_outbound_url blocks cloud-metadata hostnames (metadata.google.internal,
  metadata.goog) at the hostname level, even with resolve_dns=False.
- The assessment HTTP tool's client (_exec_http_local) is constructed with
  trust_env=False so ambient proxy/CA environment variables cannot redirect or
  intercept its traffic.

The report's third H-01 bullet (cross-check resolved IPs of allowed hostnames
against allow_networks) is deferred with rationale in Remediation-Notes/WORKLOG.md:
the existing resolve_dns=True path already blocks metadata/link-local resolved
IPs, and enabling scope-aware DNS on every hop risks breaking offline/unit-test
contexts and adds latency -- it needs a deliberate design, not a silent flip.
"""
from __future__ import annotations

import inspect

import pytest

from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url


@pytest.mark.parametrize(
    "url",
    [
        "http://metadata.google.internal/computeMetadata/v1/",
        "https://metadata.google.internal/",
        "http://metadata.goog/",
        "http://METADATA.GOOGLE.INTERNAL/",  # case-insensitive
        "http://metadata.google.internal./",  # trailing-dot variant
    ],
)
def test_h01_metadata_hostnames_blocked(url):
    """Cloud-metadata hostnames are blocked regardless of DNS resolution."""
    with pytest.raises(UnsafeURLError):
        validate_outbound_url(url, allow_private=True, allow_loopback=True, resolve_dns=False)


def test_h01_metadata_ip_still_blocked():
    """Control: the link-local metadata IP remains blocked (existing behaviour)."""
    with pytest.raises(UnsafeURLError):
        validate_outbound_url("http://169.254.169.254/latest/meta-data/")


@pytest.mark.parametrize(
    "url",
    [
        "http://10.10.0.5/",
        "https://lab.local/x",
        "http://127.0.0.1:8080/",  # loopback allowed by default (local inference)
        "http://192.168.1.5/",  # RFC1918 allowed by default
    ],
)
def test_h01_normal_targets_still_pass(url):
    """Control: ordinary assessment targets must not be over-blocked."""
    normalized = validate_outbound_url(url, allow_private=True, allow_loopback=True, resolve_dns=False)
    assert normalized.startswith(("http://", "https://"))


def test_h01_http_tool_client_disables_trust_env():
    """_exec_http_local must build its client with trust_env=False.

    Static regression guard: the client construction is the security boundary
    against HTTP_PROXY/ALL_PROXY/SSL_CERT_* env leakage. A functional test
    would require a live proxy; this pins the wiring so a refactor cannot
    silently re-enable ambient proxy trust.
    """
    from mendicant.tools.runtime import RealToolRuntime

    src = inspect.getsource(RealToolRuntime._exec_http_local)
    assert "trust_env=False" in src, (
        "_exec_http_local httpx.AsyncClient must keep trust_env=False (H-01)"
    )