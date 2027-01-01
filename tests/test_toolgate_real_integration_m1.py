"""Real cross-track ToolGate + PolicyGate + ApprovalService + runtime integration tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import func, select

from mendicant.agents.scope import EngagementScope
from mendicant.db.base import make_engine, session_factory as msf
from mendicant.db.models import (
    ActivityEvent,
    CustomTool,
    Engagement,
    Intent,
    ToolApproval,
    ToolExecution,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.llm.types import ToolInvocation
from mendicant.tools.approvals import get_approval_service
from mendicant.tools.gate import ToolGate
from mendicant.tools.policy_gate import PolicyContext
from mendicant.tools.runtime import RealToolRuntime
from tests.lab.vuln_lab import LAB_FLAG, VulnerableLab
from tests.m1_auth_helpers import fresh_migrated_db


async def _seed_task_and_tool(sf) -> tuple[str, str]:
    async def _tx(s):
        t = Engagement(
            name="ToolGate integration task",
            objective="poc",
            status="running",
            mode="auto",
            scope_json={"allowed_networks": ["127.0.0.1/32"]},
            policy_revision=1,
            concurrency=2,
        )
        s.add(t)
        await s.flush()
        it = Intent(engagement_id=t.id, instruction="run poc", status="running", attempts=1, priority=5)
        s.add(it)
        ct = CustomTool(
            name="idor_poc_runner_ti",
            description="Authorized lab IDOR PoC fetcher",
            category="exploit",
            executable="python3",
            argv_template=[
                "-c",
                "import sys,urllib.request; sys.stdout.write(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())",
                "{url}",
            ],
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            timeout_s=20,
            enabled=True,
        )
        s.add_all([it, ct])
        await s.flush()
        return t.id, it.id

    return await run_write_tx(sf, _tx)


@pytest.mark.asyncio
async def test_toolgate_real_approval_edited_args_bound_and_never_preexecutes(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "tg.db")
    engine = make_engine(url)
    sf = msf(engine)
    with VulnerableLab() as lab:
        task_id, intent_id = await _seed_task_and_tool(sf)
        runtime = RealToolRuntime(sf, allow_local_executor=True)
        custom_def = await runtime.get_tool_def("custom__idor_poc_runner_ti")
        assert custom_def is not None
        assert custom_def.safety_class == "high_impact" and custom_def.category == "exploit"

        gate = ToolGate(sf, runtime=runtime)
        svc = get_approval_service(sf)
        ctx = PolicyContext(
            engagement_id=task_id,
            scope=EngagementScope(allowed_networks=["127.0.0.1/32"]),
            mode="auto",
            always_ask_categories=["exploit"],
            revision=1,
            intent_id=intent_id,
        )
        inv = ToolInvocation(id="call-poc-1", name="custom__idor_poc_runner_ti", arguments={"url": f"{lab.base_url}/api/items/2"})
        run_task = asyncio.create_task(
            gate.invoke(inv, context=ctx, worker_id="w-int-1", actor="worker:w-int-1"),
            name="toolgate-integration-call",
        )

        async def _find_pending():
            async def _q(s):
                return (
                    await s.execute(
                        select(ToolApproval).where(ToolApproval.status == "pending", ToolApproval.engagement_id == task_id)
                    )
                ).scalar_one_or_none()

            deadline = asyncio.get_running_loop().time() + 10.0
            while asyncio.get_running_loop().time() < deadline:
                row = await run_read_tx(sf, _q)
                if row is not None:
                    return row
                if run_task.done():
                    raise AssertionError(f"ToolGate finished early: {run_task.exception() or run_task.result()}")
                await asyncio.sleep(0.05)
            raise AssertionError("approval never requested")

        ap = await _find_pending()
        assert ap.tool_name == "custom__idor_poc_runner_ti"
        before_hits = lab.hit_count("/api/items/2")
        await asyncio.sleep(0.4)
        assert lab.hit_count("/api/items/2") == before_hits
        assert not run_task.done(), "tool executed before operator approval!"

        # Approve with EDITED args pointing at item 1 -> runtime must run edited args, not original args.
        approved = await svc.approve(ap.id, edited_args={"url": f"{lab.base_url}/api/items/1"}, trust_scope="once")
        assert approved.status == "approved"
        res = await asyncio.wait_for(run_task, timeout=25.0)
        assert not res.is_error, res.content
        assert "Public sample item" in res.content and LAB_FLAG not in res.content
        assert lab.hit_count("/api/items/2") == before_hits
        assert lab.hit_count("/api/items/1") >= 1
        assert res.artifact_id

        async def _verify_db(s):
            te = await s.get(ToolExecution, res.metadata.get("tool_execution_id")) if res.metadata.get("tool_execution_id") else None
            if te is None:
                te = (
                    await s.execute(
                        select(ToolExecution).where(ToolExecution.tool_name == "custom__idor_poc_runner_ti")
                    )
                ).scalar_one()
            steps = int(
                (await s.execute(select(func.count()).select_from(WorkerStep).where(WorkerStep.intent_id == intent_id))).scalar_one()
            )
            kinds = set(
                (await s.execute(select(ActivityEvent.kind).where(ActivityEvent.engagement_id == task_id))).scalars().all()
            )
            return te, steps, kinds

        te, steps, kinds = await run_read_tx(sf, _verify_db)
        assert te.exit_status == "success" and te.approval_id == ap.id and te.artifact_id is not None
        assert "api/items/1" in str(te.args)
        assert steps >= 2
        assert {"approval.requested", "approval.decided", "tool.finished"}.issubset(kinds)
        raw = await read_artifact_bytes_via_sf(sf, te.artifact_id)
        assert b"Public sample item" in raw and LAB_FLAG.encode() not in raw
    await engine.dispose()


async def read_artifact_bytes_via_sf(sf, artifact_id: str) -> bytes:
    async def _r(s):
        return await read_artifact_bytes(s, artifact_id)

    return await run_read_tx(sf, _r)


@pytest.mark.asyncio
async def test_toolgate_real_out_of_scope_blocks_without_touching_canary(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "canary.db")
    engine = make_engine(url)
    sf = msf(engine)
    with VulnerableLab() as lab, VulnerableLab(host="127.0.0.2") as canary:
        task_id, intent_id = await _seed_task_and_tool(sf)
        runtime = RealToolRuntime(sf, allow_local_executor=True)
        gate = ToolGate(sf, runtime=runtime)
        ctx = PolicyContext(
            engagement_id=task_id,
            scope=EngagementScope(allowed_networks=["127.0.0.1/32"]),
            mode="auto",
            revision=1,
            intent_id=intent_id,
        )
        # Out-of-scope direct http_request to canary IP 127.0.0.2.
        inv = ToolInvocation(id="call-oos", name="http_request", arguments={"method": "GET", "url": f"{canary.base_url}/healthz"})
        res = await asyncio.wait_for(gate.invoke(inv, context=ctx, worker_id="w-oos"), timeout=20.0)
        assert res.is_error
        assert canary.hit_count("/healthz") == 0 and sum(canary.hits.values()) == 0
        assert lab.port != canary.port

        # Out-of-scope redirect from in-scope lab -> 127.0.0.2 canary must not be followed.
        inv2 = ToolInvocation(
            id="call-redir",
            name="http_request",
            arguments={"method": "GET", "url": f"{lab.base_url}/redirect?to={canary.base_url}/healthz"},
        )
        res2 = await asyncio.wait_for(gate.invoke(inv2, context=ctx, worker_id="w-oos"), timeout=20.0)
        assert canary.hit_count("/healthz") == 0 and sum(canary.hits.values()) == 0
        assert res2.is_error
    await engine.dispose()
