#!/usr/bin/env python3
"""Deterministic data seeding helpers for L6 Playwright tests.

Writes directly into the running server's SQLite database via SQLAlchemy Core
metadata tables (short immediate transactions; WAL mode allows concurrent access).
Outputs a single JSON object on stdout as the last line.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine, text  # noqa: E402

from mendicant.db.models import (  # noqa: E402
    ActivityEvent,
    AgentRecord,
    ChatMessage,
    ChatSession,
    Engagement,
    Evidence,
    ExplorationEdge,
    Fact,
    Finding,
    FindingAsset,
    FindingRetest,
    Goal,
    Intent,
    AssetNode,
    OversightConversation,
    OversightMessage,
    ToolApproval,
    WorkerRuntime,
    WorkerStep,
)


def insert_approval(
    conn, tool_name: str, args: dict, category: str, safety_class: str
) -> str:
    aid = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    conn.execute(
        ToolApproval.__table__.insert().values(
            {
                "id": aid,
                "tool_name": tool_name,
                "args": args,
                "args_sha256": "a" * 64,
                "policy_revision": 1,
                "metadata": {"category": category},
                "status": "pending",
                "safety_class": safety_class,
                "created_at": now,
                "expires_at": now + timedelta(hours=2),
            }
        )
    )
    return aid


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--work-dir", required=True)
    p.add_argument("--action", required=True)
    p.add_argument("--task-id", default="")
    p.add_argument("--value", default="")
    args = p.parse_args()

    work = Path(args.work_dir).resolve()
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    db_file = Path(state["db_file"])
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"timeout": 15})

    out: dict = {}
    with eng.begin() as conn:
        conn.exec_driver_sql("PRAGMA busy_timeout=15000")
        if args.action == "approvals":
            low = insert_approval(
                conn,
                "http_request",
                {"url": f"{state['lab_base_url']}/healthz", "method": "GET"},
                "active_recon",
                "active_recon",
            )
            exp = insert_approval(
                conn,
                "bash",
                {"command": "echo EXPLOIT_CMD_PREVIEW_123 --target 127.0.0.1"},
                "exploit",
                "high_impact",
            )
            out = {"low_id": low, "exp_id": exp}
        elif args.action == "one_low_approval":
            low = insert_approval(
                conn,
                "http_request",
                {"url": f"{state['lab_base_url']}/healthz", "method": "GET"},
                "active_recon",
                "active_recon",
            )
            out = {"low_id": low}
        elif args.action == "xss_finding":
            fid = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            xss_desc = (
                '<img src=x onerror="window.__xss=1"> and [click](javascript:alert(1))'
            )
            conn.execute(
                Finding.__table__.insert().values(
                    id=fid,
                    title="XSS Finding <script>window.__xss=9</script>",
                    severity="high",
                    status="verified",
                    engagement_id=args.task_id or None,
                    description=xss_desc,
                    reproduction_steps=f"Payload test: {xss_desc}",
                    remediation="Escape and sanitize output",
                    created_at=now,
                    updated_at=now,
                )
            )
            out = {"finding_id": fid}
        elif args.action == "retest_finding":
            fid = str(uuid.uuid4())
            node_id = str(uuid.uuid4())
            lab_url = f"{state['lab_base_url']}/api/items/2"
            now = datetime.now(timezone.utc)
            conn.execute(
                AssetNode.__table__.insert().values(
                    id=node_id,
                    value=lab_url,
                    node_type="endpoint",
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                Finding.__table__.insert().values(
                    id=fid,
                    title="L6 UI IDOR retest finding",
                    severity="high",
                    status="verified",
                    engagement_id=args.task_id or None,
                    description="Retest modal verification target",
                    reproduction_steps=f"curl -s {lab_url}",
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                FindingAsset.__table__.insert().values(
                    finding_id=fid, asset_node_id=node_id
                )
            )
            out = {"finding_id": fid}
        elif args.action == "graph_small":
            tid = args.task_id
            now = datetime.now(timezone.utc)
            gid = str(uuid.uuid4())
            conn.execute(
                Goal.__table__.insert().values(
                    id=gid,
                    engagement_id=tid,
                    title="Small graph root goal",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            intent_ids = [str(uuid.uuid4()) for _ in range(10)]
            for i, iid in enumerate(intent_ids):
                conn.execute(
                    Intent.__table__.insert().values(
                        id=iid,
                        engagement_id=tid,
                        instruction=f"Graph intent step {i} for lineage test",
                        status="queued",
                        created_at=now,
                        updated_at=now,
                    )
                )
            for idx in range(6):
                conn.execute(
                    ExplorationEdge.__table__.insert().values(
                        engagement_id=tid,
                        src_type="goal",
                        src_id=gid,
                        dst_type="intent",
                        dst_id=intent_ids[idx],
                        relation="spawns",
                    )
                )
            conn.execute(
                ExplorationEdge.__table__.insert().values(
                    engagement_id=tid,
                    src_type="intent",
                    src_id=intent_ids[0],
                    dst_type="intent",
                    dst_id=intent_ids[1],
                    relation="derived_from",
                )
            )
            conn.execute(
                ExplorationEdge.__table__.insert().values(
                    engagement_id=tid,
                    src_type="intent",
                    src_id=intent_ids[1],
                    dst_type="intent",
                    dst_id=intent_ids[2],
                    relation="yields",
                )
            )
            fact_id = str(uuid.uuid4())
            finding_id = str(uuid.uuid4())
            evidence_id = str(uuid.uuid4())
            conn.execute(
                Fact.__table__.insert().values(
                    id=fact_id,
                    engagement_id=tid,
                    statement="L6 deterministic graph fact: local fixture evidence is linked",
                    summary="L6 graph fact provenance fixture",
                    source_intent_id=intent_ids[0],
                    provenance="agent_reported",
                    importance=7,
                    metadata={},
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                Finding.__table__.insert().values(
                    id=finding_id,
                    intent_id=intent_ids[0],
                    engagement_id=tid,
                    title="L6 graph candidate finding",
                    severity="medium",
                    status="candidate",
                    description="Deterministic local browser fixture; no target interaction",
                    metadata={},
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                Evidence.__table__.insert().values(
                    id=evidence_id,
                    finding_id=finding_id,
                    intent_id=intent_ids[0],
                    engagement_id=tid,
                    tool_name="http_request",
                    source="local deterministic fixture",
                    acquired_at=now,
                    sha256="5" * 64,
                    retention="standard",
                    content_preview="Safe local fixture evidence",
                    metadata={},
                    created_at=now,
                )
            )
            for src_type, src_id, dst_type, dst_id, relation in (
                ("intent", intent_ids[0], "fact", fact_id, "yields"),
                ("fact", fact_id, "finding", finding_id, "proves"),
            ):
                conn.execute(
                    ExplorationEdge.__table__.insert().values(
                        engagement_id=tid,
                        src_type=src_type,
                        src_id=src_id,
                        dst_type=dst_type,
                        dst_id=dst_id,
                        relation=relation,
                    )
                )
            out = {
                "count": 13,
                "intent_id": intent_ids[0],
                "fact_id": fact_id,
                "finding_id": finding_id,
                "evidence_id": evidence_id,
            }
        elif args.action == "graph_big":
            tid = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            conn.execute(
                Engagement.__table__.insert().values(
                    id=tid,
                    name="L6 Big Graph 2050 Nodes",
                    status="draft",
                    mode="guided",
                    scope_json={"allowed_networks": ["127.0.0.1/32"]},
                    network_mode="bridge_egress",
                    created_at=now,
                    updated_at=now,
                )
            )
            rows = [
                {
                    "id": str(uuid.uuid4()),
                    "engagement_id": tid,
                    "title": f"Big graph goal {i}",
                    "status": "active",
                    "created_at": now,
                    "updated_at": now,
                }
                for i in range(2050)
            ]
            for start in range(0, len(rows), 500):
                conn.execute(Goal.__table__.insert(), rows[start : start + 500])
            out = {"big_task_id": tid, "goals": len(rows)}
        elif args.action == "oversight":
            now = datetime.now(timezone.utc)
            assessment_a_id = str(uuid.uuid4())
            assessment_b_id = str(uuid.uuid4())
            suffix = uuid.uuid4().hex[:8]
            worker_a_id = f"l6-oversight-alpha-{suffix}"
            worker_a_secondary_id = f"l6-oversight-beta-{suffix}"
            worker_b_id = f"l6-oversight-other-{suffix}"
            worker_a_incarnation_id = str(uuid.uuid4())
            intent_a_id = str(uuid.uuid4())
            finding_a_id = str(uuid.uuid4())
            retest_a_id = str(uuid.uuid4())
            retest_session_id = str(uuid.uuid4())
            approval_a_id = str(uuid.uuid4())
            history_conversation_id = str(uuid.uuid4())

            for assessment_id, name, objective in (
                (
                    assessment_a_id,
                    "L6 Oversight Assessment A",
                    "Review the recorded oversight fixtures",
                ),
                (
                    assessment_b_id,
                    "L6 Oversight Assessment B",
                    "Keep this assessment's oversight history separate",
                ),
            ):
                conn.execute(
                    Engagement.__table__.insert().values(
                        id=assessment_id,
                        name=name,
                        status="draft",
                        mode="guided",
                        objective=objective,
                        scope_json={},
                        config_json={},
                        created_at=now,
                        updated_at=now,
                    )
                )

            conn.execute(
                Intent.__table__.insert().values(
                    id=intent_a_id,
                    engagement_id=assessment_a_id,
                    instruction="Review the assigned recorded scope checkpoint",
                    status="running",
                    worker_id=worker_a_id,
                    created_at=now - timedelta(minutes=10),
                    updated_at=now - timedelta(minutes=4),
                )
            )
            for worker_id, role in (
                (worker_a_id, "worker"),
                (worker_a_secondary_id, "worker"),
                (worker_b_id, "worker"),
            ):
                conn.execute(
                    AgentRecord.__table__.insert().values(
                        name=worker_id,
                        role=role,
                        system_prompt="",
                        allowed_mcp_categories=[],
                        skill_tags=[],
                        graph_permissions={},
                        status="active",
                        created_at=now,
                        updated_at=now,
                    )
                )
            for assessment_id, worker_id, incarnation_id, status, intent_id, completed_count in (
                (assessment_a_id, worker_a_id, worker_a_incarnation_id, "running", intent_a_id, 3),
                (assessment_a_id, worker_a_secondary_id, str(uuid.uuid4()), "idle", None, 1),
                (assessment_b_id, worker_b_id, str(uuid.uuid4()), "idle", None, 0),
            ):
                conn.execute(
                    WorkerRuntime.__table__.insert().values(
                        engagement_id=assessment_id,
                        worker_id=worker_id,
                        incarnation_id=incarnation_id,
                        status=status,
                        current_intent_id=intent_id,
                        completed_count=completed_count,
                        last_heartbeat_at=now - timedelta(minutes=2),
                        updated_at=now - timedelta(minutes=2),
                    )
                )

            conn.execute(
                OversightConversation.__table__.insert().values(
                    id=history_conversation_id,
                    engagement_id=assessment_a_id,
                    role="worker",
                    subject_id=worker_a_id,
                    created_at=now - timedelta(hours=2),
                    updated_at=now,
                )
            )
            for index in range(55):
                created_at = now - timedelta(minutes=120 - index)
                conn.execute(
                    OversightMessage.__table__.insert().values(
                        conversation_id=history_conversation_id,
                        role="assistant",
                        kind="historical_record",
                        content=f"L6 bounded history message {index:02d}",
                        delivery_status="delivered",
                        provenance={},
                        created_at=created_at,
                        updated_at=created_at,
                    )
                )

            conn.execute(
                Finding.__table__.insert().values(
                    id=finding_a_id,
                    engagement_id=assessment_a_id,
                    title="L6 Oversight recorded finding",
                    severity="medium",
                    status="verified",
                    description="Safe fixture used only by the oversight browser test",
                    created_at=now - timedelta(minutes=8),
                    updated_at=now - timedelta(minutes=8),
                )
            )
            conn.execute(
                ChatSession.__table__.insert().values(
                    id=retest_session_id,
                    engagement_id=assessment_a_id,
                    kind="retest",
                    participant_role="retester",
                    participant_subject_id=retest_a_id,
                    participant_incarnation_id=retest_a_id,
                    title="L6 original retest transcript",
                    mode="guided",
                    created_at=now - timedelta(minutes=6),
                    updated_at=now - timedelta(minutes=5),
                )
            )
            conn.execute(
                ChatMessage.__table__.insert().values(
                    session_id=retest_session_id,
                    role="assistant",
                    content="L6 original retest result remains readable",
                    payload={},
                    created_at=now - timedelta(minutes=5),
                )
            )
            conn.execute(
                FindingRetest.__table__.insert().values(
                    id=retest_a_id,
                    finding_id=finding_a_id,
                    status="completed",
                    conclusion="fixed",
                    session_id=retest_session_id,
                    run_id=str(uuid.uuid4()),
                    evidence_ids=[],
                    created_at=now - timedelta(minutes=6),
                    finished_at=now - timedelta(minutes=5),
                )
            )
            for assessment_id, worker_id, intent_id, summary, created_at in (
                (
                    assessment_a_id,
                    worker_a_id,
                    intent_a_id,
                    "Oversight Alpha checkpoint: recorded scope reviewed",
                    now - timedelta(minutes=4),
                ),
                (
                    assessment_a_id,
                    worker_a_secondary_id,
                    None,
                    "Oversight Beta checkpoint: waiting for a recorded assignment",
                    now - timedelta(minutes=3),
                ),
                (
                    assessment_b_id,
                    worker_b_id,
                    None,
                    "Oversight other assessment checkpoint",
                    now - timedelta(minutes=3),
                ),
            ):
                conn.execute(
                    WorkerStep.__table__.insert().values(
                        engagement_id=assessment_id,
                        worker_id=worker_id,
                        intent_id=intent_id,
                        step_index=1,
                        kind="observation",
                        summary=summary,
                        duration_ms=42.0,
                        metadata={},
                        created_at=created_at,
                    )
                )
            conn.execute(
                WorkerStep.__table__.insert().values(
                    engagement_id=assessment_a_id,
                    worker_id=worker_a_id,
                    intent_id=intent_a_id,
                    step_index=2,
                    kind="tool_call",
                    tool_name="bash",
                    summary='{"command":"curl --data L6_RAW_ARGUMENT_MUST_NOT_RENDER"}',
                    duration_ms=42.0,
                    metadata={},
                    created_at=now - timedelta(minutes=2),
                )
            )
            for assessment_id, worker_id, event_kind, summary in (
                (
                    assessment_a_id,
                    worker_a_id,
                    "oversight_timeline_needle",
                    "Oversight timeline needle: authorization checkpoint recorded",
                ),
                (
                    assessment_b_id,
                    worker_b_id,
                    "other_assessment_checkpoint",
                    "Other assessment authorization checkpoint",
                ),
            ):
                conn.execute(
                    ActivityEvent.__table__.insert().values(
                        engagement_id=assessment_id,
                        kind=event_kind,
                        actor=f"worker:{worker_id}",
                        correlation_id=str(uuid.uuid4()),
                        payload={
                            "worker_id": worker_id,
                            "summary": summary,
                            "duration_ms": 42.0,
                        },
                        created_at=now - timedelta(minutes=1),
                    )
                )
            conn.execute(
                ToolApproval.__table__.insert().values(
                    id=approval_a_id,
                    engagement_id=assessment_a_id,
                    intent_id=intent_a_id,
                    tool_name="http_request",
                    args={},
                    args_sha256="a" * 64,
                    policy_revision=1,
                    metadata={
                        "category": "active_recon",
                        "summary_of_risk": "Recorded approval fixture; no request has been executed",
                    },
                    status="pending",
                    safety_class="active_recon",
                    created_at=now,
                    expires_at=now + timedelta(hours=2),
                )
            )
            out = {
                "assessment_a_id": assessment_a_id,
                "assessment_b_id": assessment_b_id,
                "worker_a_id": worker_a_id,
                "worker_a_secondary_id": worker_a_secondary_id,
                "worker_b_id": worker_b_id,
                "worker_a_incarnation_id": worker_a_incarnation_id,
                "intent_a_id": intent_a_id,
                "finding_a_id": finding_a_id,
                "retest_a_id": retest_a_id,
                "retest_session_id": retest_session_id,
                "approval_a_id": approval_a_id,
            }
        elif args.action == "oversight_running":
            conn.execute(
                text(
                    "UPDATE engagements SET status='running', "
                    "started_at=COALESCE(started_at, :now), updated_at=:now WHERE id=:task_id"
                ),
                {"now": datetime.now(timezone.utc), "task_id": args.task_id},
            )
            out = {"task_id": args.task_id, "status": "running"}
        elif args.action == "event_bounds":
            row = conn.execute(
                text("SELECT min(id), max(id), count(*) FROM activity_events")
            ).fetchone()
            out = {"min_id": row[0] or 0, "max_id": row[1] or 0, "count": row[2]}
        elif args.action == "prune_events":
            max_id = (
                conn.execute(text("SELECT max(id) FROM activity_events")).scalar() or 0
            )
            keep = int(args.value or 5)
            conn.execute(
                text("DELETE FROM activity_events WHERE id < :cut"),
                {"cut": max(1, max_id - keep)},
            )
            row = conn.execute(
                text("SELECT min(id), max(id) FROM activity_events")
            ).fetchone()
            out = {"min_id": row[0] or 0, "max_id": row[1] or 0}
        elif args.action == "insert_marker_events":
            count = int(args.value or 30)
            ids = []
            for i in range(count):
                aid = str(uuid.uuid4())
                conn.execute(
                    ActivityEvent.__table__.insert().values(
                        kind="scope.updated",
                        actor="l6-seed",
                        payload={"marker": f"L6_MARKER_{i}", "nonce": aid[:8]},
                    )
                )
                ids.append(aid)
            row = conn.execute(
                text("SELECT min(id), max(id) FROM activity_events")
            ).fetchone()
            out = {"min_id": row[0] or 0, "max_id": row[1] or 0}
        else:
            raise SystemExit(f"unknown action {args.action}")

    eng.dispose()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
