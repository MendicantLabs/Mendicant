"""W2-A worker loop tests with real MockLLMServer, ToolGate, runtime, and VulnerableLab."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from mendicant.agents.evidence import verify_finding
from mendicant.db.models import (
    ActivityEvent,
    Evidence,
    Fact,
    FactAsset,
    Finding,
    FindingEvidence,
    Intent,
    LLMProfile,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.graph_tools import execute_graph_tool
from mendicant.engine.manager import TaskManager
from mendicant.llm.pool import LLMProfilePool
from mendicant.tools.runtime import RealToolRuntime
from tests.lab.vuln_lab import VulnerableLab
from tests.support.mock_openai_server import MockLLMServer
from mendicant.db.models import Engagement, Goal, WorkerRuntime

pytestmark = pytest.mark.asyncio


@pytest.fixture
def test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "w2a-worker-secret-key-0123456789")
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


async def _seed_task(sf, *, eid: str | None = None, concurrency: int = 3, goal_title: str = "Assess in-scope lab web surface") -> tuple[str, str]:
    eid = eid or str(uuid.uuid4())
    gid = str(uuid.uuid4())

    async def _w(session):
        session.add(
            Engagement(
                id=eid,
                name=f"Worker task {eid[:6]}",
                status="draft",
                objective="Assess authorized lab targets",
                mode="guided",
                concurrency=concurrency,
                scope_json={"allowed_networks": ["127.0.0.1/32"]},
                config_json={},
            )
        )
        session.add(
            Goal(
                id=gid,
                engagement_id=eid,
                title=goal_title,
                description=goal_title,
                status="active",
                completion_criteria=["Anchored facts and findings recorded"],
                priority=5,
                position=0,
            )
        )

    await run_write_tx(sf, _w)
    return eid, gid


async def _poll_until(pred, *, timeout_s: float = 20.0, interval: float = 0.05) -> Any:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            val = await pred()
            if val:
                return val
        except Exception as exc:  # pragma: no cover - debug diagnostics
            last_err = exc
        await asyncio.sleep(interval)
    if last_err:
        raise TimeoutError(f"condition not met within {timeout_s}s: {last_err}")
    raise AssertionError(f"condition not met within {timeout_s}s")


def _tool_call(name: str, args: dict) -> dict:
    return {"content": "", "tool_calls": [{"name": name, "arguments": args}]}


async def test_workers_execute_lab_and_graph_tools_and_idle_stays_flat(session_factory, test_env):
    lab = VulnerableLab()
    lab.start()
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = None
    try:
        pid_p, pid_w = "prof-planner-rt", "prof-worker-rt"
        await _seed_profile(session_factory, pid_p, srv.base_url, model="mock-planner", default=True, max_concurrent=4)
        await _seed_profile(session_factory, pid_w, srv.base_url, model="mock-worker", default=False, max_concurrent=8)
        eid, gid = await _seed_task(session_factory, concurrency=3)

        async def _set_cfg(session):
            eng = await session.get(Engagement, eid)
            eng.config_json = {
                "role_bindings": {"planner": pid_p, "worker": pid_w, "decomposer": pid_p},
                "planner_debounce_s": 0.15,
                "planner_fallback_tick_s": 30.0,
                "max_new_intents_per_wake": 4,
            }

        await run_write_tx(session_factory, _set_cfg)

        tool_offer_observations: list[tuple[int, set[str]]] = []
        lab_port = lab.port

        def responder(protocol, body):
            model = body.get("model")
            if model == "mock-planner":
                last_user = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
                ctx = json.loads(last_user)
                if ctx["intents_total_count"] == 0:
                    goals = [g for g in ctx["goals"] if g["status"] != "proven"]
                    gid_use = goals[0]["id"] if goals else gid
                    return {
                        "content": json.dumps(
                            {
                                "think_summary": "emit three disjoint lab assessment intents",
                                "plan_updates": [],
                                "emit_intents": [
                                    {
                                        "instruction": f"ALPHA enumerate http://127.0.0.1:{lab_port}/api/items/1 web surface",
                                        "priority": 8,
                                        "goal_id": gid_use,
                                        "skill_tags": ["web"],
                                    },
                                    {
                                        "instruction": f"BETA probe http://127.0.0.1:{lab_port}/api/items/2 IDOR candidate",
                                        "priority": 7,
                                        "goal_id": gid_use,
                                        "skill_tags": ["web"],
                                    },
                                    {
                                        "instruction": f"GAMMA map http://127.0.0.1:{lab_port}/ root shop page",
                                        "priority": 6,
                                        "goal_id": gid_use,
                                        "skill_tags": ["web"],
                                    },
                                ],
                                "prove_goals": [],
                            }
                        )
                    }
                return {
                    "content": json.dumps(
                        {"think_summary": "no new work while workers run", "plan_updates": [], "emit_intents": [], "prove_goals": []}
                    )
                }

            # Worker request: check offered tool schemas and drive multi-step tool use.
            tools = body.get("tools") or []
            tool_names = {t["function"]["name"] for t in tools}
            tool_offer_observations.append((len(tools), tool_names))

            first_user = next((m["content"] for m in body["messages"] if m["role"] == "user"), "")
            if "ALPHA" in first_user:
                marker, path = "ALPHA", "/api/items/1"
            elif "BETA" in first_user:
                marker, path = "BETA", "/api/items/2"
            else:
                marker, path = "GAMMA", "/"
            target_url = f"{lab.base_url}{path}"
            stage = sum(1 for m in body["messages"] if m.get("role") == "tool")

            if stage == 0:
                return _tool_call("http_request", {"url": target_url, "method": "GET"})
            if stage == 1:
                return _tool_call("upsert_asset", {"type": "url", "value": target_url})
            if stage == 2:
                return _tool_call(
                    "record_fact",
                    {
                        "statement": f"{marker} observed HTTP 200 response from {target_url}",
                        "summary": f"{marker} HTTP 200 verified",
                    },
                )
            if marker == "BETA" and stage == 3:
                return _tool_call(
                    "propose_finding",
                    {
                        "title": "Worker BETA candidate IDOR disclosure",
                        "severity": "high",
                        "description": "GET /api/items/2 returned confidential item without authorization",
                    },
                )
            return {"content": f"{marker} intent completed with graph updates"}

        srv.responder = responder
        mgr = TaskManager(
            session_factory,
            pool=pool,
            tool_runtime=RealToolRuntime(session_factory, allow_local_executor=True),
            dev_local_executor=True,
        )
        await mgr.start_task(eid)

        async def _all_completed() -> bool:
            async def _q(session):
                rows = list((await session.execute(select(Intent).where(Intent.engagement_id == eid))).scalars().all())
                return len(rows) == 3 and all(r.status == "completed" for r in rows)

            return await run_read_tx(session_factory, _q)

        await _poll_until(_all_completed, timeout_s=30.0)

        async def _collect_db_state(session):
            intents = list((await session.execute(select(Intent).where(Intent.engagement_id == eid))).scalars().all())
            facts = list((await session.execute(select(Fact).where(Fact.engagement_id == eid))).scalars().all())
            fa_count = int(
                await session.scalar(
                    select(func.count())
                    .select_from(FactAsset)
                    .join(Fact, Fact.id == FactAsset.fact_id)
                    .where(Fact.engagement_id == eid)
                )
                or 0
            )
            steps = list(
                (
                    await session.execute(select(WorkerStep).where(WorkerStep.engagement_id == eid))
                ).scalars().all()
            )
            findings = list(
                (
                    await session.execute(select(Finding).where(Finding.engagement_id == eid, Finding.status == "candidate"))
                ).scalars().all()
            )
            completed_events = int(
                await session.scalar(
                    select(func.count()).select_from(ActivityEvent).where(
                        ActivityEvent.engagement_id == eid, ActivityEvent.kind == "intent.completed"
                    )
                )
                or 0
            )
            return intents, facts, fa_count, steps, findings, completed_events

        intents, facts, fa_count, steps, candidates, completed_events = await run_read_tx(
            session_factory, _collect_db_state
        )
        worker_ids_used = {i.worker_id for i in intents if i.worker_id}
        assert len(worker_ids_used) >= 2, f"expected >=2 distinct workers, got {worker_ids_used}"
        assert len(intents) == 3 and all(i.status == "completed" for i in intents)
        assert {f.statement.split()[0] for f in facts} == {"ALPHA", "BETA", "GAMMA"}
        assert fa_count >= 3, "facts must be anchored in fact_assets"
        for it in intents:
            assert sum(1 for st in steps if st.intent_id == it.id) >= 1
        assert completed_events == 3
        assert lab.hit_count("/api/items/1") == 1
        assert lab.hit_count("/api/items/2") == 1

        assert tool_offer_observations, "worker LLM requests should be observed"
        for total_tools, names in tool_offer_observations:
            assert total_tools <= 15
            assert {"http_request", "upsert_asset", "record_fact", "propose_finding"} <= names

        # Worker-proposed candidate finding has real linked Evidence passing Track 2 verify_finding.
        assert len(candidates) == 1
        cand_id = candidates[0].id

        async def _verify_candidate(session):
            fe_ids = list(
                (
                    await session.execute(
                        select(FindingEvidence.evidence_id).where(FindingEvidence.finding_id == cand_id)
                    )
                ).scalars().all()
            )
            assert len(fe_ids) >= 1
            ev_rows = list(
                (await session.execute(select(Evidence).where(Evidence.id.in_(fe_ids)))).scalars().all()
            )
            assert all(ev.sha256 and ev.source and ev.acquired_at and ev.engagement_id == eid for ev in ev_rows)
            await verify_finding(
                session,
                finding_id=cand_id,
                reviewer="worker-test-reviewer",
                method="human",
                evidence_ids=list(fe_ids),
            )
            return (await session.get(Finding, cand_id)).status

        assert await run_write_tx(session_factory, _verify_candidate) == "verified"

        # Idle anti-loop: once graph change seq is consumed, no further LLM calls for 2s.
        engine = mgr.engines[eid]

        async def _settled() -> bool:
            return (
                engine.graph_change_seq == engine._last_wake_seq
                and not engine._wake_event.is_set()
                and not engine.active_intent_ids
            )

        await _poll_until(_settled, timeout_s=10.0)
        req_before = len(srv.requests)
        worker_llm_before = sum(1 for r in srv.requests if r["body"].get("model") == "mock-worker")
        await asyncio.sleep(2.0)
        assert len(srv.requests) == req_before, "planner must not loop LLM calls when graph unchanged and idle"
        assert sum(1 for r in srv.requests if r["body"].get("model") == "mock-worker") == worker_llm_before
    finally:
        if mgr is not None:
            await mgr.aclose()
        await pool.aclose()
        srv.stop()
        lab.stop()


async def test_worker_trace_search_never_leaks_other_task_steps(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = None
    marker = "TASKBSECRETMARKER7Q"
    try:
        await _seed_profile(session_factory, "prof-trace", srv.base_url)
        eid_a, ga = await _seed_task(session_factory, eid=str(uuid.uuid4()), concurrency=1)
        eid_b, gb = await _seed_task(session_factory, eid=str(uuid.uuid4()), concurrency=1)
        ib = str(uuid.uuid4())
        ia = str(uuid.uuid4())

        async def _seed_steps(session):
            session.add(Intent(id=ib, engagement_id=eid_b, goal_id=gb, instruction="Task B secret work", status="completed", max_attempts=1))
            session.add(
                WorkerStep(
                    engagement_id=eid_b,
                    intent_id=ib,
                    step_index=1,
                    kind="assistant_note",
                    summary=f"Confidential task B trace marker {marker} never leak",
                    worker_id="w-b",
                    metadata_json={},
                )
            )
            session.add(
                Intent(
                    id=ia,
                    engagement_id=eid_a,
                    goal_id=ga,
                    instruction="TRACEISO search traces for foreign markers",
                    status="queued",
                    priority=5,
                    max_attempts=1,
                )
            )

        await run_write_tx(session_factory, _seed_steps)

        # Positive control: same engagement search CAN find the marker.
        ctrl = await execute_graph_tool(
            "search_worker_traces",
            {"query": marker, "limit": 10},
            session_factory=session_factory,
            engagement_id=eid_b,
            intent_id=None,
        )
        assert not ctrl.is_error and marker in ctrl.content, ctrl.content

        # Direct cross-task get_worker_trace must fail closed without leaking content.
        cross = await execute_graph_tool(
            "get_worker_trace",
            {"intent_id": ib},
            session_factory=session_factory,
            engagement_id=eid_a,
            intent_id=None,
        )
        assert cross.is_error and marker not in cross.content

        def responder(protocol, body):
            if not body.get("tools"):
                return {"content": json.dumps({"think_summary": "queue already populated", "plan_updates": [], "emit_intents": [], "prove_goals": []})}
            stage = sum(1 for m in body["messages"] if m.get("role") == "tool")
            if stage == 0:
                return _tool_call("search_worker_traces", {"query": marker, "limit": 10})
            return {"content": "Trace search completed cleanly"}

        srv.responder = responder
        mgr = TaskManager(
            session_factory,
            pool=pool,
            tool_runtime=RealToolRuntime(session_factory, allow_local_executor=True),
            dev_local_executor=True,
        )
        await mgr.start_task(eid_a)
        async def _ia_done() -> bool:
            async def _q(s):
                row = await s.get(Intent, ia)
                return row is not None and row.status == "completed"

            return await run_read_tx(session_factory, _q)

        await _poll_until(_ia_done, timeout_s=20.0)

        tool_messages = []
        for req in srv.requests:
            if req["body"].get("tools"):
                for m in req["body"].get("messages", []):
                    if m.get("role") == "tool":
                        tool_messages.append(str(m.get("content") or ""))
        assert len(tool_messages) >= 1, "worker search tool result must be fed back to model"
        assert all(marker not in content for content in tool_messages)
    finally:
        if mgr is not None:
            await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_max_attempts_1_failure_no_side_effect_replay_and_fault_isolation(session_factory, test_env):
    lab = VulnerableLab()
    lab.start()
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = None
    loop = asyncio.get_running_loop()
    loop_errors: list[Any] = []
    old_handler = loop.get_exception_handler()

    def _handler(lp, context):
        exc = context.get("exception")
        if isinstance(exc, (asyncio.CancelledError,)):
            return
        loop_errors.append(context.get("message", str(exc)))

    try:
        await _seed_profile(session_factory, "prof-fail", srv.base_url, max_concurrent=8)
        eid, gid = await _seed_task(session_factory, concurrency=2)
        bad_iid, good_iid = str(uuid.uuid4()), str(uuid.uuid4())

        async def _seed_intents(session):
            session.add(
                Intent(
                    id=bad_iid,
                    engagement_id=eid,
                    goal_id=gid,
                    instruction="SIDEEFX execute non-idempotent lab request",
                    status="queued",
                    priority=9,
                    attempts=0,
                    max_attempts=1,
                    skill_tags=["exploit"],
                )
            )
            session.add(
                Intent(
                    id=good_iid,
                    engagement_id=eid,
                    goal_id=gid,
                    instruction="GOODSAFE simple sibling summary",
                    status="queued",
                    priority=5,
                    attempts=0,
                    max_attempts=1,
                    skill_tags=["web"],
                )
            )

        await run_write_tx(session_factory, _seed_intents)

        def responder(protocol, body):
            if not body.get("tools"):
                return {"content": json.dumps({"think_summary": "no planner additions", "plan_updates": [], "emit_intents": [], "prove_goals": []})}
            first_user = next((m["content"] for m in body["messages"] if m["role"] == "user"), "")
            stage = sum(1 for m in body["messages"] if m.get("role") == "tool")
            if "SIDEEFX" in first_user:
                if stage == 0:
                    return _tool_call("http_request", {"url": f"{lab.base_url}/search?q=sidefx-once", "method": "GET"})
                return {"__status": 400, "__body": {"error": {"message": "bad_request non-retryable model rejection"}}}
            return {"content": "GOODSAFE completed cleanly with no tools"}

        srv.responder = responder
        loop.set_exception_handler(_handler)
        mgr = TaskManager(
            session_factory,
            pool=pool,
            tool_runtime=RealToolRuntime(session_factory, allow_local_executor=True),
            dev_local_executor=True,
        )
        await mgr.start_task(eid)

        async def _both_terminal() -> bool:
            async def _q(session):
                b = await session.get(Intent, bad_iid)
                g = await session.get(Intent, good_iid)
                return b.status == "failed" and g.status == "completed"

            return await run_read_tx(session_factory, _q)

        await _poll_until(_both_terminal, timeout_s=20.0)

        async def _states(session):
            b = await session.get(Intent, bad_iid)
            g = await session.get(Intent, good_iid)
            good_steps = list(
                (await session.execute(select(WorkerStep).where(WorkerStep.intent_id == good_iid))).scalars().all()
            )
            failed_ev = list(
                (
                    await session.execute(
                        select(ActivityEvent).where(ActivityEvent.engagement_id == eid, ActivityEvent.kind == "intent.failed")
                    )
                ).scalars().all()
            )
            return b.status, b.attempts, g.status, g.attempts, good_steps, failed_ev

        b_st, b_att, g_st, g_att, good_steps, failed_ev = await run_read_tx(session_factory, _states)
        assert (b_st, b_att) == ("failed", 1)
        assert (g_st, g_att) == ("completed", 1)
        assert any(s.kind == "assistant_note" for s in good_steps), "no-op completed intent must record justification step"
        assert len(failed_ev) == 1 and failed_ev[0].payload.get("retryable") is False

        worker_reqs_before = sum(1 for r in srv.requests if r["body"].get("tools"))
        await asyncio.sleep(1.2)
        assert lab.hit_count("/search") == 1, "side effect must execute exactly once and never be replayed"
        worker_reqs_after = sum(1 for r in srv.requests if r["body"].get("tools"))
        assert worker_reqs_after == worker_reqs_before
        async def _bad_st(s):
            return (await s.get(Intent, bad_iid)).status

        b_st_after = await run_read_tx(session_factory, _bad_st)
        assert b_st_after == "failed"
        assert mgr.engines[eid].planner_task is not None and not mgr.engines[eid].planner_task.done()
    finally:
        if mgr is not None:
            await mgr.aclose()
        loop.set_exception_handler(old_handler)
        await pool.aclose()
        srv.stop()
        lab.stop()
    assert loop_errors == [], f"unhandled asyncio task errors: {loop_errors}"


async def test_max_attempts_2_recon_retries_once_then_completes(session_factory, test_env):
    lab = VulnerableLab()
    lab.start()
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = None
    attempt_state = {"failed_once": False, "stage0_requests": 0}
    try:
        await _seed_profile(session_factory, "prof-retry", srv.base_url, max_concurrent=4)
        eid, gid = await _seed_task(session_factory, concurrency=1)
        iid = str(uuid.uuid4())

        async def _seed_one(session):
            session.add(
                Intent(
                    id=iid,
                    engagement_id=eid,
                    goal_id=gid,
                    instruction="RECONRETRY fetch public item one",
                    status="queued",
                    priority=5,
                    attempts=0,
                    max_attempts=2,
                    skill_tags=["web"],
                )
            )

        await run_write_tx(session_factory, _seed_one)

        def responder(protocol, body):
            if not body.get("tools"):
                return {"content": json.dumps({"think_summary": "existing intent only", "plan_updates": [], "emit_intents": [], "prove_goals": []})}
            stage = sum(1 for m in body["messages"] if m.get("role") == "tool")
            if stage == 0:
                attempt_state["stage0_requests"] += 1
                if not attempt_state["failed_once"]:
                    # complete_openai falls back from stream 400 to non-stream: fail both for attempt 1.
                    if not body.get("stream"):
                        attempt_state["failed_once"] = True
                    return {"__status": 400, "__body": {"error": {"message": "first attempt transient rejection"}}}
                return _tool_call("http_request", {"url": f"{lab.base_url}/api/items/1", "method": "GET"})
            return {"content": "Recon completed on second claim after one retry"}

        srv.responder = responder
        mgr = TaskManager(
            session_factory,
            pool=pool,
            tool_runtime=RealToolRuntime(session_factory, allow_local_executor=True),
            dev_local_executor=True,
        )
        await mgr.start_task(eid)

        async def _done() -> bool:
            async def _q(s):
                row = await s.get(Intent, iid)
                return row is not None and row.status == "completed"

            return await run_read_tx(session_factory, _q)

        await _poll_until(_done, timeout_s=20.0)

        async def _check(session):
            it = await session.get(Intent, iid)
            claimed = int(
                await session.scalar(
                    select(func.count()).select_from(ActivityEvent).where(
                        ActivityEvent.engagement_id == eid,
                        ActivityEvent.kind == "intent.claimed",
                        ActivityEvent.payload["intent_id"].as_string() == iid,
                    )
                )
                or 0
            )
            return it.status, it.attempts, claimed

        status, attempts, claimed_count = await run_read_tx(session_factory, _check)
        assert status == "completed" and attempts == 2
        assert attempt_state["failed_once"] is True and attempt_state["stage0_requests"] == 3
        assert lab.hit_count("/api/items/1") == 1
        assert claimed_count == 2
    finally:
        if mgr is not None:
            await mgr.aclose()
        await pool.aclose()
        srv.stop()
        lab.stop()


async def test_worker_states_and_runtime_heartbeats_persisted(session_factory, test_env):
    """Quick worker runtime row check backing /workers merge for W2-C."""
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    mgr = None
    try:
        await _seed_profile(session_factory, "prof-wr", srv.base_url)
        eid, _ = await _seed_task(session_factory, concurrency=2)
        srv.responder = lambda protocol, body: (
            {"content": json.dumps({"think_summary": "idle", "plan_updates": [], "emit_intents": [], "prove_goals": []})}
            if not body.get("tools")
            else {"content": "done"}
        )
        mgr = TaskManager(session_factory, pool=pool, tool_runtime=RealToolRuntime(session_factory, allow_local_executor=True), dev_local_executor=True)
        await mgr.start_task(eid)
        engine = mgr.engines[eid]
        assert len(engine.worker_states) == 2
        assert all(wid in engine.worker_ids for wid in ("w-1", "w-2"))

        async def _has_two_wr() -> bool:
            async def _q(s):
                return len(list((await s.execute(select(WorkerRuntime).where(WorkerRuntime.engagement_id == eid))).scalars().all()))

            return (await run_read_tx(session_factory, _q)) == 2

        await _poll_until(_has_two_wr, timeout_s=5.0)
    finally:
        if mgr is not None:
            await mgr.aclose()
        await pool.aclose()
        srv.stop()


async def test_custom_exploit_tool_selected_for_skill_tag_within_15_limit(session_factory, test_env):
    """Custom exploit tools match skill_tags against category even when name/description omit tag text."""
    from types import SimpleNamespace

    from mendicant.db.models import CustomTool
    from mendicant.engine.worker import _select_external_tools

    async def _w(session):
        session.add(
            CustomTool(
                id=str(uuid.uuid4()),
                name="idor_poc_runner",
                description="Authorized lab IDOR PoC fetch runner",
                category="exploit",
                executable="python3",
                argv_template=["-c", "print('ok')", "{url}"],
                input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
                timeout_s=30,
                enabled=True,
            )
        )

    await run_write_tx(session_factory, _w)
    rt = RealToolRuntime(session_factory, allow_local_executor=True)
    ext = await rt.list_tool_defs(engagement_id=None)
    ext = [d for d in ext if d.name not in {g for g in ("upsert_asset", "record_fact", "propose_finding", "search_worker_traces", "get_worker_trace")}]
    intent_like = SimpleNamespace(skill_tags=["exploit"], allowed_mcp_categories=[])
    selected = _select_external_tools(ext, intent_like, 10)
    names = [d.name for d in selected]
    assert "custom__idor_poc_runner" in names, f"custom exploit tool missing from {names}"
    assert len(list(ext)) >= 10 or len(selected) == len(ext)
