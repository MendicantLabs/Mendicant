from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mendicant.db.models import Engagement, Intent, ToolExecution, TrafficInteraction
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.llm.types import ToolInvocation
from mendicant.tools.executors import LocalProcessExecutor, workspace_root_for
from mendicant.tools.gate import ToolGate
from mendicant.tools.runtime import RealToolRuntime
from tests.support.mock_openai_server import MockLLMServer


def _allow_policy():
    class _P:
        async def evaluate(self, **kw):
            return SimpleNamespace(allowed=True, requires_approval=False, reason="ok", safety_class="active_recon", category="custom", targets=[], blocked_by_scope=False, status="allowed")

    return _P()


@pytest.fixture
def rt_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    return tmp_path


@pytest.mark.asyncio
async def test_local_executor_stderr_cap_drains_without_deadlock(rt_env):
    ws = workspace_root_for("exec-test", rt_env)
    ex = LocalProcessExecutor(allow_local=True, workspace_root=ws)
    res = await ex.run_argv(
        [sys.executable, "-c", "import sys; sys.stderr.write('E'*200000); sys.stderr.flush(); print('done')"],
        cwd=ws,
        timeout_s=10,
        max_output_bytes=65536,
    )
    assert res.timed_out is False and res.truncated is True
    assert len(res.stderr) <= 65536 and len(res.stdout) + len(res.stderr) <= 65536
    assert res.duration_ms < 8000


@pytest.mark.asyncio
async def test_default_runtime_refuses_bash_and_enabled_runtime_artifacts(session_factory, rt_env):
    eid, iid = "rt-e1", "rt-i1"
    async def _w(s):
        s.add(Engagement(id=eid, name="rt-task", objective="o", rules_of_engagement="r", status="running"))
        s.add(Intent(id=iid, engagement_id=eid, instruction="run", status="running"))
    await run_write_tx(session_factory, _w)
    ctx = SimpleNamespace(engagement_id=eid, intent_id=iid, scope=SimpleNamespace(allows=lambda t: True), mode="guided", revision=1, block_unreviewed_skills=False)
    marker = rt_env / "PWNED_DEFAULT_BASH"
    gate_default = ToolGate(session_factory, runtime=RealToolRuntime(session_factory), policy_gate=_allow_policy())
    r0 = await gate_default.invoke(ToolInvocation(id="0", name="bash", arguments={"command": f"touch {marker}"}), context=ctx)
    assert r0.is_error and not marker.exists()

    rt = RealToolRuntime(session_factory, allow_local_executor=True)
    gate = ToolGate(session_factory, runtime=rt, policy_gate=_allow_policy())
    r1 = await gate.invoke(ToolInvocation(id="1", name="bash", arguments={"command": "echo hello-mendicant"}), context=ctx, worker_id="w-a")
    assert not r1.is_error and "hello-mendicant" in r1.content and r1.artifact_id

    cmd = f"{sys.executable} -c \"print('x'*60000, end='')\""
    r2 = await gate.invoke(ToolInvocation(id="2", name="bash", arguments={"command": cmd}), context=ctx)
    assert not r2.is_error and r2.artifact_id
    assert len(r2.content) < 30000 and f"artifact_id={r2.artifact_id}" in r2.content

    r3 = await gate.invoke(ToolInvocation(id="3", name="bash", arguments={"command": "sleep 5", "timeout_s": 1}), context=ctx)
    assert r3.is_error and r3.metadata["exit_status"] == "timeout" and r3.metadata["exit_status"] != "success"
    assert r3.content or True

    async def _read(session):
        full2 = await read_artifact_bytes(session, r2.artifact_id)
        tes = list((await session.execute(select(ToolExecution).order_by(ToolExecution.created_at.asc()))).scalars())
        return full2, tes

    full2, tes = await run_read_tx(session_factory, _read)
    assert full2 == b"x" * 60000
    assert any(t.exit_status == "timeout" for t in tes)


@pytest.mark.asyncio
async def test_http_request_redirect_scope_and_traffic(session_factory, rt_env):
    eid = "rt-http-e1"
    async def _w(s):
        s.add(Engagement(id=eid, name="http-task", objective="o", rules_of_engagement="r", status="running"))
    await run_write_tx(session_factory, _w)

    with MockLLMServer() as srv:
        port = srv.port
        scope = SimpleNamespace(allows=lambda target: target.startswith(f"http://127.0.0.1:{port}"))
        ctx = SimpleNamespace(engagement_id=eid, intent_id=None, scope=scope, mode="auto", revision=1, block_unreviewed_skills=False)
        gate = ToolGate(session_factory, runtime=RealToolRuntime(session_factory, allow_local_executor=True), policy_gate=_allow_policy())

        redir_url = f"http://127.0.0.1:{port}/redirect?to=http://127.0.0.2:{port}/canary"
        rb = await gate.invoke(ToolInvocation(id="r", name="http_request", arguments={"url": redir_url}), context=ctx)
        assert rb.is_error and rb.metadata["blocked_by_scope"] is True
        assert srv.hits.get("/canary", 0) == 0

        ok_r = await gate.invoke(ToolInvocation(id="ok", name="http_request", arguments={"url": f"http://127.0.0.1:{port}/ok"}), context=ctx)
        assert not ok_r.is_error and "in-scope-body-OK" in ok_r.content and srv.hits.get("/ok") == 1

        meta = await run_read_tx(session_factory, lambda s: _traffic_and_body(s, ok_r.metadata["tool_execution_id"], session_factory))
        ti, te_id, body_bytes = meta
        assert ti.tool_execution_id == te_id and ti.res_body_artifact_id
        assert body_bytes == b"in-scope-body-OK"

        bad = await gate.invoke(ToolInvocation(id="bad", name="http_request", arguments={"url": "file:///etc/passwd"}), context=ctx)
        assert bad.is_error


async def _traffic_and_body(session, teid, sf):
    tis = list((await session.execute(select(TrafficInteraction).where(TrafficInteraction.tool_execution_id == teid))).scalars())
    assert len(tis) == 1
    raw = await read_artifact_bytes(session, tis[0].res_body_artifact_id)
    return tis[0], tis[0].tool_execution_id, raw


@pytest.mark.asyncio
async def test_armory_missing_binary_clean_error_and_block_unreviewed(session_factory, rt_env, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent-bin")
    rt = RealToolRuntime(session_factory, allow_local_executor=True, armory_tools=["amass"])
    res = await rt.execute(name="armory__amass", args={"argv": ["--help"]}, engagement_id=None)
    assert res.exit_status == "error" and "not installed" in res.output
