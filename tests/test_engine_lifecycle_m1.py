"""W2-A TaskManager/TaskEngine lifecycle, emergency stop, caps, budget, and completion tests."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import func, select

from mendicant.api.errors import APIError
from mendicant.db.models import (
    ActivityEvent,
    AppSetting,
    AuditLog,
    Engagement,
    EngagementAsset,
    Goal,
    Intent,
    LLMProfile,
    ToolApproval,
    WorkerRuntime,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.engine import TaskEngine
from mendicant.engine.manager import TaskManager
from mendicant.engine.scope_ops import apply_task_scope_change, validate_scope_payload
from mendicant.graphs.exploration import create_fact
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.types import ToolInvocation
from mendicant.tools.policy_gate import PolicyGate
from mendicant.tools.runtime import RealToolRuntime
from tests.lab.vuln_lab import VulnerableLab
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "w2a-lifecycle-secret-0123456789ab")
    monkeypatch.setenv("MENDICANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    return tmp_path


async def _seed_profile(sf, pid: str, base_url: str, *, model: str = "mock-model", default: bool = True, max_concurrent: int = 8):
    async def _w(session):
        session.add(
            LLMProfile(
                id=pid,
                name=f"prof-{pid}",
                provider="custom",
                provider_type="openai_compatible",
                protocol="openai",
                model=model,
                base_url=base_url,
                is_default=default,
                enabled=True,
                max_concurrent=max_concurrent,
                context_window_k=32,
                max_tokens=2048,
                timeout_s=15.0,
            )
        )

    await run_write_tx(sf, _w)


async def _seed_eng(
    sf,
    *,
    eid: str | None = None,
    scope: dict | None = None,
    config: dict | None = None,
    mode: str = "guided",
    concurrency: int = 2,
    status: str = "draft",
    policy_stopped: bool = False,
    token_budget: int | None = None,
) -> str:
    eid = eid or str(uuid.uuid4())

    async def _w(session):
        session.add(
            Engagement(
                id=eid,
                name=f"Lifecycle {eid[:8]}",
                status=status,
                objective="Authorized lifecycle verification",
                mode=mode,
                concurrency=concurrency,
                scope_json=scope if scope is not None else {"allowed_networks": ["127.0.0.1/32"]},
                config_json=config or {},
                policy_stopped=policy_stopped,
                token_budget=token_budget,
            )
        )

    await run_write_tx(sf, _w)
    return eid


async def _seed_goal(sf, eid: str, title: str = "Assess perimeter and services") -> str:
    gid = str(uuid.uuid4())

    async def _w(session):
        session.add(
            Goal(
                id=gid,
                engagement_id=eid,
                title=title,
                description=title,
                status="active",
                completion_criteria=["Evidence and facts recorded"],
                priority=5,
                position=0,
            )
        )

    await run_write_tx(sf, _w)
    return gid


async def _poll_until(pred, *, timeout_s: float = 20.0, interval: float = 0.05) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = await pred()
        if val:
            return val
        await asyncio.sleep(interval)
    raise AssertionError(f"condition not met within {timeout_s}s")


def _make_mgr(sf, pool, **kw) -> TaskManager:
    kw.setdefault("tool_runtime", RealToolRuntime(sf, allow_local_executor=True))
    kw.setdefault("dev_local_executor", True)
    return TaskManager(sf, pool=pool, **kw)


def _planner_json(payload: dict) -> dict:
    return {"content": json.dumps(payload)}


def _empty_planner() -> dict:
    return {"think_summary": "idle", "plan_updates": [], "emit_intents": [], "prove_goals": []}


def _planner_ctx(body: dict) -> dict:
    users = [m for m in body["messages"] if m["role"] == "user"]
    return json.loads(users[-1]["content"])


async def _db_eng_row(sf, eid: str) -> Engagement:
    async def _q(session):
        row = await session.get(Engagement, eid)
        _ = (row.status, row.status_reason, row.state_version, row.policy_stopped, row.policy_revision, row.concurrency)
        return row

    return await run_read_tx(sf, _q)


async def _event_count(sf, eid: str | None, kind: str, pred=None) -> int:
    async def _q(session):
        stmt = select(ActivityEvent).where(ActivityEvent.kind == kind)
        if eid is not None:
            stmt = stmt.where(ActivityEvent.engagement_id == eid)
        rows = list((await session.execute(stmt)).scalars().all())
        if pred is not None:
            rows = [r for r in rows if pred(r.payload or {})]
        return len(rows)

    return await run_read_tx(sf, _q)


async def test_start_task_validation_error_codes(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        # No LLM profile yet -> llm_profile_required first after scope validation.
        t_no_prof = await _seed_eng(session_factory)
        with pytest.raises(Exception) as ei_no_prof:
            await mgr.start_task(t_no_prof)
        assert getattr(ei_no_prof.value, "status_code", None) == 400
        assert getattr(ei_no_prof.value, "code", None) == "llm_profile_required"

        # Empty scope {} -> scope_required even with profile present.
        await _seed_profile(session_factory, "prof-val", srv.base_url)

        async def _add_prof_check():
            await pool.reload_from_db()

        await _add_prof_check()
        t_empty = await _seed_eng(session_factory, scope={})
        with pytest.raises(Exception) as ei_scope:
            await mgr.start_task(t_empty)
        assert getattr(ei_scope.value, "status_code", None) == 400
        assert getattr(ei_scope.value, "code", None) == "scope_required"
        assert (await _db_eng_row(session_factory, t_empty)).status == "draft"

        # 0.0.0.0/0 rejected by scope validation and start_task.
        with pytest.raises(Exception) as ei_cidr:
            validate_scope_payload({"allowed_networks": ["0.0.0.0/0"]})
        assert getattr(ei_cidr.value, "status_code", None) == 400 and getattr(ei_cidr.value, "code", None) == "invalid_scope"

        t_wild = await _seed_eng(session_factory, scope={"allowed_networks": ["0.0.0.0/0"]})
        with pytest.raises(Exception) as ei_wild:
            await mgr.start_task(t_wild)
        assert getattr(ei_wild.value, "status_code", None) == 400
        assert getattr(ei_wild.value, "code", None) in ("invalid_scope", "scope_required")

        # policy_stopped task start rejected with emergency_stop_active.
        t_ps = await _seed_eng(session_factory, policy_stopped=True)
        with pytest.raises(Exception) as ei_ps:
            await mgr.start_task(t_ps)
        assert getattr(ei_ps.value, "status_code", None) == 409
        assert getattr(ei_ps.value, "code", None) == "emergency_stop_active"

        # Unknown task -> 404 task_not_found.
        with pytest.raises(Exception) as ei_404:
            await mgr.start_task("missing-task-id")
        assert getattr(ei_404.value, "status_code", None) == 404
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_optimistic_concurrent_start_and_idempotent_double_start(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-opt", srv.base_url)
        srv.responder = lambda protocol, body: (
            _planner_json(_empty_planner()) if not body.get("tools") else {"content": "ok"}
        )
        eid = await _seed_eng(session_factory, concurrency=2)
        await _seed_goal(session_factory, eid)
        row0 = await _db_eng_row(session_factory, eid)
        sv0 = int(row0.state_version)

        results = await asyncio.gather(
            mgr.start_task(eid, expected_state_version=sv0),
            mgr.start_task(eid, expected_state_version=sv0),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, dict)]
        conflicts = [r for r in results if isinstance(r, Exception)]
        assert len(successes) == 1 and len(conflicts) == 1
        assert successes[0]["status"] == "running"
        err = conflicts[0]
        assert getattr(err, "status_code", None) == 409 and getattr(err, "code", None) == "state_version_conflict"
        assert err.details.get("current_state_version") == sv0 + 1
        assert err.details.get("state_version") == sv0 + 1
        assert "current_status" in err.details
        assert int((await _db_eng_row(session_factory, eid)).state_version) == sv0 + 1

        # Double start without expected version while running is idempotent and never spawns a second engine.
        again = await asyncio.gather(mgr.start_task(eid), mgr.start_task(eid))
        assert all(r["status"] == "running" for r in again)
        assert list(mgr.engines.keys()) == [eid]
        eng = mgr.engines[eid]
        assert isinstance(eng, TaskEngine)
        assert len(eng.worker_tasks) == 2 and all(not t.done() for t in eng.worker_tasks)
        assert eng.planner_task is not None and not eng.planner_task.done()
        assert eng.concurrency == 2 and eng.concurrency_target == 2

        async def _has_two_wr_rows() -> bool:
            async def _wr_count(session):
                rows = list((await session.execute(select(WorkerRuntime).where(WorkerRuntime.engagement_id == eid))).scalars().all())
                return len({r.worker_id for r in rows})

            return (await run_read_tx(session_factory, _wr_count)) == 2

        await _poll_until(_has_two_wr_rows, timeout_s=5.0)
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_pause_resume_stop_idempotency_and_never_requeue_interrupted(session_factory, test_env):
    lab = VulnerableLab()
    lab.start()
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    slow = {"on": False}
    try:
        await _seed_profile(session_factory, "prof-prs", srv.base_url, max_concurrent=8)
        eid = await _seed_eng(
            session_factory,
            concurrency=2,
            config={"planner_debounce_s": 0.1, "planner_fallback_tick_s": 30.0},
        )
        await _seed_goal(session_factory, eid)

        def responder(protocol, body):
            if not body.get("tools"):
                ctx = _planner_ctx(body)
                if (ctx["open_intent_count"] + ctx["running_intent_count"]) < 2:
                    n = int(ctx["intents_total_count"])
                    gid = ctx["goals"][0]["id"]
                    return _planner_json(
                        {
                            "think_summary": "keep queue busy",
                            "plan_updates": [],
                            "emit_intents": [
                                {
                                    "instruction": f"WORK {n}-{k} http://127.0.0.1:{lab.port}/search?q=it{n}-{k}",
                                    "priority": 5,
                                    "goal_id": gid,
                                }
                                for k in range(2)
                            ],
                            "prove_goals": [],
                        }
                    )
                return _planner_json(_empty_planner())

            first_u = next((m["content"] for m in body["messages"] if m["role"] == "user"), "")
            m = re.search(r"https?://[^\s]+", first_u)
            url = m.group(0) if m else f"{lab.base_url}/"
            stage = sum(1 for m_ in body["messages"] if m_.get("role") == "tool")
            if stage == 0:
                spec: dict[str, Any] = {"content": "", "tool_calls": [{"name": "http_request", "arguments": {"url": url, "method": "GET"}}]}
                if slow["on"]:
                    spec["__initial_delay_s"] = 0.8
                return spec
            return {"content": "work unit done"}

        srv.responder = responder
        await mgr.start_task(eid)

        async def _claim_count() -> int:
            return await _event_count(session_factory, eid, "intent.claimed")

        c0 = await _claim_count()
        await asyncio.sleep(0.6)
        c1 = await _claim_count()
        assert c1 > c0, f"expected active claims before pause, got {c0} -> {c1}"

        p1 = await mgr.pause_task(eid)
        assert p1["status"] == "paused"
        assert (await _db_eng_row(session_factory, eid)).status == "paused"
        eng = mgr.engines[eid]
        assert eng.pausing_event.is_set()
        sv_paused = p1["state_version"]
        p2 = await mgr.pause_task(eid)
        assert p2["status"] == "paused" and p2["state_version"] == sv_paused

        claims_at_pause = await _claim_count()
        await asyncio.sleep(0.8)
        assert await _claim_count() == claims_at_pause, "no new intent claims may happen while paused"

        r1 = await mgr.resume_task(eid)
        assert r1["status"] == "running" and not eng.pausing_event.is_set()

        async def _claims_advanced() -> bool:
            return (await _claim_count()) > claims_at_pause

        await _poll_until(_claims_advanced, timeout_s=5.0)

        # Turn on slow LLM so running intents exist at stop time.
        slow["on"] = True
        await _poll_until(lambda: _has_running_intent(session_factory, eid), timeout_s=5.0)
        running_ids = await _running_intent_ids(session_factory, eid)
        assert running_ids

        # Seed a fact to verify stop never deletes facts/findings.
        async def _seed_fact(session):
            f = await create_fact(session, engagement_id=eid, statement="Fact retained across stop", asset_ids=[])
            return f.id

        fid = await run_write_tx(session_factory, _seed_fact)
        handles = list(eng.worker_tasks) + ([eng.planner_task] if eng.planner_task is not None else [])
        s1 = await mgr.stop_task(eid)
        assert s1["status"] == "stopped" and s1["status_reason"] == "operator_stop"
        await asyncio.sleep(0.2)
        assert all(t.done() for t in handles), "all engine tasks must be done after stop"
        assert eid not in mgr.engines

        statuses_after_stop = await _statuses_for_intents(session_factory, running_ids)
        assert statuses_after_stop and all(st == "interrupted" for st in statuses_after_stop)
        assert await run_read_tx(session_factory, lambda s: _fact_exists(s, fid))
        assert await _running_intent_ids(session_factory, eid) == []

        sv_stopped = s1["state_version"]
        s2 = await mgr.stop_task(eid)
        assert s2["status"] == "stopped" and s2["state_version"] == sv_stopped

        # Resuming after stop starts a fresh engine and never auto-requeues interrupted intents.
        rr = await mgr.resume_task(eid)
        assert rr["status"] == "running"
        assert (await _statuses_for_intents(session_factory, running_ids)) == ["interrupted"] * len(running_ids)
        await mgr.stop_task(eid)
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()
        lab.stop()


async def test_archive_during_stop_preserves_error_and_cleans_sandbox(session_factory):
    eid = await _seed_eng(session_factory, status="running")
    mgr = _make_mgr(session_factory, None)
    original_emit = mgr._emit_status_tx
    cleanup_calls = []

    async def _archive_before_final(task_id, **kwargs):
        if kwargs.get("to_status") == "stopped":
            async def _archive(session):
                row = await session.get(Engagement, task_id)
                row.archived_at = datetime.now(timezone.utc)

            await run_write_tx(session_factory, _archive)
        return await original_emit(task_id, **kwargs)

    async def _cleanup(task_id):
        cleanup_calls.append(task_id)

    mgr._emit_status_tx = _archive_before_final
    mgr._sandbox_stop_quietly = _cleanup
    try:
        with pytest.raises(APIError) as stop_error:
            await mgr.stop_task(eid)
        assert stop_error.value.code == "task_read_only"
        assert cleanup_calls == [eid]

        for method in (mgr.start_task, mgr.pause_task, mgr.resume_task, mgr.stop_task):
            with pytest.raises(APIError) as archived_error:
                await method(eid)
            assert archived_error.value.code == "task_read_only"
        with pytest.raises(APIError) as emergency_error:
            await mgr.emergency_stop_task(eid)
        assert emergency_error.value.code == "task_read_only"
        assert eid not in mgr.emergency_flags
    finally:
        await mgr.aclose()


async def _has_running_intent(sf, eid: str) -> bool:
    ids = await _running_intent_ids(sf, eid)
    return bool(ids)


async def _running_intent_ids(sf, eid: str) -> list[str]:
    async def _q(session):
        return list(
            (await session.execute(select(Intent.id).where(Intent.engagement_id == eid, Intent.status == "running"))).scalars().all()
        )

    return await run_read_tx(sf, _q)


async def _statuses_for_intents(sf, iids: list[str]) -> list[str]:
    async def _q(session):
        rows = (await session.execute(select(Intent.status).where(Intent.id.in_(iids)))).scalars().all()
        return list(rows)

    return await run_read_tx(sf, _q)


async def _fact_exists(session, fid: str) -> bool:
    from mendicant.db.models import Fact

    return (await session.get(Fact, fid)) is not None


async def test_scope_change_live_policy_center_and_approval_invalidation(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-sc", srv.base_url)
        srv.responder = lambda protocol, body: (
            _planner_json(_empty_planner()) if not body.get("tools") else {"content": "ok"}
        )
        eid = await _seed_eng(session_factory, concurrency=1)
        await _seed_goal(session_factory, eid)
        await mgr.start_task(eid)
        eng = mgr.engines[eid]
        old_rev = eng.policy_center.revision

        ap = await mgr.approval_service.request_approval(
            engagement_id=eid,
            intent_id=None,
            tool_name="http_request",
            args={"url": "http://127.0.0.1:9999/probe"},
            safety_class="high_impact",
            policy_revision=old_rev,
        )
        assert ap.status == "pending"

        res = await apply_task_scope_change(
            session_factory,
            eid,
            {"allowed_networks": ["127.0.0.2/32"]},
            policy_center=eng.policy_center,
            actor="operator",
        )
        assert res["applied"] is True
        assert res["policy_revision"] == old_rev + 1
        assert res["invalidated_approvals"] == 1

        assert eng.policy_center.revision == old_rev + 1
        assert eng.policy_center.scope.allows("127.0.0.2") is True
        assert eng.policy_center.scope.allows("127.0.0.1") is False

        async def _ap_row(session):
            return await session.get(ToolApproval, ap.id)

        ap_after = await run_read_tx(session_factory, _ap_row)
        assert ap_after.status == "rejected"
        assert await _event_count(session_factory, eid, "approval.decided", lambda p: p.get("approval_id") == ap.id and p.get("decision") == "rejected") == 1
        assert await _event_count(session_factory, eid, "task.scope_updated") == 1

        async def _audit_rows(session):
            return list((await session.execute(select(AuditLog).where(AuditLog.action == "task.scope_updated"))).scalars().all())

        assert len(await run_read_tx(session_factory, _audit_rows)) >= 1

        cur_sv = (await _db_eng_row(session_factory, eid)).state_version
        with pytest.raises(Exception) as ei_stale:
            await apply_task_scope_change(
                session_factory,
                eid,
                {"allowed_networks": ["127.0.0.3/32"]},
                policy_center=eng.policy_center,
                expected_state_version=cur_sv + 50,
            )
        assert getattr(ei_stale.value, "status_code", None) == 409
        assert eng.policy_center.scope.allows("127.0.0.2") is True

        # Manager delegation method also works and updates live policy center.
        res2 = await mgr.update_task_scope(eid, {"allowed_networks": ["127.0.0.1/32"]})
        assert res2["applied"] is True and eng.policy_center.scope.allows("127.0.0.1") is True
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_emergency_stop_synchronous_flag_timing_and_clear_resume(session_factory, test_env, monkeypatch):
    lab = VulnerableLab()
    lab.start()
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    import mendicant.engine.manager as manager_mod

    orig_run_write_tx = manager_mod.run_write_tx
    flag_seen_at_db: list[bool] = []
    armed = {"on": False}

    async def _wrapped_wtx(sf, fn, **kwargs):
        if armed["on"] and not flag_seen_at_db:
            engine_ref = mgr.engines.get(eid)
            flag_seen_at_db.append(bool(engine_ref and engine_ref.policy_center.emergency_stop))
        return await orig_run_write_tx(sf, fn, **kwargs)

    try:
        await _seed_profile(session_factory, "prof-em", srv.base_url, max_concurrent=4)
        eid = await _seed_eng(session_factory, concurrency=1)
        iid = str(uuid.uuid4())

        async def _seed_goal_int(session):
            session.add(Goal(id=str(uuid.uuid4()), engagement_id=eid, title="EM goal", status="active", completion_criteria=[]))
            session.add(Intent(id=iid, engagement_id=eid, instruction="Slow running intent", status="queued", priority=5, max_attempts=1))

        await run_write_tx(session_factory, _seed_goal_int)

        def responder(protocol, body):
            if not body.get("tools"):
                return _planner_json(_empty_planner())
            return {"content": "slow done", "__initial_delay_s": 2.0}

        srv.responder = responder
        await mgr.start_task(eid)
        eng = mgr.engines[eid]
        await _poll_until(lambda: _is_intent_running(session_factory, iid), timeout_s=5.0)
        worker_handles = list(eng.worker_tasks)

        monkeypatch.setattr(manager_mod, "run_write_tx", _wrapped_wtx)
        armed["on"] = True
        t0 = time.perf_counter()
        res = await mgr.emergency_stop_task(eid, actor="operator")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        armed["on"] = False

        assert elapsed_ms < 1000.0, f"emergency stop took {elapsed_ms:.1f} ms"
        assert flag_seen_at_db == [True], "policy_center.emergency_stop must be True BEFORE first DB write"
        assert eng.policy_center.emergency_stop is True and eng.stop_event.is_set()
        assert res["status"] == "stopped" and res["policy_stopped"] is True

        db_row = await _db_eng_row(session_factory, eid)
        assert db_row.status == "stopped" and db_row.policy_stopped is True and db_row.status_reason == "emergency_stop"
        async def _ist(session):
            return (await session.get(Intent, iid)).status

        assert await run_read_tx(session_factory, _ist) == "interrupted"
        assert await _event_count(session_factory, eid, "policy.emergency_stop", lambda p: p.get("scope") == eid) >= 1
        await asyncio.sleep(0.1)
        assert all(t.done() for t in worker_handles)

        # PolicyGate and real ToolGate hard-block external tools while emergency stop set.
        dec = await PolicyGate(session_factory).evaluate(
            tool_name="http_request",
            args={"url": f"{lab.base_url}/api/items/1"},
            safety_class="active_recon",
            category="http",
            context=eng.policy_center.context_for(eid, None),
        )
        assert dec.allowed is False and dec.reason == "emergency_stop"
        gate_res = await mgr.tool_gate.invoke(
            ToolInvocation(id="em-1", name="http_request", arguments={"url": f"{lab.base_url}/api/items/1"}),
            context=eng.policy_center.context_for(eid, None),
            worker_id="w-em",
            actor="worker:w-em",
        )
        assert gate_res.is_error and "emergency_stop" in gate_res.content
        assert lab.hit_count("/api/items/1") == 0

        # Resume without clear flag -> 409 and policy_stopped unchanged.
        with pytest.raises(Exception) as ei_res:
            await mgr.resume_task(eid)
        assert getattr(ei_res.value, "status_code", None) == 409 and getattr(ei_res.value, "code", None) == "emergency_stop_active"
        assert (await _db_eng_row(session_factory, eid)).policy_stopped is True

        # Resume with explicit clear -> policy_stopped False, running, policy.stop_cleared event.
        rr = await mgr.resume_task(eid, clear_emergency_stop=True)
        assert rr["status"] == "running"
        db_row2 = await _db_eng_row(session_factory, eid)
        assert db_row2.policy_stopped is False and db_row2.status == "running"
        assert eng.policy_center.emergency_stop is False
        assert await _event_count(session_factory, eid, "policy.stop_cleared", lambda p: p.get("scope") == eid) >= 1
        await mgr.stop_task(eid)
    finally:
        monkeypatch.setattr(manager_mod, "run_write_tx", orig_run_write_tx)
        await mgr.aclose()
        await pool.aclose()
        srv.stop()
        lab.stop()


async def _is_intent_running(sf, iid: str) -> bool:
    async def _q(session):
        return (await session.get(Intent, iid)).status == "running"

    return await run_read_tx(sf, _q)


async def test_global_emergency_stop_and_clear_blocks_and_releases_starts(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-gem", srv.base_url)
        srv.responder = lambda protocol, body: (
            _planner_json(_empty_planner()) if not body.get("tools") else {"content": "ok"}
        )
        t_a = await _seed_eng(session_factory, concurrency=1)
        t_b = await _seed_eng(session_factory, concurrency=1)
        await _seed_goal(session_factory, t_a)
        await _seed_goal(session_factory, t_b)
        await mgr.start_task(t_a)
        eng_a = mgr.engines[t_a]

        res = await mgr.emergency_stop_all(actor="operator")
        assert res["emergency_stop"] is True and res["stopped_tasks"] >= 1
        assert eng_a.policy_center.emergency_stop is True

        async def _gs_setting(session):
            s = await session.get(AppSetting, "global_emergency_stop")
            return s.value_json if s is not None else None

        assert (await run_read_tx(session_factory, _gs_setting)).get("v") is True
        row_a = await _db_eng_row(session_factory, t_a)
        assert row_a.policy_stopped is True and row_a.status == "stopped" and row_a.status_reason == "emergency_stop"
        assert await _event_count(session_factory, None, "policy.emergency_stop", lambda p: p.get("scope") == "global") >= 1

        with pytest.raises(Exception) as ei_b:
            await mgr.start_task(t_b)
        assert getattr(ei_b.value, "status_code", None) == 409 and getattr(ei_b.value, "code", None) == "emergency_stop_active"
        with pytest.raises(Exception) as ei_a:
            await mgr.start_task(t_a)
        assert getattr(ei_a.value, "code", None) == "emergency_stop_active"

        cleared = await mgr.clear_global_emergency_stop()
        assert cleared["emergency_stop"] is False and cleared["cleared"] is True
        assert (await run_read_tx(session_factory, _gs_setting)).get("v") is False
        assert await _event_count(session_factory, None, "policy.stop_cleared", lambda p: p.get("scope") == "global") >= 1

        # Draft task B can start once global flag cleared; task A still needs explicit per-task clear.
        rb = await mgr.start_task(t_b)
        assert rb["status"] == "running"

        with pytest.raises(Exception) as ei_a2:
            await mgr.resume_task(t_a)
        assert getattr(ei_a2.value, "code", None) == "emergency_stop_active"
        # Single-active: t_b is running, so resuming t_a is rejected even with clear_emergency_stop.
        with pytest.raises(Exception) as ei_a_active:
            await mgr.resume_task(t_a, clear_emergency_stop=True)
        assert getattr(ei_a_active.value, "status_code", None) == 409
        assert getattr(ei_a_active.value, "code", None) == "max_running_tasks_reached"
        await mgr.stop_task(t_b)
        ra = await mgr.resume_task(t_a, clear_emergency_stop=True)
        assert ra["status"] == "running"
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_single_active_assessment_admission_and_internal_worker_caps(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr1 = _make_mgr(session_factory, pool, max_running_tasks=5, global_worker_cap=20)
    mgr2 = None
    try:
        await _seed_profile(session_factory, "prof-caps", srv.base_url)
        srv.responder = lambda protocol, body: (
            _planner_json(_empty_planner()) if not body.get("tools") else {"content": "ok"}
        )
        t1 = await _seed_eng(session_factory, concurrency=1)
        t2 = await _seed_eng(session_factory, concurrency=1)
        t3 = await _seed_eng(session_factory, concurrency=1)
        for tid in (t1, t2, t3):
            await _seed_goal(session_factory, tid)

        assert (await mgr1.start_task(t1))["status"] == "running"
        for other in (t2, t3):
            with pytest.raises(Exception) as ei_max:
                await mgr1.start_task(other)
            assert getattr(ei_max.value, "status_code", None) == 409
            assert getattr(ei_max.value, "code", None) == "max_running_tasks_reached"
            assert ei_max.value.details.get("max_running_tasks") == 1
            assert ei_max.value.details.get("active_task_id") == t1

        # Idempotent start on the already-running task still succeeds.
        assert (await mgr1.start_task(t1))["status"] == "running"

        # Legacy AppSetting max_running_tasks row cannot relax single-active admission.
        async def _set_max_setting(session):
            session.add(AppSetting(key="max_running_tasks", value_json={"v": 4}, is_secret=False))

        await run_write_tx(session_factory, _set_max_setting)
        with pytest.raises(Exception) as ei_legacy:
            await mgr1.start_task(t2)
        assert getattr(ei_legacy.value, "code", None) == "max_running_tasks_reached"

        # Pausing and stopping statuses block new starts until safely inactive.
        await mgr1.pause_task(t1)
        assert (await _db_eng_row(session_factory, t1)).status == "paused"
        assert (await mgr1.start_task(t2))["status"] == "running"
        with pytest.raises(Exception) as ei_res:
            await mgr1.resume_task(t1)
        assert getattr(ei_res.value, "code", None) == "max_running_tasks_reached"
        assert (await _db_eng_row(session_factory, t1)).status == "paused"

        for blocking in ("pausing", "stopping"):
            async def _set_status(s, st=blocking):
                r = await s.get(Engagement, t1)
                r.status = st

            await run_write_tx(session_factory, _set_status)
            with pytest.raises(Exception) as ei_dr:
                await mgr1.start_task(t3)
            assert getattr(ei_dr.value, "status_code", None) == 409 and getattr(ei_dr.value, "code", None) == "max_running_tasks_reached"

        async def _restore_paused(s):
            r = await s.get(Engagement, t1)
            r.status = "paused"

        await run_write_tx(session_factory, _restore_paused)

        # Concurrent admission for two different tasks yields at most one winner.
        # Existing work uses Resume; Start remains restricted to drafts.
        await mgr1.stop_task(t2)
        conc_results = await asyncio.gather(
            mgr1.resume_task(t2),
            mgr1.start_task(t3),
            return_exceptions=True,
        )
        conc_ok = [r for r in conc_results if isinstance(r, dict)]
        conc_err = [r for r in conc_results if isinstance(r, Exception)]
        assert len(conc_ok) == 1 and len(conc_err) == 1
        assert getattr(conc_err[0], "code", None) == "max_running_tasks_reached"

        await mgr1.stop_task(t2)
        await mgr1.stop_task(t3)
        await mgr1.aclose()

        mgr2 = _make_mgr(session_factory, pool, max_running_tasks=10, global_worker_cap=5)
        c1 = await _seed_eng(session_factory, concurrency=5)
        await _seed_goal(session_factory, c1)
        assert (await mgr2.start_task(c1))["status"] == "running"
        await mgr2.validate_worker_scale(c1, 5)  # 5 allocated active workers <= cap 5.
        with pytest.raises(Exception) as ei_wcap:
            await mgr2.validate_worker_scale(c1, 6)
        assert getattr(ei_wcap.value, "status_code", None) == 409 and getattr(ei_wcap.value, "code", None) == "global_worker_cap_exceeded"
        for bad_n in (0, 17, True):
            with pytest.raises(Exception) as ei_bad_n:
                await mgr2.validate_worker_scale(c1, bad_n)
            assert getattr(ei_bad_n.value, "status_code", None) == 400

        # Paused engine remains in manager.engines but must not consume active worker budget.
        await mgr2.pause_task(c1)
        assert await mgr2._active_engine_workers_except("some-other-task") == 0
    finally:
        await mgr1.aclose()
        if mgr2 is not None:
            await mgr2.aclose()
        await pool.aclose()
        srv.stop()


async def test_dynamic_scale_workers_up_and_down_clean_checkpoints(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-scale", srv.base_url, max_concurrent=8)
        eid = await _seed_eng(session_factory, concurrency=1, config={"planner_debounce_s": 0.08, "planner_fallback_tick_s": 30.0})
        await _seed_goal(session_factory, eid)

        def responder(protocol, body):
            if not body.get("tools"):
                ctx = _planner_ctx(body)
                if (ctx["open_intent_count"] + ctx["running_intent_count"]) < 4:
                    n = int(ctx["intents_total_count"])
                    gid = ctx["goals"][0]["id"]
                    return _planner_json(
                        {
                            "think_summary": "scale load",
                            "plan_updates": [],
                            "emit_intents": [
                                {"instruction": f"Scale unit {n}-{k}", "goal_id": gid, "priority": 5} for k in range(4)
                            ],
                            "prove_goals": [],
                        }
                    )
                return _planner_json(_empty_planner())
            return {"content": "scaled worker unit done", "__initial_delay_s": 0.15}

        srv.responder = responder
        await mgr.start_task(eid)
        engine = mgr.engines[eid]
        assert len(engine.worker_ids) == 1

        await mgr.scale_workers(eid, 3)
        assert engine.concurrency == 3 and engine.concurrency_target == 3

        async def _three_loops() -> bool:
            live = [t for t in engine.worker_tasks if not t.done()]
            return len(live) == 3 and len(engine.worker_ids) == 3

        await _poll_until(_three_loops, timeout_s=5.0)
        assert set(engine.worker_ids) == {"w-1", "w-2", "w-3"}

        # All three worker IDs actively claim intents.
        async def _three_claimers() -> bool:
            async def _q(session):
                wids = set(
                    (
                        await session.execute(
                            select(Intent.worker_id).where(Intent.engagement_id == eid, Intent.worker_id.is_not(None))
                        )
                    ).scalars().all()
                )
                return len(wids) >= 3

            return await run_read_tx(session_factory, _q)

        await _poll_until(_three_claimers, timeout_s=8.0)

        await mgr.scale_workers(eid, 1)
        assert engine.concurrency == 1 and engine.concurrency_target == 1

        async def _one_loop() -> bool:
            live = [t for t in engine.worker_tasks if not t.done()]
            return len(live) == 1 and engine.worker_ids == ["w-1"]

        await _poll_until(_one_loop, timeout_s=8.0)
        await asyncio.sleep(0.3)
        assert len([t for t in engine.worker_tasks if not t.done()]) == 1
        assert engine.worker_ids == ["w-1"]
        assert int((await _db_eng_row(session_factory, eid)).concurrency) == 1
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_automatic_goal_proof_completes_task_and_stops_loops(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-autop", srv.base_url)
        eid = await _seed_eng(session_factory, concurrency=2)
        gid = await _seed_goal(session_factory, eid, title="Map perimeter services")
        asset_id = str(uuid.uuid4())

        async def _seed_assets_facts_ap(session):
            from mendicant.db.models import AssetNode

            session.add(AssetNode(id=asset_id, node_type="ip", value="127.0.0.1", in_scope=True))
            await session.flush()
            session.add(EngagementAsset(engagement_id=eid, asset_node_id=asset_id, source="manual", in_scope=True))
            await create_fact(session, engagement_id=eid, statement="HTTP 200 observed on perimeter", asset_ids=[asset_id])
            await create_fact(session, engagement_id=eid, statement="Web title Acme Demo Shop observed", asset_ids=[asset_id])
            session.add(
                ToolApproval(
                    id=str(uuid.uuid4()),
                    engagement_id=eid,
                    tool_name="http_request",
                    args={"url": "http://127.0.0.1:9999/"},
                    args_sha256="0" * 64,
                    status="pending",
                    policy_revision=1,
                    safety_class="high_impact",
                    metadata_json={},
                )
            )

        await run_write_tx(session_factory, _seed_assets_facts_ap)

        def responder(protocol, body):
            if not body.get("tools"):
                ctx = _planner_ctx(body)
                unproven = [g for g in ctx["goals"] if g["status"] != "proven"]
                if unproven and ctx.get("fact_count_total", 0) >= 2:
                    return _planner_json(
                        {
                            "think_summary": "criteria satisfied by anchored facts",
                            "plan_updates": [],
                            "emit_intents": [],
                            "prove_goals": [{"goal_id": unproven[0]["id"], "evidence_ids": [], "finding_ids": []}],
                        }
                    )
                return _planner_json(_empty_planner())
            return {"content": "unexpected worker turn"}

        srv.responder = responder
        await mgr.start_task(eid)
        eng = mgr.engines[eid]

        async def _task_completed() -> bool:
            return (await _db_eng_row(session_factory, eid)).status == "completed"

        await _poll_until(_task_completed, timeout_s=15.0)
        row = await _db_eng_row(session_factory, eid)
        assert row.status == "completed" and row.status_reason == "goals_proven"
        assert eng.stop_event.is_set() is True

        engine_tasks = [t for t in ([eng.planner_task] + list(eng.worker_tasks)) if t is not None]
        await _poll_until(lambda: _all_done_bool(engine_tasks), timeout_s=5.0)

        assert await _event_count(session_factory, eid, "task.completed", lambda p: p.get("status") == "completed") >= 1
        assert await _event_count(
            session_factory,
            eid,
            "task.status_changed",
            lambda p: p.get("to_status") == "completed" and p.get("status_reason") == "goals_proven",
        ) >= 1
        assert await _event_count(session_factory, eid, "goal.proven", lambda p: p.get("goal_id") == gid) == 1

        async def _ap_rejected(session):
            rows = list((await session.execute(select(ToolApproval).where(ToolApproval.engagement_id == eid))).scalars().all())
            return all(r.status == "rejected" for r in rows) and len(rows) >= 1

        assert await run_read_tx(session_factory, _ap_rejected) is True
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def _all_done_bool(tasks: list[asyncio.Task]) -> bool:
    return all(t.done() for t in tasks)


async def test_complete_task_manually_and_reopen_completed_via_resume(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-man", srv.base_url)
        eid = await _seed_eng(session_factory, concurrency=1)
        await _seed_goal(session_factory, eid)
        iid = str(uuid.uuid4())

        async def _seed_int(session):
            session.add(Intent(id=iid, engagement_id=eid, instruction="Manual complete target intent", status="queued", priority=5, max_attempts=1))

        await run_write_tx(session_factory, _seed_int)
        planner_calls = {"n": 0}

        def responder(protocol, body):
            if not body.get("tools"):
                planner_calls["n"] += 1
                return _planner_json(_empty_planner())
            return {"content": "worker ok", "__initial_delay_s": 0.5}

        srv.responder = responder
        await mgr.start_task(eid)
        ap = await mgr.approval_service.request_approval(
            engagement_id=eid, intent_id=iid, tool_name="http_request", args={"url": "http://127.0.0.1:8888/"}, safety_class="high_impact"
        )
        res = await mgr.complete_task_manually(eid, reason="operator_completed")
        assert res["status"] == "completed" and res["status_reason"] == "operator_completed"
        row = await _db_eng_row(session_factory, eid)
        assert row.status == "completed" and row.status_reason == "operator_completed"
        assert await _event_count(session_factory, eid, "task.completed") == 1
        assert await _event_count(session_factory, eid, "task.status_changed", lambda p: p.get("to_status") == "completed") == 1

        async def _ap_status(session):
            return (await session.get(ToolApproval, ap.id)).status

        assert await run_read_tx(session_factory, _ap_status) == "rejected"
        running_after = await _running_intent_ids(session_factory, eid)
        assert running_after == []

        # Reopen completed task via resume_task -> running again.
        calls_before = planner_calls["n"]
        rr = await mgr.resume_task(eid)
        assert rr["status"] == "running"
        await _poll_until(lambda: _int_at_least(planner_calls, calls_before + 1), timeout_s=5.0)
        await mgr.stop_task(eid)
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def _int_at_least(d: dict, n: int) -> bool:
    return d["n"] >= n


async def test_budget_exhaustion_pause_raise_budget_and_resume_progress(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    phase = {"resumed": False}
    try:
        await _seed_profile(session_factory, "prof-bud", srv.base_url, max_concurrent=4)
        eid = await _seed_eng(session_factory, concurrency=2, token_budget=65)
        usage = {"prompt_tokens": 45, "completion_tokens": 25}  # 70 tokens > 65 budget after first call

        def responder(protocol, body):
            if not body.get("tools"):
                users = [m for m in body["messages"] if m["role"] == "user"]
                last_c = users[-1]["content"] if users else ""
                # Decomposer input contains output_schema; planner input contains task_plans.
                try:
                    parsed = json.loads(last_c)
                except Exception:
                    parsed = {}
                if "output_schema" in parsed:
                    return {
                        "content": json.dumps({"goals": [{"title": "Budget goal", "completion_criteria": ["fact"]}]}),
                        "usage": usage,
                    }
                ctx = parsed if "task_plans" in parsed else {}
                if phase["resumed"]:
                    goals = ctx.get("goals", [])
                    gid = goals[0]["id"] if goals else None
                    return {
                        "content": json.dumps(
                            {
                                "think_summary": "budget restored, emit recon",
                                "plan_updates": [],
                                "emit_intents": [{"instruction": f"POST-BUDGET recon {ctx.get('intents_total_count', 0)}", "goal_id": gid}],
                                "prove_goals": [],
                            }
                        ),
                        "usage": usage,
                    }
                return {"content": json.dumps(_empty_planner()), "usage": usage}

            # Worker tools present
            if phase["resumed"]:
                stage = sum(1 for m in body["messages"] if m.get("role") == "tool")
                if stage == 0:
                    return {"content": "", "tool_calls": [{"name": "record_fact", "arguments": {"statement": "Post budget resume fact"}}], "usage": usage}
                return {"content": "resumed worker done", "usage": usage}
            return {"content": "worker pre-budget", "usage": usage}

        srv.responder = responder
        await mgr.start_task(eid)
        eng = mgr.engines[eid]

        async def _budget_pause_event_count() -> int:
            return await _event_count(
                session_factory,
                eid,
                "task.status_changed",
                lambda p: p.get("to_status") == "paused" and p.get("status_reason") == "budget_exhausted",
            )

        async def _budget_paused() -> bool:
            r = await _db_eng_row(session_factory, eid)
            return (
                r.status == "paused"
                and r.status_reason == "budget_exhausted"
                and eng.pausing_event.is_set()
                and (await _budget_pause_event_count()) >= 1
            )

        await _poll_until(_budget_paused, timeout_s=15.0)
        assert eng.pausing_event.is_set() is True
        paused_ev_count = await _budget_pause_event_count()
        assert paused_ev_count == 1
        http_count_at_pause = len(srv.requests)
        await asyncio.sleep(0.5)
        assert (await _db_eng_row(session_factory, eid)).status == "paused"
        assert len(srv.requests) == http_count_at_pause, "no LLM calls should run while budget-paused"
        assert (await _budget_pause_event_count()) == 1, "budget pause must emit exactly one task.status_changed"

        # Operator raises token budget in DB then resumes task.
        async def _raise_budget(session):
            r = await session.get(Engagement, eid)
            r.token_budget = 1_000_000

        await run_write_tx(session_factory, _raise_budget)
        old_cancel_event = eng.run_cancel_event
        phase["resumed"] = True
        rr = await mgr.resume_task(eid)
        assert rr["status"] == "running"
        assert eng.pausing_event.is_set() is False
        assert eng.run_cancel_event is not old_cancel_event
        assert (await _db_eng_row(session_factory, eid)).status_reason is None

        async def _made_progress() -> bool:
            async def _q(session):
                done_n = int(await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == eid, Intent.status == "completed")) or 0)
                return done_n >= 1

            return await run_read_tx(session_factory, _q)

        await _poll_until(_made_progress, timeout_s=15.0)
        assert (await _db_eng_row(session_factory, eid)).status == "running"
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_manager_aclose_cancels_cleanly_without_pending_task_warnings(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    loop = asyncio.get_running_loop()
    unhandled: list[Any] = []
    old_handler = loop.get_exception_handler()

    def _handler(lp, ctx):
        exc = ctx.get("exception")
        if isinstance(exc, asyncio.CancelledError):
            return
        unhandled.append(ctx.get("message", str(exc)))

    try:
        await _seed_profile(session_factory, "prof-aclose", srv.base_url, max_concurrent=8)
        eids = []
        for _ in range(2):
            eid = await _seed_eng(session_factory, concurrency=2)
            await _seed_goal(session_factory, eid)
            eids.append(eid)

        def responder(protocol, body):
            if not body.get("tools"):
                ctx = _planner_ctx(body)
                if ctx.get("goals"):
                    gid = ctx["goals"][0]["id"]
                    n = ctx.get("intents_total_count", 0)
                    return _planner_json(
                        {
                            "think_summary": "work",
                            "plan_updates": [],
                            "emit_intents": [{"instruction": f"Shutdown task unit {n}", "goal_id": gid}],
                            "prove_goals": [],
                        }
                    )
                return _planner_json(_empty_planner())
            return {"content": "done", "__initial_delay_s": 1.5}

        srv.responder = responder
        loop.set_exception_handler(_handler)
        with warnings.catch_warnings(record=True) as wlist:
            warnings.simplefilter("always")
            await mgr.start_task(eids[0])
            await _poll_until(lambda: _intents_running_for(session_factory, eids[:1]), timeout_s=5.0)
            captured_tasks = [t for eng in mgr.engines.values() for t in ([eng.planner_task] + list(eng.worker_tasks)) if t is not None]
            await mgr.aclose()
            assert mgr.engines == {}
            await asyncio.sleep(0.2)
            assert all(t.done() for t in captured_tasks)
            await mgr.aclose()  # idempotent second close
            runtime_warns = [w for w in wlist if issubclass(w.category, RuntimeWarning)]
        assert unhandled == [], f"unhandled loop exceptions: {unhandled}"
        assert not any("coroutine" in str(w.message) or "pending" in str(w.message) for w in runtime_warns), [
            str(w.message) for w in runtime_warns
        ]

        row0 = await _db_eng_row(session_factory, eids[0])
        assert row0.status == "interrupted" and row0.status_reason == "server_shutdown"
        assert await _running_intent_ids(session_factory, eids[0]) == []
        assert (await _db_eng_row(session_factory, eids[1])).status == "draft"
    finally:
        loop.set_exception_handler(old_handler)
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def _intents_running_for(sf, eids: list[str]) -> bool:
    async def _q(session):
        n = int(
            await session.scalar(
                select(func.count()).select_from(Intent).where(Intent.engagement_id.in_(eids), Intent.status == "running")
            )
            or 0
        )
        return n >= 1

    return await run_read_tx(sf, _q)


async def test_same_draft_concurrent_starts_without_expected_version_create_one_engine(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        await _seed_profile(session_factory, "prof-same-draft-race", srv.base_url)
        srv.responder = lambda protocol, body: (
            _planner_json(_empty_planner()) if not body.get("tools") else {"content": "ok"}
        )
        eid = await _seed_eng(session_factory, concurrency=3)
        await _seed_goal(session_factory, eid)

        results = await asyncio.gather(mgr.start_task(eid), mgr.start_task(eid))
        assert [result["status"] for result in results] == ["running", "running"]
        assert list(mgr.engines) == [eid]
        engine = mgr.engines[eid]
        assert len(engine.worker_tasks) == 3
        assert all(not task.done() for task in engine.worker_tasks)
        assert engine.planner_task is not None and not engine.planner_task.done()
    finally:
        await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_start_rejects_every_non_draft_source_status(session_factory, test_env):
    pool = LLMProfilePool(session_factory)
    mgr = _make_mgr(session_factory, pool)
    try:
        for status in ("paused", "stopped", "completed", "failed", "interrupted", "running"):
            eid = await _seed_eng(session_factory, status=status)
            with pytest.raises(Exception) as caught:
                await mgr.start_task(eid)
            assert getattr(caught.value, "status_code", None) == 409
            assert getattr(caught.value, "code", None) == "invalid_transition"
            assert caught.value.details["current_status"] == status
            assert (await _db_eng_row(session_factory, eid)).status == status
            assert eid not in mgr.engines
    finally:
        await mgr.aclose()
        await pool.aclose()
