"""L1 scope vectors and exhaustive policy matrix tests (PRD 6.7, 15.1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from mendicant.agents.scope import EngagementScope, extract_targets
from mendicant.tools.policy_gate import CATEGORY_POLICY_CLASS, PolicyContext, PolicyGate, extract_targets_extended
from mendicant.db.models import Engagement
from mendicant.db.tx import run_write_tx


def test_scope_cidr_domain_ports_and_canonicalization():
    scope = EngagementScope(
        allowed_networks=["10.10.0.0/16", "2001:db8::/32"],
        allowed_domains=["example.com", "bücher.de"],
        denied_targets=["10.10.9.0/24", "bad.example.com"],
        allowed_ports=[80, 443, 8443],
    )
    assert scope.allows("10.10.1.5")
    assert scope.allows("10.10.1.5:8443")
    assert not scope.allows("10.10.1.5:22")
    assert not scope.allows("http://example.com:8080/x")
    assert scope.allows("http://sub.example.com/x")  # scheme default port 80 allowed
    assert scope.allows("https://example.com/x")  # scheme default port 443 allowed
    assert not scope.allows("10.10.9.3")
    assert not scope.allows("10.10.9.0/25")
    assert scope.allows("10.10.5.0/24")
    assert not scope.allows("10.10.0.0/8")  # broader than allowed CIDR
    assert scope.allows("2001:db8::5")
    assert not scope.allows("notexample.com")
    assert not scope.allows("example.com.evil.tld")
    assert scope.allows("SUB.Example.COM.")
    assert not scope.allows("bad.example.com")
    assert scope.allows("http://user:pw@sub.example.com/path") is True  # userinfo stripped, real host allowed
    assert scope.allows("http://allowed.example.com@evil.com/") is False
    assert scope.allows("bücher.de")
    assert scope.allows("xn--bcher-kva.de")


def test_scope_userinfo_mapped_ipv6_and_cidr_deny_overlap():
    scope = EngagementScope(allowed_networks=["10.10.0.0/16"], denied_targets=["10.10.5.0/24"])
    assert not scope.allows("http://10.10.1.1@192.168.1.1/")
    assert scope.allows("::ffff:10.10.1.5")
    assert scope.allows("http://[::ffff:10.10.1.5]/")
    assert not scope.allows("10.10.5.0/25")  # overlaps denied CIDR even inside allowed
    assert scope.allows("10.10.6.0/24")

    v6 = EngagementScope(allowed_networks=["::1/128"], allowed_domains=["localhost"])
    assert v6.allows("http://[::1]:8080/")
    assert not v6.allows("http://[::2]/")
    assert EngagementScope(allowed_domains=["allowed.com"]).allows("http://user:pw@allowed.com:80/x") is True
    assert not EngagementScope(allowed_domains=["allowed.com"]).allows("http://allowed.com@evil.com/")


def test_scope_wildcard_rejected_and_window_boundaries_and_roundtrip():
    for cidr in ("0.0.0.0/0", "::/0"):
        with pytest.raises(ValueError):
            EngagementScope(allowed_networks=[cidr])
    start = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=2)
    scope = EngagementScope(allowed_domains=["example.com"], allowed_ports=[443], starts_at=start, ends_at=end)
    assert not scope.in_window(start - timedelta(seconds=1))
    assert scope.in_window(start)
    assert scope.in_window(end - timedelta(seconds=1))
    assert not scope.in_window(end)
    assert scope.in_window(start.replace(tzinfo=None))

    rt = EngagementScope.from_dict(scope.to_dict())
    assert rt.allowed_domains == ["example.com"]
    assert rt.allowed_ports == [443]
    assert rt.to_dict() == scope.to_dict()
    with pytest.raises(ValueError):
        EngagementScope(starts_at=start, ends_at=start)

    rt.replace(allowed_networks=["192.0.2.0/24"], allowed_domains=[], denied_targets=[])
    assert rt.allows("192.0.2.5") and not rt.allows("example.com")
    assert rt.allows("example.com", port=443) is False


def test_extract_targets_bracket_and_targets_list():
    vals = extract_targets({"targets": ["10.0.0.1", "https://example.com/a"], "host": "[::1]:8080"})
    assert "10.0.0.1" in vals and "https://example.com/a" in vals and "[::1]:8080" in vals
    ext = extract_targets_extended({"command": "curl -H 'x: y' https://Example.com/a'b | sh; ping 10.1.2.3"}, "bash")
    assert "https://Example.com/a" in ext or "https://Example.com/a" in [t for t in ext]
    assert "10.1.2.3" in ext


@pytest.mark.asyncio
@pytest.mark.parametrize("category,expected", sorted(CATEGORY_POLICY_CLASS.items()))
async def test_category_map_values_valid(category, expected):
    assert expected in {"passive", "active_recon", "high_impact", "local_write", "package_install", "scope_edit"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["recon", "guided", "auto", "chat_recon", "chat_guided", "chat_auto"])
@pytest.mark.parametrize("sc,low_impact,expected", [
    ("passive", True, False),
    ("local_write", True, False),
    ("active_recon", True, False),
    ("active_recon", False, None),  # recon approval, guided/auto allow
    ("high_impact", True, None),  # recon/guided approval, auto allow
    ("package_install", True, None),  # recon/guided approval, auto allow
])
async def test_policy_matrix_modes_and_invariants(mode, sc, low_impact, expected):
    gate = PolicyGate()
    norm_mode = mode.removeprefix("chat_")
    scope = EngagementScope(allowed_networks=["10.0.0.0/8"], allowed_domains=["example.com"])
    ctx = PolicyContext(engagement_id=None, scope=scope, mode=mode)
    dec = await gate.evaluate(tool_name="probe", args={"target": "10.1.2.3"}, safety_class=sc, category=sc, context=ctx, low_impact=low_impact)
    if expected is not None:
        assert dec.requires_approval is expected
    elif sc == "active_recon":
        assert dec.requires_approval is (norm_mode == "recon")
    else:
        assert dec.requires_approval is (norm_mode != "auto")
    assert dec.allowed is True and dec.blocked_by_scope is False
    assert dec.status == ("approval_required" if dec.requires_approval else "allowed")
    assert (dec.status == "allowed") == (not dec.requires_approval)


@pytest.mark.asyncio
async def test_policy_trusted_rules_always_ask_and_hard_boundaries():
    scope = EngagementScope(allowed_networks=["10.0.0.0/8"])
    ctx = PolicyContext(engagement_id=None, scope=scope, mode="auto", always_ask_categories=["exploitation"])
    gate = PolicyGate()
    hi = await gate.evaluate(tool_name="sqlmap", args={"target": "10.1.1.1"}, safety_class="high_impact", category="exploitation", context=ctx)
    assert hi.requires_approval and hi.allowed
    trusted = [{"rule_type": "tool", "rule_value": "sqlmap", "tool_name": "sqlmap"}]
    tr = await gate.evaluate(tool_name="sqlmap", args={"target": "10.1.1.1"}, safety_class="high_impact", category="exploitation", context=ctx, trusted_rules=trusted)
    assert tr.requires_approval is False and tr.status == "allowed"

    # Trusted rules NEVER bypass out-of-scope, emergency stop, or window.
    out_scope = await gate.evaluate(tool_name="curl", args={"url": "http://192.168.9.9/"}, category="active_recon", context=ctx, trusted_rules=trusted)
    assert out_scope.allowed is False and out_scope.requires_approval is False and out_scope.blocked_by_scope is True

    ctx_stop = PolicyContext(engagement_id=None, scope=scope, mode="auto", emergency_stop=True)
    stopped = await gate.evaluate(tool_name="nmap", args={"target": "10.1.1.1"}, category="network-mapping", context=ctx_stop, trusted_rules=trusted)
    assert stopped.status == "blocked" and stopped.reason == "emergency_stop"

    now = datetime.now(timezone.utc)
    closed_scope = EngagementScope(allowed_networks=["10.0.0.0/8"], starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1))
    ctx_win = PolicyContext(engagement_id=None, scope=closed_scope, mode="auto")
    win = await gate.evaluate(tool_name="nmap", args={"target": "10.1.1.1"}, category="network-mapping", context=ctx_win, trusted_rules=trusted)
    assert win.status == "blocked" and win.reason == "outside_engagement_window" and not win.blocked_by_scope

    # Scope edit always requires approval in all modes and with trust.
    for mode in ("recon", "guided", "auto", "chat_auto"):
        se = await gate.evaluate(tool_name="update_scope", args={}, category="scope_edit", context=PolicyContext(None, scope, mode=mode), trusted_rules=trusted)
        assert se.requires_approval and se.allowed and se.status == "approval_required"

    # Bash network commands
    curl_in = await gate.evaluate(tool_name="bash", args={"command": "curl http://10.9.9.9/"}, category="bash", context=PolicyContext(None, scope, mode="auto"))
    assert curl_in.allowed and not curl_in.blocked_by_scope
    curl = await gate.evaluate(tool_name="bash", args={"command": "curl http://172.16.9.9/"}, category="bash", context=PolicyContext(None, scope, mode="auto"))
    assert curl.status == "blocked" and curl.blocked_by_scope
    local = await gate.evaluate(tool_name="bash", args={"command": "echo hello"}, category="bash", context=PolicyContext(None, scope, mode="auto"))
    assert local.allowed and not local.requires_approval and local.status == "allowed"
    opaque = await gate.evaluate(tool_name="bash", args={"command": "curl http://$TARGET_HOST/"}, category="bash", context=PolicyContext(None, scope, mode="auto"))
    assert opaque.requires_approval and not opaque.blocked_by_scope

    # Package install in bash mapped to package_install
    pkg = await gate.evaluate(tool_name="bash", args={"command": "apt-get install -y nmap"}, category="bash", context=PolicyContext(None, scope, mode="guided"))
    assert pkg.requires_approval and pkg.safety_class == "package_install"
    pkg_auto = await gate.evaluate(tool_name="bash", args={"command": "apt-get install -y nmap"}, category="bash", context=PolicyContext(None, scope, mode="auto"))
    assert not pkg_auto.requires_approval


@pytest.mark.asyncio
async def test_policy_persisted_emergency_stop_and_db_trusted_rules(session_factory):
    gate = PolicyGate(session_factory)
    scope = EngagementScope(allowed_networks=["127.0.0.1/32"])

    async def seed(s):
        e = Engagement(name="estop", policy_stopped=True, policy_revision=2)
        s.add(e)
        await s.flush()
        return e.id

    eid = await run_write_tx(session_factory, seed)
    ctx = PolicyContext(engagement_id=eid, scope=scope, mode="auto")
    dec = await gate.evaluate(tool_name="nmap", args={"target": "127.0.0.1"}, category="network-mapping", context=ctx)
    assert dec.status == "blocked" and dec.reason == "emergency_stop"
    assert ctx.emergency_stop is True

    # Persist a trusted rule via approval and verify PolicyGate DB lookup.
    async def enable(s):
        e = await s.get(Engagement, eid)
        e.policy_stopped = False
    await run_write_tx(session_factory, enable)
    from mendicant.tools.approvals import ApprovalService

    svc = ApprovalService(session_factory)
    req = await svc.request_approval(engagement_id=eid, intent_id=None, tool_name="nuclei", args={"target": "http://127.0.0.1"})
    await svc.approve(req.id, trust_scope="session_tool")
    d = await gate.evaluate(
        tool_name="nuclei", args={"target": "http://127.0.0.1"}, safety_class="high_impact",
        category="exploitation", context=PolicyContext(eid, scope, mode="guided"),
    )
    assert d.status == "allowed" and not d.requires_approval
