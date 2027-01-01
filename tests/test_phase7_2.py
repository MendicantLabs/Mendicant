"""Phase 7.2 authorization-boundary acceptance tests (FR-7.13/7.14/7.20/7.21)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mendicant.agents.hitl import ApprovalGate, ToolRejected
from mendicant.agents.policy import PolicyCenter, PolicyRejection, StaleApproval, canonical_digest
from mendicant.agents.scope import EngagementScope, extract_targets
from mendicant.db.models import ToolApproval


def test_scope_cidr_domain_deny_and_url_parsing():
    scope = EngagementScope(
        allowed_networks=["10.10.0.0/16"],
        allowed_domains=["lab.example"],
        denied_targets=["10.10.9.0/24", "bad.lab.example"],
    )
    assert scope.allows("10.10.1.5")
    assert scope.allows("10.10.1.5:8443")
    assert scope.allows("https://sub.lab.example:443/path")
    assert scope.allows("SUB.LAB.EXAMPLE.")
    assert not scope.allows("10.10.9.3")
    assert not scope.allows("192.168.1.1")
    assert not scope.allows("evil.example")
    assert not scope.allows("10.10.0.0/8")  # broader than authorized CIDR
    assert scope.allows("10.10.4.0/24")
    assert scope.allows_all(["10.10.1.1", "https://lab.example/x"])
    assert not scope.allows_all(["10.10.1.1", "10.20.0.1"])
    assert scope.allows("bad.lab.example") is False  # explicit deny wins

    with pytest.raises(ValueError):
        EngagementScope(allowed_networks=["not-a-cidr"])


def test_scope_replace_is_atomic_and_shared_instance_stays_valid():
    scope = EngagementScope(allowed_networks=["127.0.0.0/8"])
    with pytest.raises(ValueError):
        scope.replace(allowed_networks=["bad-cidr"], allowed_domains=[], denied_targets=[])
    # Failed replace leaves prior rules intact.
    assert scope.allows("127.0.0.1")
    assert not scope.allows("10.0.0.1")

    scope.replace(allowed_networks=["192.168.50.0/24"], allowed_domains=[], denied_targets=[])
    assert scope.allows("192.168.50.7")
    assert not scope.allows("127.0.0.1")


def test_extract_targets_finds_host_keys_and_urls():
    args = {
        "host": "10.0.0.5",
        "command": "whoami",
        "targets": ["10.0.0.6", "https://example.org/a"],
        "url": "http://10.0.0.7:8080/",
    }
    targets = extract_targets(args)
    assert "10.0.0.5" in targets
    assert "10.0.0.6" in targets
    assert "http://10.0.0.7:8080/" in targets
    assert "whoami" not in targets


def test_policy_center_revision_stop_and_stale_approvals():
    policy = PolicyCenter(EngagementScope(allowed_networks=["127.0.0.0/8"]))
    original_scope = policy.scope
    assert policy.revision == 0
    policy.assert_executable(approval_revision=0)

    policy.replace_scope(EngagementScope(allowed_networks=["10.0.0.0/8"]))
    assert policy.scope is original_scope  # identity preserved for workers
    assert policy.scope.allows("10.1.2.3")
    assert policy.revision == 1
    with pytest.raises(StaleApproval):
        policy.assert_executable(approval_revision=0)
    policy.assert_executable(approval_revision=1)

    policy.emergency_stop(actor="op")
    policy.emergency_stop(actor="op")  # idempotent: no extra revision bump
    assert policy.revision == 2
    assert policy.stopped
    with pytest.raises(PolicyRejection):
        policy.assert_executable(approval_revision=None)

    policy.clear_stop()
    assert not policy.stopped
    assert policy.revision == 3
    policy.assert_executable(approval_revision=3)

    cfg = SimpleNamespace(name="fs", command="/bin/true", args=[], env={}, tools=[])
    policy.approve_mcp_config([cfg])
    assert policy.mcp_config_digest is not None
    assert policy.mcp_config_digest == canonical_digest(
        [{"name": "fs", "command": "/bin/true", "args": [], "env": {}, "tools": []}]
    )


@pytest.mark.asyncio
async def test_approval_gate_blocks_non_high_impact_and_operator_rejection(session_factory):
    policy = PolicyCenter(EngagementScope(allowed_networks=["127.0.0.0/8"]))

    async def reject_decider(_):
        return False

    gate = ApprovalGate(reject_decider, policy=policy)
    async with session_factory() as session:
        assert await gate.check(
            session, tool_name="read", category="read", args={"target": "127.0.0.1"}, intent_id=None
        ) is None
        with pytest.raises(ToolRejected):
            await gate.check(
                session,
                tool_name="exploit",
                category="exploit",
                args={"target": "127.0.0.1"},
                intent_id=None,
            )
        rows = (await session.execute(select(ToolApproval))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == "rejected"


@pytest.mark.asyncio
async def test_approval_gate_invalidates_when_policy_changes_during_review(session_factory):
    policy = PolicyCenter(EngagementScope(allowed_networks=["127.0.0.0/8"]))

    async def stop_during_review(_):
        policy.emergency_stop(actor="operator")
        return True  # operator clicked approve, but policy changed

    gate = ApprovalGate(stop_during_review, policy=policy)
    async with session_factory() as session:
        with pytest.raises(ToolRejected):
            await gate.check(
                session,
                tool_name="nuclei",
                category="exploit",
                args={"target": "127.0.0.1"},
                intent_id=None,
            )
        row = (await session.execute(select(ToolApproval))).scalars().one()
        assert row.status == "rejected"
        assert "invalidation_reason" in row.metadata_json
        assert row.args_sha256 == canonical_digest({"target": "127.0.0.1"})
