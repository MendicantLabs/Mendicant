"""M2 end-to-end in-process chain: runtime -> orchestrator -> sidecar -> backend.

Uses real `RealToolRuntime`, real `SandboxOrchestrator`, real `SandboxSidecarClient`,
real `TaskSandboxExecutor`, and real sidecar FastAPI app via ASGI transport, with
only the Docker daemon replaced by `FakeDockerBackend`. Zero host subprocesses run.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from mendicant.db.models import CustomTool, Engagement
from mendicant.db.tx import run_write_tx
from mendicant.sandbox.docker_manager import create_sandbox_app
from mendicant.sandbox.orchestrator import SandboxOrchestrator
from mendicant.tools.runtime import RealToolRuntime
from tests.m2_sandbox_fake import FakeDockerBackend, FakeProxyControlClient, generate_test_ca_pem

TOKEN = "orchestrator-sidecar-token-abcdef123456"


class FakeBackendGateway:
    """Wraps FakeDockerBackend behind real sidecar app; create sidecar client via ASGI."""

    def __init__(self, fake: FakeDockerBackend) -> None:
        self.fake = fake
        self.app = create_sandbox_app(
            backend=fake,
            allowed_images=["mendicant/sandbox:0.2.0a1"],
            token=TOKEN,
        )


def _async_sidecar_client(app):
    from mendicant.sandbox.client import SandboxSidecarClient

    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox",
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10.0,
    )
    return SandboxSidecarClient("http://sandbox", TOKEN, http_client=http)


async def _make_task(sf, task_id: str, *, mode: str = "proxy_only", status: str = "draft") -> None:
    async def _tx(session):
        session.add(
            Engagement(
                id=task_id,
                name=f"task {task_id}",
                status=status,
                network_mode=mode,
                scope_json={"allowed_networks": ["10.0.0.0/8"], "allowed_domains": [], "allowed_ports": [80, 443, 8080]},
            )
        )

    await run_write_tx(sf, _tx)


@pytest.mark.asyncio
async def test_runtime_bash_and_custom_tools_run_in_task_sandbox(session_factory, tmp_path):
    fake = FakeDockerBackend()
    fake.binaries.update({"curl"})
    gateway = FakeBackendGateway(fake)
    sidecar_client = _async_sidecar_client(gateway.app)
    proxy_client = FakeProxyControlClient(generate_test_ca_pem())
    orch = SandboxOrchestrator(
        session_factory,
        sidecar_client=sidecar_client,
        proxy_client=proxy_client,
        data_dir=tmp_path / "data",
        instance_id="inst-m2-test",
    )

    task_a = "m2taskA0001"
    task_b = "m2taskB0002"
    await _make_task(session_factory, task_a, mode="proxy_only")
    await _make_task(session_factory, task_b, mode="bridge_egress")

    info_a = await orch.ensure_task_sandbox(task_a)
    info_b = await orch.ensure_task_sandbox(task_b)
    assert info_a["proxy_port"] != info_b["proxy_port"]
    assert info_a["proxy_port"] in range(18700, 19000)

    # Listeners registered with proxy on proxy bridge IPs; port persisted in SQL
    assert task_a in proxy_client.listeners
    assert proxy_client.listeners[task_a]["scope_snapshot_version"] == 1
    assert proxy_client.listeners[task_a]["network_mode"] == "proxy_only"

    rt = RealToolRuntime(session_factory, allow_local_executor=False, sandbox_router=orch)
    rb = await rt.execute("bash", {"command": "curl http://10.0.0.5/"}, engagement_id=task_a)
    assert rb.exit_status == "success", rb.output
    assert "ran:" in rb.output
    assert fake.exec_calls[-1]["task_id"] == task_a

    # Second task routes to task_b's container, never host and never task A's container
    rb2 = await rt.execute("bash", {"command": "id"}, engagement_id=task_b)
    assert rb2.exit_status == "success"
    assert fake.exec_calls[-1]["task_id"] == task_b
    assert fake.exec_calls[-1]["user"] == "10001:10001"

    # Custom argv tool routed inside sandbox with which() check via sandbox
    custom_name = "m2_custom_echo"
    async def _add_custom(session):
        session.add(
            CustomTool(
                name=custom_name,
                description="test",
                executable="curl",
                argv_template=["{url}"],
                input_schema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            )
        )
    await run_write_tx(session_factory, _add_custom)
    rc = await rt.execute(f"custom__{custom_name}", {"url": "http://10.0.0.9:8080/x"}, engagement_id=task_a)
    assert rc.exit_status == "success", rc.output
    assert any("10.0.0.9:8080/x" in " ".join(c["argv"]) and c["task_id"] == task_a for c in fake.exec_calls)

    # Standalone execution (no engagement_id) with sandbox router enabled fails closed, never host exec.
    standalone = await rt.execute("bash", {"command": "echo hostleak"}, engagement_id=None)
    assert standalone.exit_status == "error"
    assert not any("hostleak" in " ".join(c["argv"]) for c in fake.exec_calls)

    # Custom tool out-of-scope URL blocked by scope check before sandbox exec
    r_block = await rt.execute(
        f"custom__{custom_name}",
        {"url": "http://172.20.99.99/x"},
        engagement_id=task_a,
        scope_check=lambda u: "172.20.99.99" not in u,
    )
    assert r_block.exit_status == "blocked"
    assert not any("172.20.99.99" in " ".join(c["argv"]) and c["argv"][0] != "/bin/sh" or ("curl" in c["argv"] and "172.20.99.99" in " ".join(c["argv"])) for c in fake.exec_calls)


@pytest.mark.asyncio
async def test_cancel_event_chain_propagates_to_sidecar(session_factory, tmp_path):
    fake = FakeDockerBackend()
    import threading as _threading

    real_started = _threading.Event()

    def slow_exec(*, call, cancel_event):
        real_started.set()
        for _ in range(600):
            if cancel_event.is_set():
                return {"exit_code": 137, "stdout": "", "stderr": "killed", "duration_ms": 10, "truncated": False, "timed_out": False, "cancelled": True}
            time_mod.sleep(0.01)
        return {"exit_code": 0, "stdout": "done", "stderr": "", "duration_ms": 5000, "truncated": False, "timed_out": False, "cancelled": False}

    import time as time_mod

    fake.exec_behavior = slow_exec
    app = create_sandbox_app(backend=fake, allowed_images=["mendicant/sandbox:0.2.0a1"], token=TOKEN)
    sidecar_client = _async_sidecar_client(app)
    proxy_client = FakeProxyControlClient()
    orch = SandboxOrchestrator(
        session_factory,
        sidecar_client=sidecar_client,
        proxy_client=proxy_client,
        data_dir=tmp_path / "data",
        instance_id="inst-cancel",
    )
    tid = "m2canceltask01"
    await _make_task(session_factory, tid)
    await orch.ensure_task_sandbox(tid)

    rt = RealToolRuntime(session_factory, allow_local_executor=False, sandbox_router=orch)
    cancel_event = asyncio.Event()

    async def _trigger():
        await asyncio.sleep(0.15)
        cancel_event.set()

    t = asyncio.create_task(_trigger())
    # Run tool in separate thread? Real sidecar route awaits asyncio.to_thread; ASGI in-process same loop.
    # cancel_event set task runs on loop, cancel_exec HTTP request runs on loop too -> works concurrently.
    result = await rt.execute("bash", {"command": "sleep 60"}, engagement_id=tid, cancel_event=cancel_event)
    await t
    assert result.exit_status == "interrupted", (result.exit_status, result.output)
    assert real_started.is_set()


@pytest.mark.asyncio
async def test_orchestrator_orphan_reconciliation_and_scope_push(session_factory, tmp_path):
    fake = FakeDockerBackend()
    sidecar_client = _async_sidecar_client(create_sandbox_app(backend=fake, allowed_images=["mendicant/sandbox:0.2.0a1"], token=TOKEN))
    proxy_client = FakeProxyControlClient()
    orch = SandboxOrchestrator(
        session_factory,
        sidecar_client=sidecar_client,
        proxy_client=proxy_client,
        data_dir=tmp_path / "data",
        instance_id="inst-reconcile",
    )

    ids = {
        "running": "orchRun0001",
        "stopped": "orchStop0001",
        "interrupted": "orchInt0001",
    }
    await _make_task(session_factory, ids["running"], status="running")
    await _make_task(session_factory, ids["stopped"], status="stopped")
    await _make_task(session_factory, ids["interrupted"], status="interrupted")

    for tid in ids.values():
        await orch.ensure_task_sandbox(tid)

    # Foreign instance sandbox and unknown-task sandbox
    await sidecar_client.create_sandbox(
        {
            "task_id": "foreign999",
            "engagement_id": "foreign999",
            "instance_id": "some-other-install",
            "image": "mendicant/sandbox:0.2.0a1",
            "network_mode": "bridge_egress",
        }
    )
    await sidecar_client.create_sandbox(
        {
            "task_id": "unknownTask1",
            "engagement_id": "unknownTask1",
            "instance_id": "inst-reconcile",
            "image": "mendicant/sandbox:0.2.0a1",
            "network_mode": "bridge_egress",
        }
    )

    stats = await orch.reconcile_once()
    assert stats["removed_terminal_or_unknown"] >= 2
    assert stats["stopped_interrupted"] == 1

    containers = fake.find_containers()
    by_task = {c["labels"]["mendicant.task_id"]: c for c in containers}
    assert ids["running"] in by_task
    assert ids["stopped"] not in by_task
    assert ids["interrupted"] in by_task and by_task[ids["interrupted"]]["running"] is False
    assert "foreign999" in by_task  # other install never touched
    assert "unknownTask1" not in by_task

    # Scope push updates listener scope snapshot
    ok = await orch.push_scope_update(ids["running"])
    assert ok is True
    assert proxy_client.register_calls[-1]["task_id"] == ids["running"]


@pytest.mark.asyncio
async def test_manager_provision_failure_marks_task_failed_and_never_runs_host(session_factory, tmp_path):

    from mendicant.api.errors import APIError
    from mendicant.engine.manager import TaskManager

    class FailingOrch:
        enabled = True
        called = []

        async def ensure_task_sandbox(self, task_id):
            self.called.append(task_id)
            raise RuntimeError("sidecar down")

        async def stop_task_sandbox(self, task_id):
            self.called.append(("stop", task_id))
            return True

    fake_orch = FailingOrch()
    mgr = TaskManager(
        session_factory,
        pool=object(),  # never used because provisioning fails before engine creation
        sandbox_orchestrator=fake_orch,
        dev_local_executor=False,
    )
    tid = "m2failtask0001"
    await _make_task(session_factory, tid, status="running")

    with pytest.raises(APIError) as ei:
        await mgr._sandbox_provision_or_fail(tid)
    assert ei.value.status_code == 503
    assert fake_orch.called == [tid]

    async def _check(session):
        row = await session.get(Engagement, tid)
        return row.status, row.status_reason

    st, reason = await __import__("mendicant.db.tx", fromlist=["run_read_tx"]).run_read_tx(session_factory, _check)
    assert st == "failed" and reason == "sandbox_provision_failed"
    await mgr.aclose()
