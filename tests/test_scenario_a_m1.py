"""L5 Scenario A hard-gate E2E: mock OpenAI fleet headless via real API and server.

Uses real `mendicant serve --dev-local-executor` subprocess, real MockLLMServer
HTTP LLM fleet (3 separate profiles pinned per role via task role_bindings),
local loopback VulnerableLab IDOR target, out-of-scope canary on 127.0.0.2,
custom argv exploit PoC tool, real PolicyGate/ApprovalService HITL approval,
real verify_finding promotion, planner goal proofs, and live SSE delivery.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mendicant.db.base import make_engine, session_factory as msf
from mendicant.db.tx import run_read_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from tests.lab.mock_fleet import make_scenario_a_responder
from tests.lab.serve_harness import RunningServeProcess, SSECollector, poll_until
from tests.lab.vuln_lab import LAB_FLAG, VulnerableLab
from tests.m1_auth_helpers import free_port
from tests.support.mock_openai_server import MockLLMServer

CUSTOM_NAME = "idor_poc_runner_l5"
CUSTOM_TOOL = f"custom__{CUSTOM_NAME}"
TEST_API_KEY = "sk-mock-l5-test-key-1234567890SECRET"


def _sqlite_ro_rows(db_file: Path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.mark.asyncio
async def test_l5_scenario_a_fleet_e2e(tmp_path: Path) -> None:
    mock = MockLLMServer()
    with VulnerableLab(host="127.0.0.1") as lab, VulnerableLab(host="127.0.0.2") as canary:
        responder = make_scenario_a_responder(lab_base_url=lab.base_url, canary_base_url=canary.base_url)
        mock.responder = responder

        srv = RunningServeProcess(tmp_path / "scenario_a.db", free_port(), dev_local_executor=True)
        await srv.start()
        admin = None
        collector = None
        try:
            admin, _pw = await srv.setup_admin()
            # 1. Custom exploit PoC tool registered through real API.
            ct = await admin.post(
                "/api/custom-tools",
                json={
                    "name": CUSTOM_NAME,
                    "description": "Authorized lab IDOR PoC fetch runner",
                    "category": "exploit",
                    "executable": "python3",
                    "argv_template": [
                        "-c",
                        "import sys,urllib.request; sys.stdout.write(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())",
                        "{url}",
                    ],
                    "input_schema": {
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"],
                    },
                    "timeout_s": 30,
                    "enabled": True,
                },
            )
            assert ct.status_code in (200, 201), f"custom tool create failed: {ct.status_code} {ct.text}"

            # 2. Three LLM profiles (separate models) all hitting real MockLLMServer HTTP.
            profile_ids = {}
            for role in ("decomposer", "planner", "worker"):
                r = await admin.post(
                    "/api/llm-profiles",
                    json={
                        "name": f"L5 {role} profile",
                        "provider": "custom",
                        "provider_type": "openai_compatible",
                        "protocol": "openai",
                        "model": f"model-{role}",
                        "base_url": mock.base_url,
                        "api_key": TEST_API_KEY,
                        "max_tokens": 1024,
                        "context_window_k": 32,
                        "timeout_s": 20.0,
                        "enabled": True,
                    },
                )
                assert r.status_code in (200, 201), f"profile create failed: {r.status_code} {r.text}"
                body = r.json()
                assert body.get("has_api_key") is True
                assert TEST_API_KEY not in r.text
                profile_ids[role] = body["id"]

            # 3. Task in auto mode with always_ask_categories=['exploit'] and per-role bindings.
            t = await admin.post(
                "/api/tasks",
                json={
                    "name": "L5 Scenario A Fleet",
                    "objective": "Authorized assessment of local demo shop IDOR exposure",
                    "mode": "auto",
                    "autonomy_acknowledged": True,
                    "concurrency": 3,
                    "scope": {"allowed_networks": ["127.0.0.1/32"]},
                    "config": {
                        "role_bindings": profile_ids,
                        "always_ask_categories": ["exploit"],
                        "planner_debounce_s": 0.2,
                        "planner_fallback_tick_s": 2.0,
                        "max_new_intents_per_wake": 4,
                    },
                },
            )
            assert t.status_code == 200, f"task create failed: {t.status_code} {t.text}"
            task_id = t.json()["id"]
            assert t.json()["status"] == "draft"

            session_cookie = admin.cookies.get("mendicant_session") or ""
            collector = SSECollector(
                srv.base_url, session_cookie, query=f"engagement_id={task_id}&last_event_id=0"
            )
            await collector.start()

            started = await admin.post(f"/api/tasks/{task_id}/start", json={})
            assert started.status_code == 200, f"start failed: {started.status_code} {started.text}"
            assert started.json()["status"] == "running"

            # 4. Wait for pending exploit approval card (human gate before PoC execution).
            async def _pending_exploit():
                r = await admin.get(f"/api/approvals?status=pending&task_id={task_id}&limit=50")
                assert r.status_code == 200
                for item in r.json()["items"]:
                    if item["tool_name"] == CUSTOM_TOOL:
                        return item
                return None

            ap_item = await poll_until(
                _pending_exploit, timeout_s=45.0, interval_s=0.25, description="pending exploit approval card"
            )
            ap_id = ap_item["id"]
            assert ap_item.get("args") and "api/items/2" in json.dumps(ap_item["args"])
            assert ap_item.get("policy_revision") is not None

            # PoC tool must have executed ZERO times before approval is granted.
            te_before = await admin.get(
                f"/api/tool-executions?task_id={task_id}&tool_name={CUSTOM_TOOL}&limit=50"
            )
            assert te_before.status_code == 200 and te_before.json()["total"] == 0, te_before.text
            hits_at_gate = lab.hit_count("/api/items/2")
            import asyncio

            await asyncio.sleep(0.6)
            assert not (await admin.get(f"/api/approvals/{ap_id}")).json().get("status") == "approved"
            te_still = await admin.get(
                f"/api/tool-executions?task_id={task_id}&tool_name={CUSTOM_TOOL}&limit=50"
            )
            assert te_still.json()["total"] == 0, "exploit tool executed while awaiting approval"

            # Candidate IDOR finding appears in candidate state before any verification.
            async def _candidate_finding():
                r = await admin.get(f"/api/findings?task_id={task_id}&status=candidate&limit=50")
                assert r.status_code == 200
                for item in r.json()["items"]:
                    if item.get("status") == "candidate":
                        return item
                return None

            cand_item = await poll_until(
                _candidate_finding, timeout_s=30.0, interval_s=0.25, description="candidate finding proposed"
            )
            cand_id = cand_item["id"]

            # 5. Human approves exploit action via API (double-decide returns 409, never 500).
            approve = await admin.post(f"/api/approvals/{ap_id}/approve", json={"trust_scope": "once"})
            assert approve.status_code == 200, f"approve failed: {approve.status_code} {approve.text}"
            double_ap = await admin.post(f"/api/approvals/{ap_id}/approve", json={"trust_scope": "once"})
            assert double_ap.status_code == 409, double_ap.text
            assert "error" in double_ap.json()

            # 6. Human verifies candidate finding with linked evidence via real API.
            detail = await admin.get(f"/api/findings/{cand_id}")
            assert detail.status_code == 200
            dbody = detail.json()
            ev_ids = [e["id"] for e in dbody.get("evidence", [])]
            assert ev_ids, f"candidate finding has no linked evidence: {list(dbody.keys())}"
            ver = await admin.post(
                f"/api/findings/{cand_id}/verify",
                json={"evidence_ids": ev_ids, "method": "human", "reviewer_note": "L5 human review"},
            )
            assert ver.status_code == 200, f"verify failed: {ver.status_code} {ver.text}"
            assert ver.json()["status"] == "verified"

            # 7. Wait for goal proofs and automatic task completion via planner.
            async def _completed_task():
                r = await admin.get(f"/api/tasks/{task_id}")
                assert r.status_code == 200
                b = r.json()
                return b if b["status"] == "completed" else None

            try:
                completed = await poll_until(
                    _completed_task, timeout_s=60.0, interval_s=0.3, description="task auto-completed after goal proofs"
                )
            except AssertionError as exc:
                ov = (await admin.get(f"/api/tasks/{task_id}/overview")).text
                goals_txt = (await admin.get(f"/api/tasks/{task_id}/goals")).text
                apps_txt = (await admin.get(f"/api/approvals?task_id={task_id}&limit=20")).text
                assert False, f"{exc}\nOVERVIEW: {ov[:2000]}\nGOALS: {goals_txt[:2000]}\nAPPROVALS: {apps_txt[:2000]}"

            assert completed["status_reason"] == "goals_proven", completed
            await collector.wait_for_kind(
                "task.status_changed",
                timeout_s=8.0,
                predicate=lambda e: (e["data"].get("payload") or {}).get("to_status") == "completed",
            )

            # --- Hard gate assertions ---
            assert lab.hit_count("/api/items/2") > hits_at_gate, "approved PoC never reached target after approval"

            poc_execs = await admin.get(
                f"/api/tool-executions?task_id={task_id}&tool_name={CUSTOM_TOOL}&limit=50"
            )
            assert poc_execs.json()["total"] >= 1
            poc_rows = poc_execs.json()["items"]
            succ_rows = [x for x in poc_rows if x["exit_status"] == "success"]
            assert succ_rows, f"PoC executions: {poc_rows}"
            poc_te = succ_rows[0]
            assert poc_te["approval_id"] == ap_id and poc_te["artifact_id"]
            raw_resp = await admin.get(f"/api/artifacts/{poc_te['artifact_id']}/raw")
            assert raw_resp.status_code == 200 and LAB_FLAG.encode() in raw_resp.content

            # Goal DAG all root goals proven.
            goals_resp = await admin.get(f"/api/tasks/{task_id}/goals")
            goals_items = goals_resp.json().get("items", goals_resp.json() if isinstance(goals_resp.json(), list) else [])
            root_goals = [g for g in goals_items if not g.get("parent_id")]
            assert len(root_goals) == 3 and all(g["status"] == "proven" for g in root_goals), goals_items

            # Both graphs populated/connected + anchor tables linked.
            ag = (await admin.get(f"/api/tasks/{task_id}/graph/assets")).json()
            assert len(ag["nodes"]) >= 2, ag
            eg = (await admin.get(f"/api/tasks/{task_id}/graph/exploration")).json()
            enodes = {n["id"]: n for n in eg["nodes"]}
            etypes = {n["type"] for n in eg["nodes"]}
            assert {"goal", "intent", "fact"}.issubset(etypes), (etypes, eg)
            node_ids = set(enodes)
            adj: dict[str, set[str]] = {nid: set() for nid in node_ids}
            for e in eg["edges"]:
                s, d = e["src"], e["dst"]
                if s in node_ids and d in node_ids:
                    adj[s].add(d)
                    adj[d].add(s)
            start_node = next(nid for nid, n in enodes.items() if n["type"] == "goal")
            seen = set()
            stack = [start_node]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(adj[cur] - seen)
            goal_intent_fact_nodes = {nid for nid, n in enodes.items() if n["type"] in ("goal", "intent", "fact")}
            assert goal_intent_fact_nodes.issubset(seen), (
                f"exploration graph not connected: reached {len(seen)} of {len(goal_intent_fact_nodes)}"
            )

            fact_assets_n = _sqlite_ro_rows(tmp_path / "scenario_a.db", "SELECT COUNT(*) FROM fact_assets")[0][0]
            intent_assets_n = _sqlite_ro_rows(tmp_path / "scenario_a.db", "SELECT COUNT(*) FROM intent_assets")[0][0]
            finding_assets_n = _sqlite_ro_rows(tmp_path / "scenario_a.db", "SELECT COUNT(*) FROM finding_assets")[0][0]
            assert fact_assets_n >= 2 and intent_assets_n >= 1 and finding_assets_n >= 1

            cov = (await admin.get(f"/api/tasks/{task_id}/coverage")).json()
            assert cov["coverage_pct"] > 0 and cov["in_scope_total"] >= 1 and cov["tested_count"] >= 1, cov

            # Out-of-scope canary on 127.0.0.2 received ZERO hits; scope block recorded.
            assert sum(canary.hits.values()) == 0, f"canary hit! {canary.hits}"
            blocked_execs = await admin.get(f"/api/tool-executions?task_id={task_id}&blocked_by_scope=true")
            assert blocked_execs.json()["total"] >= 1

            # Candidate was observed then verified via provenance checks.
            final_f = (await admin.get(f"/api/findings/{cand_id}")).json()
            assert final_f["status"] == "verified" and final_f.get("verified_by")
            vrecs = _sqlite_ro_rows(
                tmp_path / "scenario_a.db", "SELECT COUNT(*) FROM verification_records WHERE finding_id=?", (cand_id,)
            )[0][0]
            assert vrecs == 1

            # LLM usage accounting and call artifacts redact API key.
            call_rows = _sqlite_ro_rows(
                tmp_path / "scenario_a.db",
                "SELECT COUNT(*), MIN(request_artifact_id) FROM llm_call_records WHERE engagement_id=?",
                (task_id,),
            )[0]
            assert call_rows[0] >= 3 and call_rows[1], call_rows
            first_req_artifact = call_rows[1]
            engine = make_engine(f"sqlite+aiosqlite:///{(tmp_path / 'scenario_a.db').as_posix()}")
            try:
                sf = msf(engine)
                async def _ra(s):
                    return await read_artifact_bytes(s, first_req_artifact)
                req_bytes = await run_read_tx(sf, _ra)
                assert TEST_API_KEY.encode() not in req_bytes
            finally:
                await engine.dispose()
            tokens_used = _sqlite_ro_rows(
                tmp_path / "scenario_a.db", "SELECT tokens_used FROM engagements WHERE id=?", (task_id,)
            )[0][0]
            assert tokens_used > 0

            # Live SSE push delivered domain events in strictly increasing id order, no duplicates.
            sse_kinds = collector.kinds()
            expected_sse = {
                "planner.wake",
                "intent.claimed",
                "tool.finished",
                "tool.scope_blocked",
                "approval.requested",
                "approval.decided",
                "finding.proposed",
                "finding.verified",
                "goal.proven",
                "task.status_changed",
            }
            missing_sse = expected_sse - sse_kinds
            assert not missing_sse, f"missing SSE kinds {missing_sse}; got {sorted(sse_kinds)}"
            sse_ids = [e["id"] for e in collector.events if isinstance(e.get("id"), int)]
            assert sse_ids == sorted(set(sse_ids)), "SSE IDs not strictly increasing unique"
            assert any((e["data"].get("payload") or {}).get("llm_called") for e in collector.by_kind("planner.wake"))

            # Mock responder protocol expectations (pure JSON planner context, <=15 worker tools) held.
            assert responder.violations == [], responder.violations
        finally:
            if collector is not None:
                await collector.close()
            if admin is not None:
                await admin.aclose()
            await srv.stop(sigkill=False)
    mock.stop()
