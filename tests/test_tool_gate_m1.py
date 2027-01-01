from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mendicant.db.models import ActivityEvent, Engagement, Intent, ToolExecution, WorkerStep
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.llm.types import ToolInvocation
from mendicant.tools.gate import ToolGate
from mendicant.tools.runtime import RealToolRuntime


def _ctx(engagement_id, intent_id=None, scope=None):
    return SimpleNamespace(
        engagement_id=engagement_id,
        intent_id=intent_id,
        scope=scope or SimpleNamespace(allows=lambda t: True),
        mode="guided",
        always_ask_categories=[],
        revision=1,
        emergency_stop=False,
        block_unreviewed_skills=False,
    )


def _decision(**kw):
    base = dict(allowed=True, requires_approval=False, reason="ok", safety_class="active_recon", category="shell", targets=[], blocked_by_scope=False, status="allowed")
    base.update(kw)
    return SimpleNamespace(**base)


class FakePolicy:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.calls = []

    async def evaluate(self, **kwargs):
        self.calls.append(kwargs)
        return self.decisions.pop(0) if self.decisions else _decision()


class FakeApprovals:
    def __init__(self, final_args=None, exc=None):
        self.final_args = final_args or {"command": "echo APPROVED_EDIT"}
        self.exc = exc
        self.requested = []

    async def request_approval(self, **kwargs):
        self.requested.append(kwargs)
        return SimpleNamespace(id="appr-test-1")

    async def wait_for_decision(self, approval_id, cancel_event=None):
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(id=approval_id, args=self.final_args, policy_revision=1, status="approved")

    async def reject(self, approval_id, **kwargs):
        return None


async def _seed_task_intent(sf, eid="tg-e1", iid="tg-i1"):
    async def _w(s):
        s.add(Engagement(id=eid, name="gate-task", objective="obj", rules_of_engagement="ro", status="running"))
        s.add(Intent(id=iid, engagement_id=eid, instruction="do work", status="running"))
    await run_write_tx(sf, _w)
    return eid, iid


@pytest.mark.asyncio
async def test_tool_gate_hard_block_and_quarantine(session_factory, monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    eid, iid = await _seed_task_intent(session_factory)
    policy = FakePolicy([_decision(allowed=False, blocked_by_scope=True, reason="out_of_scope", status="blocked")])
    rt = RealToolRuntime(session_factory, allow_local_executor=True)
    gate = ToolGate(session_factory, runtime=rt, policy_gate=policy)
    res = await gate.invoke(ToolInvocation(id="1", name="bash", arguments={"command": f"touch {session_factory and '/tmp/SHOULD_NOT_EXIST_TG'}"}), context=_ctx(eid, iid))
    import os

    assert res.is_error and "out_of_scope" in res.content
    assert not os.path.exists("/tmp/SHOULD_NOT_EXIST_TG")
    rows = await run_read_tx(session_factory, lambda s: _all_te(s))
    assert len(rows) == 1 and rows[0].exit_status == "blocked" and rows[0].blocked_by_scope is True

    # Quarantine check blocks before policy
    from mendicant.db.models import SkillGovernance

    async def _q(s):
        s.add(SkillGovernance(id="sg1", name="bash", trust="quarantined", permissions=[]))
    await run_write_tx(session_factory, _q)
    policy2 = FakePolicy([])
    gate2 = ToolGate(session_factory, runtime=rt, policy_gate=policy2)
    r2 = await gate2.invoke(ToolInvocation(id="2", name="bash", arguments={"command": "echo hi"}), context=_ctx(eid, iid))
    assert r2.is_error and "quarantined" in r2.content.lower()
    assert policy2.calls == []


async def _all_te(s):
    return list((await s.execute(select(ToolExecution))).scalars())


@pytest.mark.asyncio
async def test_tool_gate_approval_edited_args_recheck_and_persistence(session_factory, monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(__import__("tempfile").mkdtemp()))
    eid, iid = await _seed_task_intent(session_factory, "tg-e2", "tg-i2")
    policy = FakePolicy([_decision(requires_approval=True, status="approval_required"), _decision(allowed=True)])
    appr = FakeApprovals(final_args={"command": "printf 'edited-ran'"})
    rt = RealToolRuntime(session_factory, allow_local_executor=True)
    gate = ToolGate(session_factory, runtime=rt, policy_gate=policy, approval_service=appr)
    cb_events = []
    res = await gate.invoke(
        ToolInvocation(id="3", name="bash", arguments={"command": "echo ORIGINAL"}),
        context=_ctx(eid, iid),
        worker_id="worker-1",
        event_callback=lambda ev: cb_events.append(ev),
    )
    assert not res.is_error, res.content
    assert "edited-ran" in res.content and "ORIGINAL" not in res.content
    assert policy.calls[1]["args"] == {"command": "printf 'edited-ran'"}
    assert res.artifact_id and res.metadata["tool_execution_id"]
    assert [e["type"] for e in cb_events] == ["approval_requested", "approval_resolved"]

    async def _check(s):
        steps = list((await s.execute(select(WorkerStep).where(WorkerStep.intent_id == iid).order_by(WorkerStep.step_index))).scalars())
        evs = list((await s.execute(select(ActivityEvent).where(ActivityEvent.kind == "tool.finished"))).scalars())
        te = await s.get(ToolExecution, res.metadata["tool_execution_id"])
        return steps, evs, te

    steps, evs, te = await run_read_tx(session_factory, _check)
    assert [s.kind for s in steps] == ["tool_call", "tool_result"]
    assert all(s.worker_id == "worker-1" for s in steps)
    assert te.exit_status == "success"
    assert len(evs) == 1


@pytest.mark.asyncio
async def test_tool_gate_approval_rejected(session_factory):
    from mendicant.agents.hitl import ToolRejected

    eid, iid = await _seed_task_intent(session_factory, "tg-e3", "tg-i3")
    policy = FakePolicy([_decision(requires_approval=True, status="approval_required")])
    appr = FakeApprovals(exc=ToolRejected("bash", "appr-test-1"))
    rt = RealToolRuntime(session_factory, allow_local_executor=True)
    gate = ToolGate(session_factory, runtime=rt, policy_gate=policy, approval_service=appr)
    res = await gate.invoke(ToolInvocation(id="4", name="bash", arguments={"command": "id"}), context=_ctx(eid, iid))
    assert res.is_error and res.metadata.get("approval_rejected") is True
    assert res.metadata["exit_status"] == "rejected"
    assert res.metadata["diagnostics"]["reason"]

    async def _check_rejection(session):
        return await session.get(ToolExecution, res.metadata["tool_execution_id"])

    rejection = await run_read_tx(session_factory, _check_rejection)
    assert rejection.exit_status == "rejected" and rejection.exit_code is None
    assert rejection.diagnostics_json == res.metadata["diagnostics"]
