"""Phase 4 executor readiness, manifests, and preflight regression tests."""

from __future__ import annotations

import asyncio
import copy
import json
from importlib import resources
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from mendicant.api.errors import APIError
from mendicant.armory.image_manifests import (
    DEFAULT_IMAGE,
    build_default_manifest,
    load_manifest,
    manifest_binary_inventory,
    validate_manifest,
)
from mendicant.db.models import AuditLog, Engagement, Goal, Intent, WorkerRuntime
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.manager import TaskManager
from mendicant.sandbox.orchestrator import SandboxOrchestrator
from mendicant.tools.executors import LocalProcessExecutor
from mendicant.tools.runtime import RealToolRuntime
from tests.m1_auth_helpers import authed_asgi_context, csrf_header
from tests.m2_sandbox_fake import FakeProxyControlClient


class FakeReadinessSidecar:
    def __init__(self, binaries: set[str] | None = None) -> None:
        self.binaries = set(binaries or {"sh", "python3", "fping", "asnmap", "censys"})
        self.create_calls: list[dict] = []
        self.exec_calls: list[dict] = []
        self.stop_calls: list[str] = []

    async def create_sandbox(self, payload: dict) -> dict:
        self.create_calls.append(dict(payload))
        return {
            "running": True,
            "state": "running",
            "image": payload["image"],
            "image_digest": "sha256:" + "cd" * 32,
            "container_id": "sandbox-container",
            "container_id_short": "sandbox123",
            "volume_name": f"mendicant-ws-{payload['task_id']}",
            "proxy_bridge_ip": "172.30.10.2",
            "network_name": f"mend-sb-{payload['task_id'][:12]}",
            "network_internal": payload["network_mode"] == "proxy_only",
        }

    async def stop_sandbox(self, task_id: str) -> dict:
        self.stop_calls.append(task_id)
        return {"task_id": task_id, "stopped": True}

    async def exec_argv(self, task_id: str, argv: list[str], **kwargs) -> dict:
        self.exec_calls.append({"task_id": task_id, "argv": list(argv), **kwargs})
        binary = argv[-1] if "command -v" in " ".join(argv) else ""
        found = binary in self.binaries
        return {
            "exit_code": 0 if found else 1,
            "stdout": "",
            "stderr": "" if found else "not found",
            "duration_ms": 1.0,
            "timed_out": False,
            "truncated": False,
            "cancelled": False,
        }


async def _task(sf, task_id: str, *, mode: str = "bridge_egress", status: str = "draft", image: str | None = None) -> None:
    async def _w(session):
        session.add(
            Engagement(
                id=task_id,
                name=task_id,
                objective="deterministic local readiness fixture",
                status=status,
                state_version=7,
                network_mode=mode,
                sandbox_image=image,
                scope_json={"allowed_networks": ["127.0.0.1/32"]},
            )
        )

    await run_write_tx(sf, _w)


def _sandbox(sf, tmp_path: Path, sidecar: FakeReadinessSidecar | None = None):
    sidecar = sidecar or FakeReadinessSidecar()
    proxy = FakeProxyControlClient()
    orch = SandboxOrchestrator(
        sf,
        sidecar_client=sidecar,
        proxy_client=proxy,
        data_dir=tmp_path / "sandbox-data",
        instance_id="phase4-readiness",
    )
    runtime = RealToolRuntime(sf, sandbox_router=orch)
    return runtime, orch, sidecar, proxy


def test_exact_image_manifest_is_packaged_and_catalog_derived():
    manifest = load_manifest(DEFAULT_IMAGE)
    assert manifest is not None
    assert manifest == build_default_manifest()
    assert load_manifest(DEFAULT_IMAGE + "-unexpected") is None
    assert load_manifest("mendicant/sandbox@sha256:" + "0" * 64) is None
    assert manifest_binary_inventory(DEFAULT_IMAGE)["fping"] is True
    assert manifest_binary_inventory(DEFAULT_IMAGE)["asnmap"] is True
    assert manifest_binary_inventory(DEFAULT_IMAGE)["censys"] is True
    assert manifest_binary_inventory(DEFAULT_IMAGE + "-unexpected") is None

    resource = resources.files("mendicant.armory").joinpath(
        "image_manifests", "mendicant-sandbox-0.2.0a1.json"
    )
    assert json.loads(resource.read_text(encoding="utf-8"))["image"] == DEFAULT_IMAGE
    for tool_id, executable in (("fping", "fping"), ("asnmap", "asnmap"), ("censys-cli", "censys")):
        entry = manifest["tools"][tool_id]
        assert entry["executables"] == [executable]
        assert entry["version"]
    assert manifest["tools"]["censys-cli"]["credential_references"] == [
        "env:CENSYS_API_ID", "env:CENSYS_API_SECRET"
    ]
    assert manifest["tools"]["fping"]["network_modes"] == ["bridge_egress"]
    assert manifest["tools"]["fping"]["required_capabilities"] == ["NET_RAW"]
    assert manifest["builtins"]["http_request"]["control_route"] == "/v1/listeners/{task_id}/http"
    assert "helper" not in manifest["builtins"]["http_request"]


@pytest.mark.parametrize("mutation", ["unknown_tool", "wrong_executable", "literal_credential"])
def test_manifest_rejects_unknown_or_unsafe_entries(mutation: str):
    value = copy.deepcopy(build_default_manifest())
    if mutation == "unknown_tool":
        value["tools"]["not-in-catalog"] = copy.deepcopy(value["tools"]["fping"])
    elif mutation == "wrong_executable":
        value["tools"]["fping"]["executables"] = ["sh"]
    else:
        value["tools"]["censys-cli"]["credential_references"] = ["CENSYS_API_SECRET=literal"]
    with pytest.raises(ValueError):
        validate_manifest(value)


@pytest.mark.asyncio
async def test_passive_then_live_sandbox_readiness_and_schema_filtering(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("CENSYS_API_ID", "fixture-censys-id")
    monkeypatch.setenv("CENSYS_API_SECRET", "fixture-censys-secret")
    await _task(session_factory, "ready-task")
    runtime, _orch, sidecar, proxy = _sandbox(session_factory, tmp_path)

    passive = await runtime.readiness.inspect("ready-task", provision=False, live=False)
    assert passive["ready"] is False
    assert passive["sandbox"]["state"] == "not_provisioned"
    assert passive["sandbox"]["live_checked"] is False
    assert sidecar.create_calls == [] and sidecar.exec_calls == []
    assert proxy.register_calls == [] and proxy.http_calls == []
    passive_names = {d.name for d in await runtime.list_tool_defs(engagement_id="ready-task")}
    assert "bash" not in passive_names and "http_request" not in passive_names
    assert {"read_artifact", "write_artifact"} <= passive_names

    live = await runtime.readiness.inspect("ready-task", provision=True, live=True)
    assert live["ready"] is True
    assert live["executor_type"] == "task_sandbox"
    assert live["task_id"] == "ready-task"
    assert live["resolved_image"] == DEFAULT_IMAGE
    assert live["image_digest"] == "sha256:" + "cd" * 32
    assert live["sandbox"]["live_checked"] is True
    assert {"fping", "asnmap", "censys-cli"} <= set(live["available_tools"])
    assert len(sidecar.create_calls) == 1 and sidecar.exec_calls
    serialized = json.dumps(live)
    assert "fixture-censys-id" not in serialized and "fixture-censys-secret" not in serialized
    assert live["tools"]["censys-cli"]["credential_references"] == [
        {"reference": "env:CENSYS_API_ID", "configured": True},
        {"reference": "env:CENSYS_API_SECRET", "configured": True},
    ]
    live_names = {d.name for d in await runtime.list_tool_defs(engagement_id="ready-task")}
    assert {"bash", "http_request", "armory__fping", "armory__asnmap", "armory__censys-cli"} <= live_names


@pytest.mark.asyncio
async def test_missing_binaries_and_proxy_only_raw_tool_are_marked_not_ready(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("CENSYS_API_ID", "id")
    monkeypatch.setenv("CENSYS_API_SECRET", "secret")
    await _task(session_factory, "proxy-task", mode="proxy_only")
    sidecar = FakeReadinessSidecar({"sh"})
    runtime, _orch, _sidecar, _proxy = _sandbox(session_factory, tmp_path, sidecar)
    report = await runtime.readiness.inspect("proxy-task", provision=True, live=True)
    assert report["tools"]["fping"]["reason"] == "network_mode_not_supported"
    assert report["tools"]["asnmap"]["reason"] == "executable_not_found"
    assert report["tools"]["censys-cli"]["reason"] == "executable_not_found"
    assert report["tools"]["bash"]["ready"] is True
    assert report["tools"]["http_request"]["ready"] is True
    names = {d.name for d in await runtime.list_tool_defs(engagement_id="proxy-task")}
    assert "armory__fping" not in names and "armory__asnmap" not in names and "armory__censys-cli" not in names


@pytest.mark.asyncio
async def test_unknown_image_fails_closed_without_inheriting_default(session_factory, tmp_path):
    unknown = "mendicant/sandbox:does-not-exist"
    await _task(session_factory, "unknown-image", image=unknown)
    runtime, _orch, sidecar, _proxy = _sandbox(session_factory, tmp_path)
    report = await runtime.readiness.inspect("unknown-image", provision=True, live=True)
    assert report["ready"] is False
    assert report["resolved_image"] == unknown
    assert report["manifest"] is None
    assert {e["code"] for e in report["errors"]} == {"image_manifest_not_found"}
    assert sidecar.exec_calls == []
    assert all(item["ready"] is False for item in report["tools"].values())


@pytest.mark.asyncio
async def test_disabled_production_and_explicit_local_schema_filtering(session_factory, tmp_path, monkeypatch):
    production = RealToolRuntime(session_factory, armory_tools=["fping"])

    async def _host_probe_forbidden(_name):
        raise AssertionError("disabled production must not probe the host")

    production.executor.which = _host_probe_forbidden
    names = {d.name for d in await production.list_tool_defs()}
    assert names == {"read_artifact", "write_artifact"}
    operator_names = {d.name for d in await production.list_tool_defs(apply_readiness=False)}
    assert {"bash", "http_request", "armory__fping"} <= operator_names
    assert await production.get_tool_def("bash", apply_readiness=True) is None
    assert await production.get_tool_def("bash", apply_readiness=False) is not None

    bindir = tmp_path / "bin"
    bindir.mkdir()
    for binary in ("sh", "python3", "fping", "asnmap", "censys", "netcat"):
        path = bindir / binary
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setenv("CENSYS_API_ID", "id")
    monkeypatch.setenv("CENSYS_API_SECRET", "secret")
    local = RealToolRuntime(
        session_factory,
        executor=LocalProcessExecutor(allow_local=True, workspace_root=tmp_path),
        allow_local_executor=True,
        armory_tools=["fping", "asnmap", "censys-cli", "netcat"],
    )
    local_names = {d.name for d in await local.list_tool_defs()}
    assert {"bash", "http_request", "armory__fping", "armory__asnmap", "armory__censys-cli", "armory__netcat"} <= local_names
    report = await local.readiness.inspect(None, live=True)
    assert report["tools"]["netcat"]["resolved_executable"] == "netcat"


@pytest.mark.asyncio
async def test_start_and_resume_preflight_fail_before_state_goals_models_or_host(session_factory):
    class NoModelPool:
        def __init__(self) -> None:
            self.calls = 0

        async def reload_from_db(self):
            self.calls += 1
            raise AssertionError("model pool must not reload")

        async def resolve_profile(self, **_kwargs):
            self.calls += 1
            raise AssertionError("model profile must not resolve")

    await _task(session_factory, "preflight-task")
    pool = NoModelPool()
    runtime = RealToolRuntime(session_factory)

    async def _forbidden(*_args, **_kwargs):
        raise AssertionError("host execution is forbidden")

    runtime.executor.which = _forbidden
    runtime.executor.run_argv = _forbidden
    manager = TaskManager(session_factory, pool=pool, tool_runtime=runtime)

    with pytest.raises(APIError) as start_error:
        await manager.start_task("preflight-task")
    assert start_error.value.status_code == 503
    assert start_error.value.code == "execution_environment_not_ready"

    async def _set_paused(session):
        row = await session.get(Engagement, "preflight-task")
        row.status = "paused"

    await run_write_tx(session_factory, _set_paused)
    with pytest.raises(APIError) as resume_error:
        await manager.resume_task("preflight-task")
    assert resume_error.value.status_code == 503

    async def _counts(session):
        row = await session.get(Engagement, "preflight-task")
        return (
            row.status,
            row.state_version,
            await session.scalar(select(func.count()).select_from(Goal)),
            await session.scalar(select(func.count()).select_from(Intent)),
            await session.scalar(select(func.count()).select_from(WorkerRuntime)),
        )

    status, version, goals, intents, workers = await run_read_tx(session_factory, _counts)
    assert (status, version, goals, intents, workers) == ("paused", 7, 0, 0, 0)
    assert pool.calls == 0 and manager.engines == {}
    await manager.aclose()


@pytest.mark.asyncio
async def test_running_engine_start_and_resume_preflight_before_wake_or_emergency_clear(session_factory):
    await _task(session_factory, "running-preflight", status="running")
    runtime = RealToolRuntime(session_factory)
    manager = TaskManager(session_factory, pool=SimpleNamespace(), tool_runtime=runtime)
    cleared = []
    notifications = []

    class _PolicyCenter:
        def clear_emergency_stop(self):
            cleared.append(True)

    class _LiveEngine:
        planner_task = SimpleNamespace(done=lambda: False)
        stop_event = asyncio.Event()
        pausing_event = asyncio.Event()
        run_cancel_event = asyncio.Event()
        _wake_event = asyncio.Event()
        _budget_event_emitted = True
        policy_center = _PolicyCenter()

        async def notify_workers(self):
            notifications.append(True)

        async def stop(self, **_kwargs):
            self.stop_event.set()

    engine = _LiveEngine()
    engine.pausing_event.set()
    engine.run_cancel_event.set()
    manager.engines["running-preflight"] = engine
    manager.emergency_flags["running-preflight"] = True

    with pytest.raises(APIError) as start_error:
        await manager.start_task("running-preflight")
    assert start_error.value.code == "execution_environment_not_ready"
    assert not engine._wake_event.is_set()

    with pytest.raises(APIError) as resume_error:
        await manager.resume_task("running-preflight", clear_emergency_stop=True)
    assert resume_error.value.code == "execution_environment_not_ready"
    assert engine.pausing_event.is_set() and engine.run_cancel_event.is_set()
    assert engine._budget_event_emitted is True
    assert manager.emergency_flags["running-preflight"] is True
    assert cleared == [] and notifications == [] and not engine._wake_event.is_set()
    await manager.aclose()


@pytest.mark.asyncio
async def test_create_open_and_get_are_passive_post_is_live(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("CENSYS_API_ID", "id")
    monkeypatch.setenv("CENSYS_API_SECRET", "secret")
    async with authed_asgi_context(tmp_path) as (app, client, _url, _password):
        sidecar = FakeReadinessSidecar()
        _runtime, orch, sidecar, _proxy = _sandbox(app.state.session_factory, tmp_path, sidecar)
        app.state.sandbox_orchestrator = orch
        app.state.tool_runtime.sandbox_router = orch
        app.state.task_manager.sandbox_orchestrator = orch
        body = {
            "name": "Passive readiness",
            "objective": "local fixture only",
            "scope": {"allowed_networks": ["127.0.0.1/32"]},
            "mode": "guided",
        }
        created = await client.post("/api/tasks", json=body, headers=csrf_header(client))
        assert created.status_code in (200, 201), created.text
        task_id = created.json()["id"]
        assert sidecar.create_calls == []

        for path in (
            f"/api/tasks/{task_id}",
            f"/api/tasks/{task_id}/overview",
            f"/api/tasks/{task_id}/execution/readiness",
            "/api/tools/catalog",
        ):
            response = await client.get(path)
            assert response.status_code == 200, (path, response.text)
            assert sidecar.create_calls == [] and sidecar.exec_calls == []
        passive = await client.get(f"/api/tasks/{task_id}/execution/readiness")
        assert passive.json()["ready"] is False

        checked = await client.post(
            f"/api/tasks/{task_id}/execution/readiness", json={}, headers=csrf_header(client)
        )
        assert checked.status_code == 200, checked.text
        assert checked.json()["ready"] is True
        assert checked.json()["executor_type"] == "task_sandbox"
        assert len(sidecar.create_calls) == 1 and sidecar.exec_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_succeeds", [True, False])
async def test_readiness_transition_race_cleans_up_and_reports_truthfully(
    session_factory, tmp_path, cleanup_succeeds
):
    async with authed_asgi_context(tmp_path) as (app, client, _url, _password):
        sidecar = FakeReadinessSidecar()
        _runtime, orch, sidecar, _proxy = _sandbox(app.state.session_factory, tmp_path, sidecar)
        app.state.sandbox_orchestrator = orch
        app.state.tool_runtime.sandbox_router = orch
        app.state.task_manager.sandbox_orchestrator = orch
        created = await client.post(
            "/api/tasks",
            json={
                "name": "Readiness lifecycle race",
                "scope": {"allowed_networks": ["127.0.0.1/32"]},
                "mode": "guided",
            },
            headers=csrf_header(client),
        )
        assert created.status_code in (200, 201), created.text
        task_id = created.json()["id"]

        provisioned = asyncio.Event()
        release = asyncio.Event()
        original_ensure = orch.ensure_task_sandbox

        async def _deferred_ensure(task_id):
            result = await original_ensure(task_id)
            provisioned.set()
            await release.wait()
            return result

        orch.ensure_task_sandbox = _deferred_ensure
        if cleanup_succeeds:
            original_stop = orch.stop_task_sandbox

            async def _record_stop(task_id):
                return await original_stop(task_id)

            orch.stop_task_sandbox = _record_stop
        else:
            async def _failed_stop(_task_id):
                return False

            orch.stop_task_sandbox = _failed_stop

        pending = asyncio.create_task(
            client.post(
                f"/api/tasks/{task_id}/execution/readiness",
                json={},
                headers=csrf_header(client),
            )
        )
        await asyncio.wait_for(provisioned.wait(), timeout=3)

        async def _complete(session):
            task = await session.get(Engagement, task_id)
            task.status = "completed"

        await run_write_tx(app.state.session_factory, _complete)
        release.set()
        response = await asyncio.wait_for(pending, timeout=3)
        assert response.status_code == 409, response.text
        body = response.json()["error"]
        assert body["code"] == "task_read_only"
        expected_cleanup = "completed" if cleanup_succeeds else "failed"
        assert body["details"]["cleanup"] == expected_cleanup
        if cleanup_succeeds:
            assert "Sandbox cleanup completed" in body["message"]
            assert sidecar.stop_calls == [task_id]
        else:
            assert "Sandbox cleanup failed; manual cleanup may be required" in body["message"]
            assert sidecar.stop_calls == []

        audits = await run_read_tx(
            app.state.session_factory,
            lambda s: s.execute(select(AuditLog).where(AuditLog.action == "task.execution_readiness")),
        )
        assert list(audits.scalars().all()) == []
