"""W2-A tests: planner pure parser/wake validation and GoalDecomposer DAG rules."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from mendicant.agents.evidence import verify_finding
from mendicant.agents.scope import EngagementScope
from mendicant.db.models import (
    ActivityEvent,
    AssetNode,
    Engagement,
    EngagementAsset,
    Evidence,
    ExplorationEdge,
    Fact,
    Goal,
    Intent,
    RoleConfig,
    TaskPlan,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.decomposer import FALLBACK_PHASE_TITLES, GoalDecomposer
from mendicant.engine.planner import (
    Planner,
    extract_explicit_targets,
    parse_planner_output,
)
from mendicant.engine.policy_center import PolicyCenter
from mendicant.evidence.artifacts import save_artifact
from mendicant.evidence.service import propose_candidate_finding
from mendicant.graphs.exploration import create_fact
from mendicant.llm.pool import LLMProfilePool
from mendicant.db.models import LLMProfile
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "w2a-test-secret-key-0123456789abcdef")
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
                timeout_s=10.0,
            )
        )

    await run_write_tx(sf, _w)


async def _seed_eng(
    sf,
    eid: str,
    *,
    scope: dict | None = None,
    config: dict | None = None,
    mode: str = "guided",
    concurrency: int = 2,
    status: str = "draft",
    objective: str = "Assess authorized lab scope",
) -> str:
    async def _w(session):
        session.add(
            Engagement(
                id=eid,
                name=f"Task {eid[:8]}",
                status=status,
                objective=objective,
                rules_of_engagement="No destructive actions; stay strictly in scope.",
                mode=mode,
                concurrency=concurrency,
                scope_json=scope if scope is not None else {"allowed_networks": ["127.0.0.1/32"]},
                config_json=config or {},
            )
        )

    await run_write_tx(sf, _w)
    return eid


async def _seed_goal(sf, eid: str, title: str, *, gid: str | None = None, parent_id: str | None = None, criteria: list[str] | None = None) -> str:
    gid = gid or str(uuid.uuid4())

    async def _w(session):
        session.add(
            Goal(
                id=gid,
                engagement_id=eid,
                parent_id=parent_id,
                title=title,
                description=title,
                status="active",
                completion_criteria=criteria if criteria is not None else ["Observable evidence recorded"],
                priority=5,
                position=0,
            )
        )

    await run_write_tx(sf, _w)
    return gid


async def _last_user_json(body: dict) -> dict:
    users = [m for m in body.get("messages", []) if m.get("role") == "user"]
    return json.loads(users[-1]["content"])


async def test_parser_pure_l1_fences_caps_tolerance_and_outer_value_error():
    payload = {
        "think_summary": "initial batch",
        "plan_updates": [
            {"action": "update_step", "step_key": "step 1", "title": "First", "status": "pending"},
            {"action": "bogus_action", "step_key": "bad1"},
        ],
        "emit_intents": [{"instruction": "   "}] + [
            {"instruction": f"Probe http://127.0.0.1/item/{i}", "priority": 20, "extra_ignored": True}
            for i in range(30)
        ],
        "prove_goals": [],
    }
    fenced = "Here is the plan for this wake:\n```json\n" + json.dumps(payload) + "\n```\nEnd of response."
    out = parse_planner_output(fenced, max_new_intents_per_wake=4, max_plan_updates=40)
    assert out.think_summary == "initial batch"
    assert len(out.emit_intents) == 4
    assert out.emit_intents[0].priority == 10
    assert len(out.plan_updates) == 1
    assert out.plan_updates[0].step_key == "step_1"
    assert out.plan_updates[0].action == "upsert_step"
    assert out.item_errors and out.item_rejections
    assert len(out.item_errors) == 2

    only_caps = parse_planner_output(
        json.dumps({"plan_updates": [{"action": "upsert_step", "step_key": f"s{i}", "title": f"T{i}"} for i in range(6)], "emit_intents": []}),
        max_new_intents_per_wake=4,
        max_plan_updates=2,
    )
    assert len(only_caps.plan_updates) == 2

    with pytest.raises(ValueError):
        parse_planner_output("this is not json at all")
    with pytest.raises(ValueError):
        parse_planner_output('{"emit_intents": "not-an-array"}')

    targets = extract_explicit_targets("Check https://user:pw@example.test:8443/a and 10.1.2.3:8080 plus version 1.2.3.4")
    assert "https://user:pw@example.test:8443/a" in targets
    assert "10.1.2.3" in targets
    assert "1.2.3.4" not in targets


async def test_planner_corrective_retry_exactly_two_calls_on_invalid_json(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        srv.responder = lambda protocol, body: {"content": "this is definitely not json"}
        await _seed_profile(session_factory, "p-planner-err", srv.base_url)
        eid = await _seed_eng(session_factory, str(uuid.uuid4()))
        await _seed_goal(session_factory, eid, "Map surface")
        await pool.reload_from_db()

        planner = Planner(pool, session_factory)
        pc = PolicyCenter(EngagementScope.from_dict({"allowed_networks": ["127.0.0.1/32"]}))
        res = await planner.wake(eid, reason="graph_change", policy_center=pc, force_llm=True)

        assert res["llm_called"] is True
        assert res["emitted_intents"] == 0
        assert "error" in res
        assert len(srv.requests) == 2

        async def _check(session):
            intents = int(await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == eid)) or 0)
            wakes = list(
                (
                    await session.execute(
                        select(ActivityEvent).where(ActivityEvent.engagement_id == eid, ActivityEvent.kind == "planner.wake")
                    )
                ).scalars().all()
            )
            return intents, wakes

        intents_n, wakes = await run_read_tx(session_factory, _check)
        assert intents_n == 0
        assert len(wakes) == 1
        assert wakes[0].payload["llm_called"] is True
        assert wakes[0].payload["emitted_intents"] == 0
        assert "error" in wakes[0].payload
    finally:
        await pool.aclose()
        srv.stop()


async def test_decomposer_caps_depth_spawns_edges_and_idempotency(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        big_goals = []
        for i in range(15):
            big_goals.append(
                {
                    "title": f"Root goal {i} with title padding " + ("x" * 230),
                    "description": f"Description for root {i}",
                    "completion_criteria": ["Criterion A", "Criterion B"],
                    "priority": (i % 10) + 1,
                    "subgoals": [
                        {
                            "title": f"Subgoal {i}-{j}",
                            "description": "Subgoal description",
                            "completion_criteria": ["Sub check"],
                            "priority": 5,
                            "subgoals": [
                                {"title": f"Grandchild {i}-{j}-0 should be dropped"},
                                {"title": f"Grandchild {i}-{j}-1 should also be dropped"},
                            ],
                        }
                        for j in range(5)
                    ],
                }
            )
        srv.responder = lambda protocol, body: {"content": json.dumps({"goals": big_goals})}
        await _seed_profile(session_factory, "p-decomp", srv.base_url)
        eid = await _seed_eng(session_factory, str(uuid.uuid4()))
        await pool.reload_from_db()

        dec = GoalDecomposer(pool, session_factory)
        roots = await dec.ensure_goals(eid)
        assert len(roots) == 10

        async def _counts(session):
            all_goals = list((await session.execute(select(Goal).where(Goal.engagement_id == eid))).scalars().all())
            edges = list(
                (
                    await session.execute(
                        select(ExplorationEdge).where(
                            ExplorationEdge.engagement_id == eid, ExplorationEdge.relation == "spawns"
                        )
                    )
                ).scalars().all()
            )
            events = list(
                (
                    await session.execute(
                        select(ActivityEvent).where(ActivityEvent.engagement_id == eid, ActivityEvent.kind == "goal.created")
                    )
                ).scalars().all()
            )
            return all_goals, edges, events

        all_goals, edges, events = await run_read_tx(session_factory, _counts)
        root_rows = [g for g in all_goals if g.parent_id is None]
        sub_rows = [g for g in all_goals if g.parent_id is not None]
        assert len(root_rows) == 10
        assert 10 < len(all_goals) <= 40
        assert len(all_goals) == 40
        root_ids = {g.id for g in root_rows}
        assert all(g.parent_id in root_ids for g in sub_rows)
        assert all(len(g.title) <= 200 for g in all_goals)
        assert len(edges) == len(sub_rows)
        assert all(e.src_id in root_ids and e.dst_id in {s.id for s in sub_rows} for e in edges)
        assert len(events) == len(all_goals)
        assert len(srv.requests) == 1

        roots_again = await dec.ensure_goals(eid)
        assert len(roots_again) == 10
        all_after, edges_after, events_after = await run_read_tx(session_factory, _counts)
        assert len(all_after) == len(all_goals)
        assert len(edges_after) == len(edges)
        assert len(events_after) == len(events)
        assert len(srv.requests) == 1
    finally:
        await pool.aclose()
        srv.stop()


async def test_decomposer_invalid_json_twice_writes_deterministic_fallback(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        srv.responder = lambda protocol, body: {"content": "NOT VALID JSON AT ALL"}
        await _seed_profile(session_factory, "p-decomp-fb", srv.base_url)
        eid = await _seed_eng(session_factory, str(uuid.uuid4()), objective="Map perimeter for acme lab")
        await pool.reload_from_db()

        dec = GoalDecomposer(pool, session_factory)
        roots = await dec.ensure_goals(eid)
        assert len(roots) == 1
        assert len(srv.requests) == 2

        async def _q(session):
            goals = list((await session.execute(select(Goal).where(Goal.engagement_id == eid))).scalars().all())
            fb_events = list(
                (
                    await session.execute(
                        select(ActivityEvent).where(ActivityEvent.engagement_id == eid, ActivityEvent.kind == "decomposer_fallback")
                    )
                ).scalars().all()
            )
            return goals, fb_events

        goals, fb_events = await run_read_tx(session_factory, _q)
        assert len(goals) == 4
        subgoals = [g for g in goals if g.parent_id is not None]
        assert {g.title for g in subgoals} == set(FALLBACK_PHASE_TITLES)
        assert len(fb_events) == 1
        assert fb_events[0].payload["goal_count"] == 4
        assert fb_events[0].payload["reason"]

        await dec.ensure_goals(eid)
        goals2, fb2 = await run_read_tx(session_factory, _q)
        assert len(goals2) == 4 and len(fb2) == 1
        assert len(srv.requests) == 2
    finally:
        await pool.aclose()
        srv.stop()


class _ScriptedPool:
    """Minimal compatible pool returning scripted JSON strings via complete()."""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls: list[dict] = []

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        if not self.scripts:
            item = {"think_summary": "no more", "plan_updates": [], "emit_intents": [], "prove_goals": []}
        else:
            item = self.scripts.pop(0)
        if callable(item):
            item = item(kwargs)
        return SimpleNamespace(content=item if isinstance(item, str) else json.dumps(item))


async def test_planner_real_pool_context_json_and_partial_batch_db_rules(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        eid_a = await _seed_eng(
            session_factory,
            str(uuid.uuid4()),
            scope={"allowed_networks": ["127.0.0.1/32"]},
            config={"max_new_intents_per_wake": 12, "max_open_intents": 30},
        )
        eid_b = await _seed_eng(session_factory, str(uuid.uuid4()))
        ga1 = await _seed_goal(session_factory, eid_a, "Map lab perimeter")
        gb1 = await _seed_goal(session_factory, eid_b, "Other task goal")

        asset_a_id = str(uuid.uuid4())
        asset_b_id = str(uuid.uuid4())
        fa1_id = str(uuid.uuid4())
        fa_ret_id = str(uuid.uuid4())
        fb1_id = str(uuid.uuid4())

        async def _seed_assets_facts(session):
            session.add(AssetNode(id=asset_a_id, node_type="ip", value="127.0.0.1", in_scope=True))
            session.add(AssetNode(id=asset_b_id, node_type="ip", value="127.0.0.2", in_scope=True))
            await session.flush()
            session.add(EngagementAsset(engagement_id=eid_a, asset_node_id=asset_a_id, source="manual", in_scope=True))
            session.add(EngagementAsset(engagement_id=eid_b, asset_node_id=asset_b_id, source="manual", in_scope=True))
            session.add(Fact(id=fa1_id, engagement_id=eid_a, statement="Valid fact on task A", provenance="agent_reported"))
            session.add(
                Fact(
                    id=fa_ret_id,
                    engagement_id=eid_a,
                    statement="Retracted fact on task A",
                    provenance="agent_reported",
                    retracted_at=datetime.now(timezone.utc),
                )
            )
            session.add(Fact(id=fb1_id, engagement_id=eid_b, statement="Fact on task B", provenance="agent_reported"))
            session.add(
                TaskPlan(
                    id=str(uuid.uuid4()),
                    engagement_id=eid_a,
                    step_key="s1",
                    position=1,
                    title="First step",
                    status="pending",
                    depends_on_keys=[],
                )
            )
            session.add(
                TaskPlan(
                    id=str(uuid.uuid4()),
                    engagement_id=eid_a,
                    step_key="s3",
                    position=3,
                    title="Depends on fact step",
                    status="pending",
                    depends_on_keys=[],
                )
            )

        await run_write_tx(session_factory, _seed_assets_facts)
        await _seed_profile(session_factory, "p-planner-db", srv.base_url)
        await pool.reload_from_db()

        scripted_payloads: list[dict] = []
        captured_contexts: list[dict] = []

        def responder(protocol, body):
            last_user = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
            ctx = json.loads(last_user)  # pure JSON user content must always parse
            captured_contexts.append(ctx)
            item = scripted_payloads.pop(0)
            if callable(item):
                item = item(ctx)
            return {"content": json.dumps(item), "usage": {"prompt_tokens": 30, "completion_tokens": 20}}

        srv.responder = responder
        planner = Planner(pool, session_factory)
        pc = PolicyCenter(EngagementScope.from_dict({"allowed_networks": ["127.0.0.1/32"]}), revision=1, mode="guided")

        def batch1(ctx):
            goals_in_ctx = [g for g in ctx["goals"] if g["id"] == ga1]
            assert len(goals_in_ctx) == 1
            assert "fact_count_total" in ctx and ctx["fact_count_total"] >= 1
            assert "coverage" in ctx and {"tested", "total", "pct"} <= set(ctx["coverage"].keys())
            assert "intents_total_count" in ctx
            return {
                "think_summary": "mixed validity batch",
                "plan_updates": [
                    {"action": "upsert_step", "step_key": "s2", "position": 2, "title": "Second step", "depends_on_keys": ["s1"]}
                ],
                "emit_intents": [
                    {"instruction": "http://127.0.0.1:8080/dep-s2", "goal_id": ga1, "plan_step_key": "s2"},
                    {"instruction": "http://127.0.0.1:8080/fact-b", "goal_id": ga1, "depends_on_fact_ids": [fb1_id]},
                    {"instruction": "http://127.0.0.1:8080/fact-ret", "goal_id": ga1, "depends_on_fact_ids": [fa_ret_id]},
                    {"instruction": "http://127.0.0.1:8080/asset-b", "goal_id": ga1, "asset_ids": [asset_b_id]},
                    {"instruction": "http://127.0.0.1:8080/bad-goal", "goal_id": gb1},
                    {"instruction": "http://127.0.0.1:8080/halluc-goal", "goal_id": str(uuid.uuid4())},
                    {"instruction": "Probe http://10.99.99.99/x target", "goal_id": ga1},
                    {"instruction": "Enumerate http://127.0.0.1:8080/sibling target", "goal_id": ga1, "asset_ids": [asset_a_id]},
                ],
                "prove_goals": [],
            }

        scripted_payloads.append(batch1)
        res1 = await planner.wake(
            eid_a,
            reason="operator",
            policy_center=pc,
            graph_change_seq=1,
            last_wake_graph_change_seq=0,
            force_llm=True,
        )
        assert res1["emitted_intents"] == 1, str(res1)
        assert res1["rejected_intents"] == 7

        async def _intents_for_a(session):
            return list((await session.execute(select(Intent).where(Intent.engagement_id == eid_a))).scalars().all())

        intents_after_b1 = await run_read_tx(session_factory, _intents_for_a)
        assert len(intents_after_b1) == 1
        only_intent = intents_after_b1[0]
        assert "sibling" in only_intent.instruction
        assert only_intent.status == "queued"

        async def _check_batch1(session):
            plan_s2 = (
                await session.execute(select(TaskPlan).where(TaskPlan.engagement_id == eid_a, TaskPlan.step_key == "s2"))
            ).scalar_one()
            wakes = list(
                (
                    await session.execute(
                        select(ActivityEvent).where(ActivityEvent.engagement_id == eid_a, ActivityEvent.kind == "planner.wake")
                    )
                ).scalars().all()
            )
            edges = list(
                (
                    await session.execute(
                        select(ExplorationEdge).where(
                            ExplorationEdge.engagement_id == eid_a, ExplorationEdge.dst_id == only_intent.id
                        )
                    )
                ).scalars().all()
            )
            return plan_s2, wakes[-1].payload, edges

        plan_s2, wake_payload, edges_b1 = await run_read_tx(session_factory, _check_batch1)
        assert plan_s2.depends_on_keys == ["s1"] and plan_s2.status == "pending"
        rejected_reasons = set(wake_payload["rejected"])
        assert {
            "plan_dependency_unmet",
            "depends_on_facts_missing",
            "invalid_or_cross_engagement_asset",
            "invalid_goal_id",
            "out_of_scope_target",
        } <= rejected_reasons
        assert any(e.src_type == "goal" and e.relation == "spawns" and e.src_id == ga1 for e in edges_b1)

        # Batch 2: mark s1 done in SAME batch then emit intent for s2 (accepted).
        # Also verify valid depends_on_fact_ids creates derived_from lineage (not depends_on).
        def batch2(ctx):
            assert any(t["step_key"] == "s1" for t in ctx["task_plans"])
            return {
                "think_summary": "dependency now satisfied",
                "plan_updates": [{"action": "mark_status", "step_key": "s1", "status": "done"}],
                "emit_intents": [
                    {
                        "instruction": "http://127.0.0.1:8080/after-s1",
                        "goal_id": ga1,
                        "plan_step_key": "s2",
                        "depends_on_fact_ids": [fa1_id],
                    }
                ],
                "prove_goals": [],
            }

        scripted_payloads.append(batch2)
        res2 = await planner.wake(
            eid_a,
            reason="graph_change",
            policy_center=pc,
            graph_change_seq=2,
            last_wake_graph_change_seq=1,
        )
        assert res2["emitted_intents"] == 1
        new_iid = res2["intent_ids"][0]

        async def _check_batch2(session):
            s2 = (await session.execute(select(TaskPlan).where(TaskPlan.engagement_id == eid_a, TaskPlan.step_key == "s2"))).scalar_one()
            s1 = (await session.execute(select(TaskPlan).where(TaskPlan.engagement_id == eid_a, TaskPlan.step_key == "s1"))).scalar_one()
            rels = list(
                (
                    await session.execute(
                        select(ExplorationEdge.relation).where(
                            ExplorationEdge.src_id == fa1_id, ExplorationEdge.dst_id == new_iid
                        )
                    )
                ).scalars().all()
            )
            return s2, s1, rels

        s2_after, s1_after, rels = await run_read_tx(session_factory, _check_batch2)
        assert s1_after.status == "done"
        assert s2_after.intent_id == new_iid and s2_after.status == "in_progress"
        assert rels == ["derived_from"]
        assert captured_contexts[0]["verified_findings"] == []
    finally:
        await pool.aclose()
        srv.stop()


async def test_planner_open_cap_and_duplicate_instruction_rejected(session_factory, test_env):
    eid = await _seed_eng(
        session_factory,
        str(uuid.uuid4()),
        config={"max_open_intents": 3, "max_new_intents_per_wake": 10},
    )
    gid = await _seed_goal(session_factory, eid, "Recon goal")

    async def _seed_open(session):
        session.add(Intent(engagement_id=eid, goal_id=gid, instruction="Repeat me exactly", status="queued", priority=5, max_attempts=2))
        session.add(Intent(engagement_id=eid, goal_id=gid, instruction="Other queued task", status="queued", priority=5, max_attempts=2))

    await run_write_tx(session_factory, _seed_open)
    pool = _ScriptedPool(
        [
            {
                "think_summary": "cap check",
                "plan_updates": [],
                "emit_intents": [
                    {"instruction": "Repeat me exactly", "goal_id": gid},
                    {"instruction": "Brand new recon alpha", "goal_id": gid},
                    {"instruction": "Brand new recon beta", "goal_id": gid},
                    {"instruction": "Brand new recon gamma", "goal_id": gid},
                ],
                "prove_goals": [],
            }
        ]
    )
    planner = Planner(pool, session_factory)
    pc = PolicyCenter(EngagementScope.from_dict({"allowed_networks": ["127.0.0.1/32"]}))
    res = await planner.wake(eid, reason="operator", policy_center=pc, force_llm=True)
    assert res["emitted_intents"] == 1
    assert "duplicate_open_instruction" in res["rejected"]
    assert "open_cap_reached" in res["rejected"]

    async def _q(session):
        queued = list(
            (await session.execute(select(Intent).where(Intent.engagement_id == eid, Intent.status == "queued"))).scalars().all()
        )
        return queued

    queued_rows = await run_read_tx(session_factory, _q)
    assert len(queued_rows) == 3


async def test_prove_goals_validation_real_findings_evidence_and_all_roots_proven(session_factory, test_env):
    eid_a = await _seed_eng(session_factory, str(uuid.uuid4()), scope={"allowed_networks": ["127.0.0.1/32"]})
    eid_b = await _seed_eng(session_factory, str(uuid.uuid4()), scope={"allowed_networks": ["10.1.0.0/24"]})
    g_vuln = await _seed_goal(session_factory, eid_a, "Confirm IDOR vulnerability on item endpoint")
    g_nonvuln = await _seed_goal(session_factory, eid_a, "Map external perimeter services", criteria=["Two anchored service facts"])
    g_b = await _seed_goal(session_factory, eid_b, "Task B goal")

    asset_a = str(uuid.uuid4())
    asset_b = str(uuid.uuid4())

    async def _seed_base(session):
        session.add(AssetNode(id=asset_a, node_type="ip", value="127.0.0.1", in_scope=True))
        session.add(AssetNode(id=asset_b, node_type="ip", value="10.1.0.5", in_scope=True))
        await session.flush()
        session.add(EngagementAsset(engagement_id=eid_a, asset_node_id=asset_a, source="manual", in_scope=True))
        session.add(EngagementAsset(engagement_id=eid_b, asset_node_id=asset_b, source="manual", in_scope=True))
        # Two non-retracted facts anchored to in-scope asset A (non-finding proof path support).
        await create_fact(session, engagement_id=eid_a, statement="Port 80 HTTP service responds on 127.0.0.1", asset_ids=[asset_a])
        await create_fact(session, engagement_id=eid_a, statement="Root page returns Acme Demo Shop HTML", asset_ids=[asset_a])
        # Retracted fact should not count as a third fact or bypass checks.
        # Task B asset evidence for cross-engagement checks.
        art_b = await save_artifact(session, b"task b response bytes", engagement_id=eid_b)
        ev_b = Evidence(
            id=str(uuid.uuid4()),
            engagement_id=eid_b,
            tool_name="http_request",
            source="http_request:test",
            acquired_at=datetime.now(timezone.utc),
            sha256=art_b.sha256,
            artifact_id=art_b.id,
            retention="standard",
        )
        session.add(ev_b)
        await session.flush()
        fnd_b = await propose_candidate_finding(
            session,
            engagement_id=eid_b,
            title="Task B candidate/verified finding",
            severity="medium",
            asset_ids=[asset_b],
            evidence_ids=[ev_b.id],
        )
        await verify_finding(session, finding_id=fnd_b.id, reviewer="reviewer", method="human", evidence_ids=[ev_b.id])

        # Task A real candidate finding with evidence -> verify -> verified finding.
        art_a = await save_artifact(session, b"task a IDOR proof body containing flag", engagement_id=eid_a)
        ev_a = Evidence(
            id=str(uuid.uuid4()),
            engagement_id=eid_a,
            tool_name="http_request",
            source="http_request:item2",
            acquired_at=datetime.now(timezone.utc),
            sha256=art_a.sha256,
            artifact_id=art_a.id,
            retention="standard",
        )
        session.add(ev_a)
        await session.flush()
        fnd_a = await propose_candidate_finding(
            session,
            engagement_id=eid_a,
            title="IDOR item disclosure",
            severity="high",
            asset_ids=[asset_a],
            evidence_ids=[ev_a.id],
        )
        verified_rec = await verify_finding(
            session, finding_id=fnd_a.id, reviewer="reviewer", method="human", evidence_ids=[ev_a.id]
        )
        assert verified_rec is not None

        # Unverified candidate finding on task A (never verified).
        art_c = await save_artifact(session, b"unverified candidate output", engagement_id=eid_a)
        ev_c = Evidence(
            id=str(uuid.uuid4()),
            engagement_id=eid_a,
            tool_name="http_request",
            source="http_request:cand",
            acquired_at=datetime.now(timezone.utc),
            sha256=art_c.sha256,
            artifact_id=art_c.id,
            retention="standard",
        )
        session.add(ev_c)
        await session.flush()
        cand_a = await propose_candidate_finding(
            session,
            engagement_id=eid_a,
            title="Unverified IDOR candidate",
            severity="medium",
            asset_ids=[asset_a],
            evidence_ids=[ev_c.id],
        )
        return ev_b.id, fnd_b.id, ev_a.id, fnd_a.id, ev_c.id, cand_a.id

    ev_b_id, fnd_b_id, ev_a_id, fnd_a_id, ev_c_id, cand_a_id = await run_write_tx(session_factory, _seed_base)
    assert fnd_a_id and fnd_b_id

    pc = PolicyCenter(EngagementScope.from_dict({"allowed_networks": ["127.0.0.1/32"]}))

    # Round 1: reject cross-task evidence, unverified finding, cross-task verified finding; prove vuln via verified finding with auto evidence_ids.
    pool1 = _ScriptedPool(
        [
            {
                "think_summary": "proof batch 1",
                "plan_updates": [],
                "emit_intents": [],
                "prove_goals": [
                    {"goal_id": g_vuln, "finding_ids": [], "evidence_ids": [ev_b_id]},
                    {"goal_id": g_vuln, "finding_ids": [cand_a_id], "evidence_ids": [ev_c_id]},
                    {"goal_id": g_vuln, "finding_ids": [fnd_b_id], "evidence_ids": []},
                    {"goal_id": g_nonvuln, "finding_ids": [], "evidence_ids": [ev_b_id]},
                    {"goal_id": g_vuln, "finding_ids": [fnd_a_id], "evidence_ids": []},
                ],
            }
        ]
    )
    planner1 = Planner(pool1, session_factory)
    r1 = await planner1.wake(eid_a, reason="operator", policy_center=pc, force_llm=True)
    assert r1["proven_goal_ids"] == [g_vuln]
    assert r1["all_root_goals_proven"] is False
    assert "invalid_or_cross_engagement_evidence" in r1["rejected"]
    assert "verified_finding_required" in r1["rejected"]

    async def _g_status(session):
        ga = await session.get(Goal, g_vuln)
        gb = await session.get(Goal, g_nonvuln)
        return ga.status, ga.proven_by, gb.status

    ga_status, proven_by, gb_status = await run_read_tx(session_factory, _g_status)
    assert ga_status == "proven" and proven_by["evidence_ids"] == [ev_a_id]
    assert gb_status == "active"

    # Round 2: non-finding goal proven with 2 anchored in-scope facts and evidence_ids=[] -> all roots proven.
    pool2 = _ScriptedPool(
        [
            {
                "think_summary": "prove non finding root",
                "plan_updates": [],
                "emit_intents": [],
                "prove_goals": [{"goal_id": g_nonvuln, "finding_ids": [], "evidence_ids": []}],
            }
        ]
    )
    planner2 = Planner(pool2, session_factory)
    r2 = await planner2.wake(eid_a, reason="operator", policy_center=pc, force_llm=True)
    assert r2["all_root_goals_proven"] is True
    assert g_nonvuln in r2["proven_goal_ids"]

    async def _verify_edges_events(session):
        edges = list(
            (
                await session.execute(
                    select(ExplorationEdge).where(
                        ExplorationEdge.engagement_id == eid_a,
                        ExplorationEdge.relation == "proves",
                        ExplorationEdge.dst_id.in_([g_vuln, g_nonvuln]),
                    )
                )
            ).scalars().all()
        )
        events = list(
            (
                await session.execute(
                    select(ActivityEvent).where(ActivityEvent.engagement_id == eid_a, ActivityEvent.kind == "goal.proven")
                )
            ).scalars().all()
        )
        fb_check = await session.get(Fact, (await session.execute(select(Fact.id).where(Fact.engagement_id == eid_a).limit(1))).scalar_one())
        assert fb_check is not None
        return edges, events

    edges, events = await run_read_tx(session_factory, _verify_edges_events)
    assert any(e.src_type == "finding" and e.src_id == fnd_a_id and e.dst_id == g_vuln for e in edges)
    assert any(e.src_type == "fact" and e.dst_id == g_nonvuln for e in edges)
    assert len(events) == 2

    # Unused g_b reference sanity (isolation of other task goals).
    async def _gb_untouched(session):
        return (await session.get(Goal, g_b)).status

    assert await run_read_tx(session_factory, _gb_untouched) == "active"


async def test_fingerprint_deterministic_changes_and_wake_suppression(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        srv.responder = lambda protocol, body: {
            "content": json.dumps({"think_summary": "ok", "plan_updates": [], "emit_intents": [], "prove_goals": []})
        }
        await _seed_profile(session_factory, "p-fp", srv.base_url)
        eid = await _seed_eng(session_factory, str(uuid.uuid4()))
        gid = await _seed_goal(session_factory, eid, "Root goal for fingerprint")
        iid = str(uuid.uuid4())

        async def _seed_state(session):
            session.add(Intent(id=iid, engagement_id=eid, goal_id=gid, instruction="Open queued intent", status="queued", priority=5, max_attempts=2))
            session.add(
                TaskPlan(
                    id=str(uuid.uuid4()),
                    engagement_id=eid,
                    step_key="s1",
                    position=1,
                    title="Unblocked pending step",
                    status="pending",
                    depends_on_keys=[],
                )
            )
            await create_fact(session, engagement_id=eid, statement="Initial fact one", asset_ids=[])

        await run_write_tx(session_factory, _seed_state)
        await pool.reload_from_db()

        planner = Planner(pool, session_factory)

        async def _fp(s):
            return await planner.compute_state_fingerprint(s, eid)

        fp1, parts1 = await run_read_tx(session_factory, _fp)
        fp2, _ = await run_read_tx(session_factory, _fp)
        assert fp1 == fp2 and len(fp1) == 64

        async def _add_fact(session):
            await create_fact(session, engagement_id=eid, statement="Newly discovered fact changes fingerprint", asset_ids=[])

        await run_write_tx(session_factory, _add_fact)
        fp3, _ = await run_read_tx(session_factory, _fp)
        assert fp3 != fp1

        pc = PolicyCenter(EngagementScope.from_dict({"allowed_networks": ["127.0.0.1/32"]}))
        before_reqs = len(srv.requests)
        res = await planner.wake(
            eid,
            reason="graph_change",
            policy_center=pc,
            graph_change_seq=7,
            last_wake_graph_change_seq=7,
            force_llm=False,
        )
        assert res["llm_called"] is False and res["skipped"] is True and res["wake_suppressed"] is True
        assert len(srv.requests) == before_reqs

        # Bump graph_change_seq -> calls LLM.
        res_bump = await planner.wake(
            eid,
            reason="graph_change",
            policy_center=pc,
            graph_change_seq=8,
            last_wake_graph_change_seq=7,
            force_llm=False,
        )
        assert res_bump["llm_called"] is True
        assert len(srv.requests) == before_reqs + 1

        # Complete open intent with equal seq and force_llm=False -> open_count==0 so LLM called.
        async def _complete_open(session):
            row = await session.get(Intent, iid)
            row.status = "completed"
            row.finished_at = datetime.now(timezone.utc)

        await run_write_tx(session_factory, _complete_open)
        # Also remove unblocked pending step so suppression predicate cannot hold.
        async def _done_plan(session):
            p = (await session.execute(select(TaskPlan).where(TaskPlan.engagement_id == eid))).scalar_one()
            p.status = "done"

        await run_write_tx(session_factory, _done_plan)
        res_no_open = await planner.wake(
            eid,
            reason="graph_change",
            policy_center=pc,
            graph_change_seq=8,
            last_wake_graph_change_seq=8,
            force_llm=False,
        )
        assert res_no_open["llm_called"] is True
        assert len(srv.requests) == before_reqs + 2

        async def _latest_wake_llm_flag(session):
            rows = list(
                (
                    await session.execute(
                        select(ActivityEvent)
                        .where(ActivityEvent.engagement_id == eid, ActivityEvent.kind == "planner.wake")
                        .order_by(ActivityEvent.id.desc())
                        .limit(5)
                    )
                ).scalars().all()
            )
            return [r.payload.get("llm_called") for r in rows]

        flags = await run_read_tx(session_factory, _latest_wake_llm_flag)
        assert False in flags and True in flags
    finally:
        await pool.aclose()
        srv.stop()


async def test_custom_role_prompt_from_role_configs_used_by_decomposer(session_factory, test_env):
    srv = MockLLMServer()
    pool = LLMProfilePool(session_factory)
    try:
        seen_sys: list[str] = []

        def responder(protocol, body):
            sys_msgs = [m["content"] for m in body["messages"] if m["role"] == "system"]
            seen_sys.extend(sys_msgs)
            return {"content": json.dumps({"goals": [{"title": "Custom prompt goal", "completion_criteria": ["c"]}]})}

        srv.responder = responder
        await _seed_profile(session_factory, "p-role-cfg", srv.base_url)

        async def _seed_rc(session):
            session.add(
                RoleConfig(
                    role="decomposer",
                    system_prompt="OPERATOR CUSTOM DECOMPOSER PROMPT MARKER 123",
                    prompt_is_custom=True,
                    extra={},
                )
            )

        await run_write_tx(session_factory, _seed_rc)
        eid = await _seed_eng(session_factory, str(uuid.uuid4()))
        await pool.reload_from_db()
        dec = GoalDecomposer(pool, session_factory)
        await dec.ensure_goals(eid)
        assert any("OPERATOR CUSTOM DECOMPOSER PROMPT MARKER 123" in s for s in seen_sys)
    finally:
        await pool.aclose()
        srv.stop()
