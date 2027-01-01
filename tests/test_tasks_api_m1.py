"""Standalone router tests for W2-C tasks API and scope/lifecycle logic."""

from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import APIError, register_error_handlers
from mendicant.api.routers import (
    approvals,
    assets,
    findings,
    graphs,
    mcp_tools,
    traffic_read,
)
from mendicant.api.routers import tasks as tasks_router_mod
from mendicant.api.routers.tasks import get_task_manager, serialize_task
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import (
    ActivityEvent,
    AuditLog,
    Engagement,
    Fact,
    Goal,
    Intent,
    TaskPlan,
    ToolApproval,
    ToolExecution,
    WorkerRuntime,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.policy_center import PolicyCenter
from mendicant.engine.scope_ops import validate_scope_payload
from tests.m1_auth_helpers import fresh_migrated_db


class FakeTaskManager:
    """Deterministic in-DB fake implementing the frozen TaskManager surface."""

    def __init__(self, sf):
        self.sf = sf
        self.calls: list[tuple[str, Any]] = []
        self.order: list[str] = []
        self.engines: dict[str, Any] = {}
        self.notified: list[str] = []

    async def _bump(self, task_id: str, values: dict[str, Any], name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, kwargs))
        self.order.append(name)
        now = datetime.now(timezone.utc)

        async def _tx(session):
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            exp_sv = kwargs.get("expected_state_version")
            if exp_sv is not None and int(exp_sv) != int(row.state_version or 0):
                raise APIError(
                    409,
                    "state_version_conflict",
                    "State version mismatch",
                    {"current_state_version": int(row.state_version or 0)},
                )
            vals = {**values, "state_version": int(row.state_version or 0) + 1, "updated_at": now}
            from sqlalchemy import update

            await session.execute(update(Engagement).where(Engagement.id == task_id).values(**vals))
            return {"task_id": task_id, "status": vals.get("status", row.status)}

        return await run_write_tx(self.sf, _tx)

    async def start_task(self, task_id: str, *, expected_state_version=None) -> dict:
        self.calls.append(("start_precheck", {"expected_state_version": expected_state_version}))
        row = await self._get_row(task_id)
        scope = row.scope_json or {}
        if not (scope.get("allowed_networks") or scope.get("allowed_domains")):
            raise APIError(400, "scope_required", "Scope is required before starting a task")
        return await self._bump(
            task_id,
            {"status": "running", "status_reason": None},
            "start_task",
            {"expected_state_version": expected_state_version},
        )

    async def _get_row(self, task_id: str) -> Engagement:
        async def _q(session):
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            return row

        return await run_read_tx(self.sf, _q)

    async def pause_task(self, task_id: str, *, expected_state_version=None) -> dict:
        return await self._bump(
            task_id,
            {"status": "paused", "status_reason": "operator_pause"},
            "pause_task",
            {"expected_state_version": expected_state_version},
        )

    async def resume_task(
        self, task_id: str, *, clear_emergency_stop: bool = False, expected_state_version=None
    ) -> dict:
        row = await self._get_row(task_id)
        if row.policy_stopped and not clear_emergency_stop:
            raise APIError(409, "emergency_stop_active", "Emergency stop is active")
        vals = {"status": "running", "status_reason": None}
        if clear_emergency_stop:
            vals["policy_stopped"] = False
        return await self._bump(
            task_id,
            vals,
            "resume_task",
            {"clear_emergency_stop": clear_emergency_stop, "expected_state_version": expected_state_version},
        )

    async def stop_task(self, task_id: str, *, expected_state_version=None) -> dict:
        return await self._bump(
            task_id,
            {"status": "stopped", "status_reason": "operator_stop"},
            "stop_task",
            {"expected_state_version": expected_state_version},
        )

    async def emergency_stop_task(self, task_id: str, *, actor: str = "operator") -> dict:
        row = await self._get_row(task_id)
        pc = getattr(self.engines.get(task_id), "policy_center", None)
        if pc is not None:
            pc.set_emergency_stop(actor)
        _ = row
        return await self._bump(
            task_id,
            {"status": "stopped", "status_reason": "emergency_stop", "policy_stopped": True},
            "emergency_stop_task",
            {"actor": actor},
        )

    async def complete_task_manually(self, task_id: str, *, reason: str = "operator_completed") -> dict:
        return await self._bump(
            task_id,
            {"status": "completed", "status_reason": reason},
            "complete_task_manually",
            {"reason": reason},
        )

    async def validate_worker_scale(self, task_id: str, new_concurrency: int) -> None:
        self.calls.append(("validate_worker_scale", (task_id, new_concurrency)))
        self.order.append("validate_worker_scale")
        if not (1 <= new_concurrency <= 16):
            raise APIError(400, "invalid_concurrency", "concurrency out of range")

    async def scale_workers(self, task_id: str, new_concurrency: int) -> None:
        self.calls.append(("scale_workers", (task_id, new_concurrency)))
        self.order.append("scale_workers")

    async def emergency_stop_all(self, *, actor: str = "operator") -> dict:
        self.calls.append(("emergency_stop_all", {"actor": actor}))
        return {"emergency_stop": True, "actor": actor}

    async def clear_global_emergency_stop(self) -> dict:
        self.calls.append(("clear_global_emergency_stop", {}))
        return {"emergency_stop": False}

    def notify_task(self, task_id: str) -> None:
        self.notified.append(task_id)
        self.calls.append(("notify_task", task_id))


def _make_app(sf, mgr=None) -> FastAPI:
    app = FastAPI()
    app.state.session_factory = sf
    app.state.allow_local_executor = False
    if mgr is not None:
        app.state.task_manager = mgr
    register_error_handlers(app)
    app.include_router(tasks_router_mod.router)
    return app


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    url = await fresh_migrated_db(tmp_path, "tasks.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    mgr = FakeTaskManager(sf)
    app = _make_app(sf, mgr)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=15.0) as client:
            yield client, sf, mgr, app, tmp_path
    finally:
        await engine.dispose()


async def _create_task(client: AsyncClient, name: str = "Test task", **extra) -> dict:
    body = {
        "name": name,
        "scope": {"allowed_networks": ["10.20.0.0/16"], "allowed_domains": ["example.test"]},
        **extra,
    }
    r = await client.post("/api/tasks", json=body)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_create_validation_rules(env):
    client, sf, _, _, _ = env
    r = await client.post(
        "/api/tasks",
        json={
            "name": "  Recon Alpha  ",
            "mode": "recon",
            "scope": {"allowed_networks": ["10.0.0.0/8"]},
            "concurrency": 4,
            "network_mode": "proxy_only",
            "token_budget": 5000,
            "cost_budget_usd": 12.5,
            "time_budget_s": 3600,
            "config": {"role_bindings": {"planner": "p1"}, "token_budget": 999},
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["name"] == "Recon Alpha"
    assert data["objective"] == "Recon Alpha"
    assert data["status"] == "draft" and data["state_version"] == 0
    assert data["policy_revision"] == 1 and data["policy_stopped"] is False
    assert data["archived"] is False and data["archived_at"] is None
    assert data["concurrency"] == 4 and data["network_mode"] == "proxy_only"
    assert data["token_budget"] == 5000 and data["cost_budget_usd"] == 12.5 and data["time_budget_s"] == 3600
    assert data["coverage"] == {"tested": 0, "total": 0, "pct": 0.0}
    assert data["findings_counts"]["verified"] == 0
    assert data["sandbox"]["state"] == "not_started_m2"

    # Token budget fallback from config when top-level omitted.
    r_cfg = await client.post("/api/tasks", json={"name": "Cfg budget", "config": {"token_budget": 777}})
    assert r_cfg.status_code == 200 and r_cfg.json()["token_budget"] == 777

    # Empty scope draft allowed; start on empty scope surfaces manager APIError 400 scope_required.
    draft = await _create_task(client, "Empty draft", scope={})
    assert draft["scope"]["allowed_networks"] == [] and draft["scope"]["allowed_domains"] == []
    rs = await client.post(f"/api/tasks/{draft['id']}/start")
    assert rs.status_code == 400 and rs.json()["error"]["code"] == "scope_required"

    # Auto without ack -> 400 autonomy_ack_required; with ack -> 200.
    bad_auto = await client.post("/api/tasks", json={"name": "Auto", "mode": "auto"})
    assert bad_auto.status_code == 400 and bad_auto.json()["error"]["code"] == "autonomy_ack_required"
    ok_auto = await client.post(
        "/api/tasks", json={"name": "Auto ok", "mode": "auto", "autonomy_acknowledged": True}
    )
    assert ok_auto.status_code == 200 and ok_auto.json()["autonomy_acknowledged"] is True
    assert ok_auto.json()["config"]["autonomy_acknowledged"] is True

    # Invalid scopes -> 400 invalid_scope.
    for scope in (
        {"allowed_networks": ["0.0.0.0/0"]},
        {"allowed_networks": ["999.10.0.0/8"]},
        {"allowed_networks": ["not-a-cidr"]},
    ):
        bad = await client.post("/api/tasks", json={"name": "Bad scope", "scope": scope})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_scope", bad.text

    # Bad windows -> 400 invalid_scope_window.
    now = datetime.now(timezone.utc)
    win = await client.post(
        "/api/tasks",
        json={
            "name": "Bad window",
            "scope": {
                "starts_at": now.isoformat(),
                "ends_at": (now - timedelta(hours=1)).isoformat(),
            },
        },
    )
    assert win.status_code == 400 and win.json()["error"]["code"] in ("invalid_scope", "invalid_scope_window")

    # Schema validation envelope 422.
    for bad_body in ({"name": ""}, {"name": "   "}, {}, {"name": "ok", "mode": "turbo"}, {"name": "ok", "concurrency": 0}, {"name": "ok", "network_mode": "none"}):
        resp = await client.post("/api/tasks", json=bad_body)
        assert resp.status_code == 422, (bad_body, resp.text)
        assert "error" in resp.json() and "code" in resp.json()["error"]


@pytest.mark.asyncio
async def test_create_idempotency_sequential_concurrent_and_body_key(env):
    client, sf, _, _, _ = env
    h = {"Idempotency-Key": "task-create-key-001"}
    r1 = await client.post("/api/tasks", json={"name": "First"}, headers=h)
    r2 = await client.post("/api/tasks", json={"name": "Second different body"}, headers=h)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    assert r1.json()["name"] == "First" and r2.json()["name"] == "First"
    assert r2.headers.get("x-idempotent-replay") == "true"

    # 10 concurrent parallel creates with identical key -> all 200, same ID, one row.
    async def _one(i: int):
        return await client.post(
            "/api/tasks",
            json={"name": f"Concurrent {i}"},
            headers={"Idempotency-Key": "concurrent-key-race-xyz"},
        )

    results = await asyncio.gather(*[_one(i) for i in range(10)])
    codes = [r.status_code for r in results]
    assert codes == [200] * 10, [(r.status_code, r.text) for r in results]
    ids = {r.json()["id"] for r in results}
    assert len(ids) == 1
    cid = next(iter(ids))

    async def _count(session):
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Engagement)
                    .where(Engagement.client_request_id == "concurrent-key-race-xyz")
                )
            ).scalar_one()
        )

    assert await run_read_tx(sf, _count) == 1
    assert (await client.get(f"/api/tasks/{cid}")).status_code == 200

    # Body client_request_id idempotency.
    b1 = await client.post("/api/tasks", json={"name": "Body key 1", "client_request_id": "body-key-1"})
    b2 = await client.post("/api/tasks", json={"name": "Body key 2", "client_request_id": "body-key-1"})
    assert b1.status_code == 200 and b2.status_code == 200
    assert b1.json()["id"] == b2.json()["id"]
    assert b2.headers.get("x-idempotent-replay") == "true"

    # Key longer than 64 -> 400 invalid_idempotency_key.
    long_key = "k" * 65
    hk = await client.post("/api/tasks", json={"name": "Long"}, headers={"Idempotency-Key": long_key})
    assert hk.status_code == 400 and hk.json()["error"]["code"] == "invalid_idempotency_key"
    bk = await client.post("/api/tasks", json={"name": "Long", "client_request_id": long_key})
    assert bk.status_code == 400 and bk.json()["error"]["code"] == "invalid_idempotency_key"


@pytest.mark.asyncio
async def test_patch_optimistic_concurrency_and_fields(env):
    client, sf, mgr, _, _ = env
    t = await _create_task(client, "Patch target")
    tid = t["id"]

    # scope modification via PATCH forbidden.
    p_scope = await client.patch(f"/api/tasks/{tid}", json={"scope": {"allowed_networks": ["1.2.3.0/24"]}})
    assert p_scope.status_code == 400 and p_scope.json()["error"]["code"] == "use_scope_endpoint"
    assert (await client.get(f"/api/tasks/{tid}")).json()["scope"] == t["scope"]

    # Concurrent same expected_state_version -> one 200, one 409 with current sv=1.
    r_a, r_b = await asyncio.gather(
        client.patch(f"/api/tasks/{tid}", json={"name": "Name A", "expected_state_version": 0}),
        client.patch(f"/api/tasks/{tid}", json={"name": "Name B", "expected_state_version": 0}),
    )
    assert sorted([r_a.status_code, r_b.status_code]) == [200, 409]
    conflict = (r_a if r_a.status_code == 409 else r_b).json()["error"]
    assert conflict["code"] == "state_version_conflict"
    assert conflict["details"]["current_state_version"] == 1
    assert conflict["details"]["state_version"] == 1
    after = (await client.get(f"/api/tasks/{tid}")).json()
    assert after["state_version"] == 1 and after["name"] in ("Name A", "Name B")

    # updated_at precondition roundtrip and stale rejection.
    stale_ts = after["updated_at"]
    p_ok = await client.patch(f"/api/tasks/{tid}", json={"updated_at": stale_ts, "objective": "New obj"})
    assert p_ok.status_code == 200 and p_ok.json()["objective"] == "New obj"
    p_stale = await client.patch(f"/api/tasks/{tid}", json={"updated_at": stale_ts, "company": "X"})
    assert p_stale.status_code == 409 and p_stale.json()["error"]["code"] == "state_version_conflict"

    # Mode auto acknowledgement rules on PATCH.
    p_auto_bad = await client.patch(f"/api/tasks/{tid}", json={"mode": "auto"})
    assert p_auto_bad.status_code == 400 and p_auto_bad.json()["error"]["code"] == "autonomy_ack_required"
    p_auto_ok = await client.patch(
        f"/api/tasks/{tid}", json={"mode": "auto", "autonomy_acknowledged": True}
    )
    assert p_auto_ok.status_code == 200 and p_auto_ok.json()["mode"] == "auto"
    assert p_auto_ok.json()["autonomy_acknowledged"] is True
    # Unchecking ack while mode is auto rejected.
    p_unack = await client.patch(f"/api/tasks/{tid}", json={"autonomy_acknowledged": False})
    assert p_unack.status_code == 400 and p_unack.json()["error"]["code"] == "autonomy_ack_required"
    # Switching back to guided allowed.
    assert (await client.patch(f"/api/tasks/{tid}", json={"mode": "guided"})).status_code == 200

    # Unknown-only keys ignored safely; invalid field values -> 400.
    p_unknown = await client.patch(f"/api/tasks/{tid}", json={"bogus_column": "x", "status": "running"})
    assert p_unknown.status_code == 200 and p_unknown.json()["status"] != "running"
    for bad_patch in ({"name": ""}, {"concurrency": 99}, {"concurrency": True}, {"token_budget": -1}, {"time_budget_s": 0}, {"config": []}):
        resp = await client.patch(f"/api/tasks/{tid}", json=bad_patch)
        assert resp.status_code == 400, (bad_patch, resp.text)

    # Role bindings merged sub-dict, other config keys shallow merged.
    p_cfg = await client.patch(
        f"/api/tasks/{tid}",
        json={"config": {"role_bindings": {"planner": "prof-p"}, "max_new_intents_per_wake": 5}},
    )
    assert p_cfg.status_code == 200
    p_cfg2 = await client.patch(f"/api/tasks/{tid}", json={"config": {"role_bindings": {"worker": "prof-w"}}})
    assert p_cfg2.status_code == 200
    rb = p_cfg2.json()["config"]["role_bindings"]
    assert rb == {"planner": "prof-p", "worker": "prof-w"}
    assert p_cfg2.json()["config"]["max_new_intents_per_wake"] == 5

    # Running concurrency change calls validate_worker_scale before scale_workers.
    t_run = await _create_task(client, "Scale me")
    tid_r = t_run["id"]
    # Set running directly via SQL to isolate from start prechecks.
    async def _mk_running(session):
        from sqlalchemy import update

        await session.execute(update(Engagement).where(Engagement.id == tid_r).values(status="running"))

    await run_write_tx(sf, _mk_running)
    mgr.order.clear()
    ps = await client.patch(f"/api/tasks/{tid_r}", json={"concurrency": 6})
    assert ps.status_code == 200 and ps.json()["concurrency"] == 6
    assert mgr.order == ["validate_worker_scale", "scale_workers"], mgr.order


@pytest.mark.asyncio
async def test_lifecycle_endpoints_without_body_and_kwargs(env):
    client, sf, mgr, _, _ = env
    t = await _create_task(client, "Lifecycle")
    tid = t["id"]

    for path in ("start", "pause", "resume", "emergency-stop", "stop", "complete", "archive", "unarchive"):
        resp = await client.post(f"/api/tasks/{tid}/{path}")
        assert resp.status_code == 200, (path, resp.text)
        assert resp.json()["id"] == tid

    # Manager calls exact names and kwargs.
    mgr_calls = [(n, k) for (n, k) in mgr.calls if isinstance(k, dict)]
    names = [n for n, _ in mgr_calls]
    for expected in ("start_task", "pause_task", "resume_task", "stop_task", "emergency_stop_task", "complete_task_manually"):
        assert expected in names, (expected, names)
    estop_call = next(k for n, k in mgr_calls if n == "emergency_stop_task")
    assert estop_call == {"actor": "operator"}
    comp_call = next(k for n, k in mgr_calls if n == "complete_task_manually")
    assert comp_call == {"reason": "operator_completed"}

    # Resume clear_emergency_stop=True body + JSON body {} handling.
    r_res = await client.post(f"/api/tasks/{tid}/resume", json={"clear_emergency_stop": True})
    assert r_res.status_code == 200
    res_kwargs = mgr.calls[-1][1]
    assert mgr.calls[-1][0] == "resume_task" and res_kwargs["clear_emergency_stop"] is True

    # Archive while running calls manager.stop_task first.
    await client.post(f"/api/tasks/{tid}/resume")
    r_arc = await client.post(f"/api/tasks/{tid}/archive", json={})
    assert r_arc.status_code == 200 and r_arc.json()["archived"] is True
    stop_idx = next(i for i, (n, _) in enumerate(mgr.calls) if n == "stop_task" and i > len(mgr.calls) - 4)
    assert stop_idx is not None
    r_unarc = await client.post(f"/api/tasks/{tid}/unarchive")
    assert r_unarc.status_code == 200 and r_unarc.json()["archived"] is False

    # Reopen invalid on draft, valid on completed/stopped with optional hint intent.
    t_draft = await _create_task(client, "Draft reopen")
    bad_reopen = await client.post(f"/api/tasks/{t_draft['id']}/reopen")
    assert bad_reopen.status_code == 409 and bad_reopen.json()["error"]["code"] == "invalid_transition"

    t_comp = await _create_task(client, "Completed reopen")
    await client.post(f"/api/tasks/{t_comp['id']}/complete")
    r_reopen = await client.post(
        f"/api/tasks/{t_comp['id']}/reopen",
        json={"hint": "Retest the auth bypass endpoint", "clear_emergency_stop": True},
    )
    assert r_reopen.status_code == 200, r_reopen.text
    assert r_reopen.json()["status"] == "running"
    assert t_comp["id"] in mgr.notified

    async def _hint_intents(session):
        return list(
            (
                await session.execute(
                    select(Intent).where(Intent.engagement_id == t_comp["id"])
                )
            ).scalars().all()
        )

    hints = await run_read_tx(sf, _hint_intents)
    assert len(hints) == 1
    assert hints[0].status == "queued" and hints[0].priority == 6 and hints[0].max_attempts == 2
    assert hints[0].metadata_json.get("operator_hint") is True

    # Missing task -> 404 task_not_found envelope; manager 409 APIError passes through.
    assert (await client.post("/api/tasks/nonexistent-id/start")).status_code == 404
    assert (await client.get("/api/tasks/nonexistent-id")).status_code == 404
    assert (await client.patch("/api/tasks/nonexistent-id", json={"name": "x"})).status_code == 404

    # Manager APIError(409 emergency_stop_active) passes through as 409 envelope on resume.
    t_estop = await _create_task(client, "Estop passthrough")
    tid_e = t_estop["id"]
    assert (await client.post(f"/api/tasks/{tid_e}/emergency-stop")).status_code == 200
    r_blocked = await client.post(f"/api/tasks/{tid_e}/resume")
    assert r_blocked.status_code == 409 and r_blocked.json()["error"]["code"] == "emergency_stop_active"
    r_cleared = await client.post(f"/api/tasks/{tid_e}/resume", json={"clear_emergency_stop": True})
    assert r_cleared.status_code == 200 and r_cleared.json()["policy_stopped"] is False

    # Global emergency stop shortcuts.
    ge = await client.post("/api/emergency-stop")
    assert ge.status_code == 200 and ge.json()["emergency_stop"] is True
    gc = await client.post("/api/emergency-stop/clear")
    assert gc.status_code == 200 and gc.json()["emergency_stop"] is False


@pytest.mark.asyncio
async def test_historical_lifecycle_control_apis_reject_before_manager(env):
    client, sf, mgr, _, _ = env
    task = await _create_task(client, "Historical controls")
    task_id = task["id"]

    async def _readiness(task_id, *, provision=False, live=False):
        mgr.calls.append(("execution_readiness", {"task_id": task_id, "provision": provision, "live": live}))
        return {"ready": True, "task_id": task_id}

    mgr.execution_readiness = _readiness

    async def _set_state(status, archived_at=None):
        async def _tx(session):
            row = await session.get(Engagement, task_id)
            row.status = status
            row.archived_at = archived_at
            await session.flush()
            return row.state_version

        return await run_write_tx(sf, _tx)

    for status in ("completed", "failed", "archived", "stopped"):
        state_version = await _set_state(status)
        mgr.calls.clear()
        provisioning = await client.post(f"/api/tasks/{task_id}/execution/readiness", json={})
        assert provisioning.status_code == 409
        assert provisioning.json()["error"]["code"] == "task_read_only"
        assert mgr.calls == []

        passive = await client.get(f"/api/tasks/{task_id}/execution/readiness")
        assert passive.status_code == 200
        assert passive.json()["ready"] is True
        mgr.calls.clear()

        emergency = await client.post(f"/api/tasks/{task_id}/emergency-stop", json={})
        assert emergency.status_code == 409
        assert emergency.json()["error"]["code"] == "task_read_only"
        if status != "stopped":
            stop = await client.post(f"/api/tasks/{task_id}/stop", json={})
            assert stop.status_code == 409
            assert stop.json()["error"]["code"] == "task_read_only"
        assert mgr.calls == []
        row = await run_read_tx(sf, lambda s: s.get(Engagement, task_id))
        assert row.state_version == state_version

    state_version = await _set_state("running", datetime.now(timezone.utc))
    for action in ("start", "pause", "resume", "stop", "emergency-stop", "execution/readiness"):
        mgr.calls.clear()
        response = await client.post(f"/api/tasks/{task_id}/{action}", json={})
        assert response.status_code == 409, (action, response.text)
        assert response.json()["error"]["code"] == "task_read_only"
        assert mgr.calls == []
    row = await run_read_tx(sf, lambda s: s.get(Engagement, task_id))
    assert row.state_version == state_version


@pytest.mark.asyncio
async def test_list_filters_pagination_archive_and_delete_purge(env):
    client, sf, _, _, tmp_path = env
    t1 = await _create_task(client, "Alpha scanner", company="AcmeCorp")
    t2 = await _create_task(client, "Beta recon", company="BetaCorp", mode="recon")
    t3 = await _create_task(client, "Gamma web", company="AcmeCorp")

    # Default list excludes archived, returns paginated envelope with computed fields.
    r_list = await client.get("/api/tasks", params={"limit": 2, "offset": 0})
    assert r_list.status_code == 200
    body = r_list.json()
    assert set(body.keys()) == {"items", "total", "limit", "offset"}
    assert body["total"] == 3 and body["limit"] == 2 and body["offset"] == 0 and len(body["items"]) == 2
    assert body["items"][0]["coverage"].keys() == {"tested", "total", "pct"}

    # Status comma filter, q escaped search, company filter, sort whitelist.
    r_st = await client.get("/api/tasks", params={"status": "draft,running"})
    assert r_st.json()["total"] == 3
    r_q = await client.get("/api/tasks", params={"q": "alpha"})
    assert r_q.json()["total"] == 1 and r_q.json()["items"][0]["id"] == t1["id"]
    # LIKE wildcard escaping: '%' must not match everything.
    r_pct = await client.get("/api/tasks", params={"q": "%"})
    assert r_pct.json()["total"] == 0
    r_co = await client.get("/api/tasks", params={"company": "AcmeCorp"})
    assert r_co.json()["total"] == 2
    r_sort = await client.get("/api/tasks", params={"sort": "-name"})
    names = [i["name"] for i in r_sort.json()["items"]]
    assert names == sorted(names, reverse=True)
    r_bad_sort = await client.get("/api/tasks", params={"sort": "DROP TABLE engagements"})
    assert r_bad_sort.status_code == 200 and r_bad_sort.json()["total"] == 3

    # Soft delete via DELETE purge=False -> archived excluded from default list.
    wrong = await client.request("DELETE", f"/api/tasks/{t1['id']}", json={"confirm_name": "Wrong name"})
    assert wrong.status_code == 400 and wrong.json()["error"]["code"] == "confirm_name_mismatch"
    assert (await client.get(f"/api/tasks/{t1['id']}")).status_code == 200

    soft = await client.request("DELETE", f"/api/tasks/{t1['id']}", json={"confirm_name": t1["name"]})
    assert soft.status_code == 200 and soft.json() == {"deleted": False, "archived": True, "id": t1["id"]}
    assert (await client.get("/api/tasks")).json()["total"] == 2
    arch = await client.get("/api/tasks", params={"archived": True})
    assert arch.json()["total"] == 1 and arch.json()["items"][0]["id"] == t1["id"]
    assert (await client.get(f"/api/tasks/{t1['id']}")).status_code == 200

    # Running task cannot be deleted -> 409 task_running.
    await client.post(f"/api/tasks/{t2['id']}/start")
    r_run_del = await client.request("DELETE", f"/api/tasks/{t2['id']}", json={"confirm_name": t2["name"]})
    assert r_run_del.status_code == 409 and r_run_del.json()["error"]["code"] == "task_running"
    await client.post(f"/api/tasks/{t2['id']}/stop")

    # Purge t3 with rich child graph + findings retained or deleted cleanly; verify PRAGMA foreign_key_check empty.
    from mendicant.db.models import Finding

    async def _seed_children(session):
        g = Goal(engagement_id=t3["id"], title="Goal 1", status="active", completion_criteria={})
        session.add(g)
        await session.flush()
        it = Intent(engagement_id=t3["id"], goal_id=g.id, instruction="Scan", status="queued")
        session.add(it)
        await session.flush()
        session.add_all([
            Fact(engagement_id=t3["id"], statement="Port open", metadata_json={}, source_intent_id=it.id),
            TaskPlan(engagement_id=t3["id"], step_key="s1", position=0, title="Step", status="pending"),
            ToolApproval(engagement_id=t3["id"], intent_id=it.id, tool_name="nmap", args={"t": 1}, status="pending"),
            ToolExecution(tool_name="nmap", args={}, engagement_id=t3["id"], intent_id=it.id),
            WorkerRuntime(engagement_id=t3["id"], worker_id="w-1", status="idle", updated_at=datetime.now(timezone.utc)),
        ])
        f = Finding(engagement_id=t3["id"], title="Cand", severity="low", status="candidate")
        session.add(f)

    await run_write_tx(sf, _seed_children)
    ws_base = tmp_path / "workspaces"
    ws_a = ws_base / t3["id"]
    ws_b = ws_base / "other-task-dir"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    (ws_a / "out.txt").write_text("task a", encoding="utf-8")
    (ws_b / "keep.txt").write_text("other", encoding="utf-8")
    (ws_base / "sentinel.txt").write_text("root", encoding="utf-8")

    purged = await client.request(
        "DELETE",
        f"/api/tasks/{t3['id']}",
        json={
            "confirm_name": t3["name"],
            "purge": True,
            "delete_findings": True,
            "delete_workspace": True,
        },
    )
    assert purged.status_code == 200 and purged.json() == {"deleted": True, "archived": False, "id": t3["id"]}
    assert (await client.get(f"/api/tasks/{t3['id']}")).status_code == 404
    assert not ws_a.exists()
    assert ws_b.is_dir() and (ws_base / "sentinel.txt").is_file() and ws_base.is_dir()

    # t3 hard-deleted, t1 archived (excluded), t2 active -> total 1.
    assert (await client.get("/api/tasks")).json()["total"] == 1

    async def _fk_and_audit(session):
        fk_rows = (await session.execute(select(func.count()).select_from(Engagement).where(Engagement.id == t3["id"]))).scalar_one()
        audit_rows = (await session.execute(select(func.count()).select_from(AuditLog).where(AuditLog.target_id == t3["id"], AuditLog.action == "task.deleted"))).scalar_one()
        orphan_intents = (await session.execute(select(func.count()).select_from(Intent).where(Intent.engagement_id == t3["id"]))).scalar_one()
        return fk_rows, audit_rows, orphan_intents

    eng_cnt, audit_cnt, intent_cnt = await run_read_tx(sf, _fk_and_audit)
    assert eng_cnt == 0 and audit_cnt == 1 and intent_cnt == 0

    engine = sf.kw["bind"]
    async with engine.connect() as conn:
        violations = (await conn.exec_driver_sql("PRAGMA foreign_key_check")).fetchall()
        assert violations == [], violations


@pytest.mark.asyncio
async def test_scope_endpoints_real_policy_center_and_invalidation(env):
    client, sf, mgr, _, _ = env
    t = await _create_task(client, "Scope task", scope={"allowed_networks": ["10.10.1.0/24"]})
    tid = t["id"]
    pc = PolicyCenter(validate_scope_payload({"allowed_networks": ["10.10.1.0/24"]}), revision=1)
    assert pc.scope.allows("10.10.1.50") is True
    dummy_engine = types.SimpleNamespace(policy_center=pc)
    mgr.engines[tid] = dummy_engine

    # Fake manager without .engines must also work (safe getattr).
    class BareMgr:
        pass

    mgr_bare = BareMgr()
    mgr_bare.sf = sf

    # GET scope.
    r_get = await client.get(f"/api/tasks/{tid}/scope")
    assert r_get.status_code == 200 and r_get.json()["policy_revision"] == 1

    # Seed pending approval at revision 1.
    async def _seed_ap(session):
        ap = ToolApproval(
            engagement_id=tid,
            tool_name="nmap",
            args={"target": "10.10.1.50"},
            policy_revision=1,
            status="pending",
        )
        session.add(ap)
        await session.flush()
        return ap.id

    ap_id = await run_write_tx(sf, _seed_ap)
    sv_before = t["state_version"]

    r_put = await client.put(
        f"/api/tasks/{tid}/scope",
        json={"scope": {"allowed_networks": ["10.10.2.0/24"]}, "expected_state_version": sv_before},
    )
    assert r_put.status_code == 200, r_put.text
    body = r_put.json()
    assert body["applied"] is True and body["policy_revision"] == 2 and body["invalidated_approvals"] == 1
    assert set(body.keys()) == {"applied", "policy_revision", "invalidated_approvals", "state_version"}

    assert pc.revision == 2
    assert pc.scope.allows("10.10.2.77") is True and pc.scope.allows("10.10.1.50") is False

    async def _check_ap_and_events(session):
        ap_status = await session.get(ToolApproval, ap_id)
        ev_kinds = list((await session.execute(select(ActivityEvent.kind).where(ActivityEvent.engagement_id == tid))).scalars().all())
        audits = list((await session.execute(select(AuditLog.action).where(AuditLog.target_id == tid))).scalars().all())
        return ap_status.status if ap_status else None, ev_kinds, audits

    ap_status, ev_kinds, audits = await run_read_tx(sf, _check_ap_and_events)
    assert ap_status == "rejected"
    assert "task.scope_updated" in ev_kinds and "approval.decided" in ev_kinds
    assert "task.scope_updated" in audits

    # Stale expected_state_version -> 409.
    stale = await client.put(
        f"/api/tasks/{tid}/scope",
        json={"scope": {"allowed_networks": ["10.10.3.0/24"]}, "expected_state_version": sv_before},
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "state_version_conflict"
    assert stale.json()["error"]["details"]["current_state_version"] == body["state_version"]

    # Bad window -> 400 invalid_scope_window and scope unchanged.
    now = datetime.now(timezone.utc)
    bad_win = await client.put(
        f"/api/tasks/{tid}/scope",
        json={"scope": {"starts_at": now.isoformat(), "ends_at": (now - timedelta(minutes=5)).isoformat()}},
    )
    assert bad_win.status_code == 400 and bad_win.json()["error"]["code"] in ("invalid_scope", "invalid_scope_window")
    assert (await client.get(f"/api/tasks/{tid}/scope")).json()["scope"]["allowed_networks"] == ["10.10.2.0/24"]

    # Missing scope key -> 400 invalid_scope.
    assert (await client.put(f"/api/tasks/{tid}/scope", json={})).status_code == 400
    # Unknown task -> 404.
    assert (await client.put("/api/tasks/missing-task/scope", json={"scope": {}})).status_code == 404

    # Bare manager without engines attribute -> scope update still works via SQL tx.
    app2 = _make_app(sf, mgr_bare)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as c2:
        r2 = await c2.put(f"/api/tasks/{tid}/scope", json={"scope": {"allowed_domains": ["ok.example.com"]}})
        assert r2.status_code == 200 and r2.json()["applied"] is True


@pytest.mark.asyncio
async def test_overview_workers_and_serialization_counts(env):
    client, sf, mgr, _, _ = env
    t = await _create_task(client, "Overview task", token_budget=100000)
    tid = t["id"]
    now = datetime.now(timezone.utc)

    async def _seed(session):
        s_row = await session.get(Engagement, tid)
        s_row.tokens_used = 1234
        s_row.cost_usd = 1.25
        s_row.policy_stopped = True
        goals = [Goal(engagement_id=tid, title=f"Goal {i}", status="active", completion_criteria={}, position=i) for i in range(3)]
        session.add_all(goals)
        await session.flush()
        session.add_all([
            Intent(engagement_id=tid, goal_id=goals[0].id, instruction="i1", status="queued"),
            Intent(engagement_id=tid, goal_id=goals[0].id, instruction="i2", status="running"),
            Intent(engagement_id=tid, goal_id=goals[1].id, instruction="i3", status="interrupted"),
            Intent(engagement_id=tid, goal_id=goals[1].id, instruction="i4", status="failed"),
            Intent(engagement_id=tid, goal_id=goals[2].id, instruction="i5", status="completed"),
            TaskPlan(engagement_id=tid, step_key="p1", position=0, title="Plan step 1", status="pending"),
            Fact(engagement_id=tid, statement="Fact active", metadata_json={}),
            Fact(engagement_id=tid, statement="Fact retracted", metadata_json={}, retracted_at=now),
            WorkerRuntime(engagement_id=tid, worker_id="w-1", status="executing", completed_count=2, updated_at=now),
            WorkerRuntime(engagement_id=tid, worker_id="w-2", status="idle", completed_count=1, updated_at=now),
            WorkerRuntime(engagement_id=tid, worker_id="w-3", status="stopped", updated_at=now),
        ])

    await run_write_tx(sf, _seed)
    detail = await client.get(f"/api/tasks/{tid}")
    assert detail.status_code == 200
    d = detail.json()
    assert d["active_runs"] == {"running_intents": 1, "queued_intents": 1, "active_chat_runs": 0}
    assert d["active_workers"] == 2  # executing + idle (stopped excluded)
    assert d["policy_stopped"] is True

    ov = await client.get(f"/api/tasks/{tid}/overview")
    assert ov.status_code == 200
    o = ov.json()
    for key in ("coverage", "goals", "active_intents", "task_plans", "plan", "facts", "recent_facts", "budget", "sandbox", "queue_counts", "queue", "workers", "emergency_stop", "policy_revision", "state_version"):
        assert key in o, key
    assert len(o["goals"]) == 3 and len(o["active_intents"]) == 2
    assert len(o["task_plans"]) == 1 and o["task_plans"] == o["plan"]
    assert len(o["facts"]) == 1 and o["facts"] == o["recent_facts"]
    assert o["coverage"]["tested"] == o["coverage"]["tested_count"]
    assert o["queue_counts"] == {"queued": 1, "running": 1, "interrupted": 1, "failed": 1, "completed": 1}
    assert o["queue"] == o["queue_counts"]
    assert o["budget"]["tokens_used"] == 1234 and o["budget"]["token_budget"] == 100000 and o["budget"]["cost_usd"] == 1.25
    assert o["emergency_stop"] is True and len(o["workers"]) == 3

    w = await client.get(f"/api/tasks/{tid}/workers")
    assert w.status_code == 200 and w.json()["total"] == 3 and len(w.json()["items"]) == 3
    # Merge live engine worker_states safely.
    mgr.engines[tid] = types.SimpleNamespace(worker_states={"w-4": {"status": "claiming"}, "w-1": {"status": "idle"}})
    w2 = await client.get(f"/api/tasks/{tid}/workers")
    assert w2.json()["total"] == 4
    assert (await client.get("/api/tasks/missing/overview")).status_code == 404
    assert (await client.get("/api/tasks/missing/workers")).status_code == 404

    # findings_counts verified-only severity buckets and candidate counts.
    from mendicant.db.models import Finding

    async def _seed_findings(session):
        for sev, st in (("critical", "verified"), ("critical", "candidate"), ("high", "verified"), ("low", "retracted"), ("medium", "candidate")):
            session.add(Finding(engagement_id=tid, title=f"{sev}-{st}", severity=sev, status=st))

    await run_write_tx(sf, _seed_findings)
    fc = (await client.get(f"/api/tasks/{tid}")).json()["findings_counts"]
    assert fc == {"critical": 1, "high": 1, "medium": 0, "low": 0, "candidate": 2, "verified": 2}
    listed = await client.get("/api/tasks", params={"status": "draft"})
    match = next(i for i in listed.json()["items"] if i["id"] == tid)
    assert match["findings_counts"] == fc and match["active_workers"] == 2


def test_serialize_task_helper_defaults():
    row = Engagement(
        id="t-x",
        name="Helper",
        status="draft",
        mode="guided",
        scope_json={"allowed_domains": ["a.example"]},
        config_json={"autonomy_acknowledged": False},
        policy_revision=1,
        policy_stopped=False,
        state_version=0,
        concurrency=3,
        network_mode="bridge_egress",
        tokens_used=0,
    )
    d = serialize_task(row)
    assert d["id"] == "t-x" and d["scope"] == {"allowed_domains": ["a.example"]}
    assert d["coverage"] == {"tested": 0, "total": 0, "pct": 0.0}
    # Also maps Track 2 coverage keys when passed directly.
    d2 = serialize_task(row, coverage={"tested_count": 2, "in_scope_total": 4, "coverage_pct": 50.0})
    assert d2["coverage"] == {"tested": 2, "total": 4, "pct": 50.0}


@pytest.mark.asyncio
async def test_get_task_manager_lazy_and_cache(tmp_path, monkeypatch):
    # Fake module injected into sys.modules so lazy import never requires W2-A on this branch.
    import sys

    created = []

    class _FakeMgrCls:
        def __init__(self, sf, **kwargs):
            self.sf = sf
            self.kwargs = kwargs
            created.append(self)

    monkeypatch.setitem(sys.modules, "mendicant.engine.manager", types.SimpleNamespace(TaskManager=_FakeMgrCls))
    url = await fresh_migrated_db(tmp_path, "lazy.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        app = FastAPI()
        app.state.session_factory = sf
        app.state.llm_pool = "pool-sentinel"
        app.state.allow_local_executor = True
        req = types.SimpleNamespace(app=app)
        m1 = get_task_manager(req)
        m2 = get_task_manager(req)
        assert m1 is m2 and len(created) == 1
        assert app.state.task_manager is m1
        assert m1.kwargs["pool"] == "pool-sentinel" and m1.kwargs["dev_local_executor"] is True
        assert "tool_runtime" in m1.kwargs and "mcp_manager" in m1.kwargs
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["tasks_first", "graphs_first"])
async def test_route_non_collision_with_all_wave1_routers(tmp_path, order):
    url = await fresh_migrated_db(tmp_path, f"routes_{order}.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    mgr = FakeTaskManager(sf)
    try:
        async def _seed(session):
            e = Engagement(
                name="Route task",
                status="draft",
                scope_json={"allowed_domains": ["r.example.com"]},
                config_json={},
            )
            session.add(e)
            await session.flush()
            g = Goal(engagement_id=e.id, title="Track2 goal", status="active", completion_criteria={})
            session.add(g)
            await session.flush()
            return e.id, g.id

        tid, gid = await run_write_tx(sf, _seed)
        if order == "tasks_first":
            ordering = [
                graphs.router,
                assets.router,
                findings.router,
                approvals.router,
                mcp_tools.router,
                traffic_read.router,
                tasks_router_mod.router,
            ]
        else:
            ordering = [
                tasks_router_mod.router,
                graphs.router,
                assets.router,
                findings.router,
                approvals.router,
                mcp_tools.router,
                traffic_read.router,
            ]
        app = FastAPI()
        app.state.session_factory = sf
        app.state.task_manager = mgr
        register_error_handlers(app)
        for r in ordering:
            app.include_router(r)

        pairs: list[tuple[str, str]] = []
        for route in app.routes:
            methods = getattr(route, "methods", None)
            path = getattr(route, "path", None)
            if methods and path:
                for m in methods:
                    if m in ("HEAD", "OPTIONS"):
                        continue
                    pairs.append((m, path))
        assert len(pairs) == len(set(pairs)), [p for p in pairs if pairs.count(p) > 1]
        paths = app.openapi()["paths"]
        assert "/api/tasks/{task_id}/overview" in paths
        assert "/api/tasks/{task_id}/graph/exploration" in paths

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Track 2 endpoints still hit Track 2 handlers (graph dict shape, goal list shape).
            eg = await client.get(f"/api/tasks/{tid}/graph/exploration")
            assert eg.status_code == 200 and "nodes" in eg.json() and "edges" in eg.json()
            gl = await client.get(f"/api/tasks/{tid}/goals")
            assert gl.status_code == 200 and gl.json()["items"][0]["id"] == gid
            fl = await client.get(f"/api/tasks/{tid}/facts")
            assert fl.status_code == 200 and "items" in fl.json()
            # Our endpoints hit our handlers.
            ov = await client.get(f"/api/tasks/{tid}/overview")
            assert ov.status_code == 200 and "queue_counts" in ov.json()
            det = await client.get(f"/api/tasks/{tid}")
            assert det.status_code == 200 and det.json()["name"] == "Route task"
            st = await client.post(f"/api/tasks/{tid}/start")
            assert st.status_code == 200 and st.json()["status"] == "running"
    finally:
        await engine.dispose()
