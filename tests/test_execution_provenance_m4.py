"""Phase 4 source execution outcome and credential provenance tests."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mendicant.db.models import Artifact, ToolExecution
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes, save_artifact
from mendicant.llm.types import ToolInvocation
from mendicant.security.redaction import clear_registered_secrets, register_secret_value
from mendicant.tools.executors import ExecutorResult
from mendicant.tools.gate import ToolGate
from mendicant.tools.runtime import RealToolRuntime
from tests.m1_auth_helpers import authed_asgi_context
from tests.test_execution_readiness_m4 import _task

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_secrets():
    clear_registered_secrets()
    yield
    clear_registered_secrets()


def _allow_policy():
    class _Policy:
        async def evaluate(self, **_kwargs):
            return SimpleNamespace(
                allowed=True,
                requires_approval=False,
                reason="ok",
                safety_class="active_recon",
                category="custom",
                targets=[],
                blocked_by_scope=False,
                status="allowed",
            )

    return _Policy()


def _context(task_id: str):
    return SimpleNamespace(
        engagement_id=task_id,
        intent_id=None,
        scope=SimpleNamespace(allows=lambda _target: True),
        mode="auto",
        revision=1,
        block_unreviewed_skills=False,
    )


async def _seed_source(session_factory, status: str, *, task_id: str = "source-task"):
    await _task(session_factory, task_id, status="running")

    async def _w(session):
        artifact = await save_artifact(
            session,
            b"original-evidence",
            engagement_id=task_id,
            kind="tool_output",
            filename="source.txt",
            mime_type="text/plain",
        )
        source = ToolExecution(
            id=f"source-{status}",
            engagement_id=task_id,
            tool_name="bash",
            args={"command": "deterministic fixture"},
            exit_status=status,
            exit_code=0 if status == "success" else (1 if status == "error" else None),
            timed_out=status == "timeout",
            blocked_by_scope=status == "blocked",
            diagnostics_json={"reason": f"fixture-{status}"},
            artifact_id=artifact.id,
        )
        session.add(source)
        return artifact.id

    return await run_write_tx(session_factory, _w)


@pytest.mark.parametrize("status", ["success", "error", "timeout", "blocked", "rejected", "interrupted"])
async def test_artifact_retrieval_reuses_bytes_and_preserves_each_source_status(session_factory, status):
    task_id = "source-task"
    artifact_id = await _seed_source(session_factory, status, task_id=task_id)
    runtime = RealToolRuntime(session_factory)
    gate = ToolGate(session_factory, runtime=runtime, policy_gate=_allow_policy())
    result = await gate.invoke(
        ToolInvocation(id="read", name="read_artifact", arguments={"artifact_id": artifact_id}),
        context=_context(task_id),
    )
    assert result.is_error is False
    assert result.artifact_id == artifact_id
    assert result.metadata["exit_status"] == "success"
    assert result.metadata["retrieval_status"] == "success"
    assert result.metadata["source_tool_execution_id"] == f"source-{status}"
    assert result.metadata["source_exit_status"] == status
    assert result.metadata["source_timed_out"] is (status == "timeout")
    assert result.metadata["source_blocked_by_scope"] is (status == "blocked")
    assert f"ended {status}" in result.content and "original-evidence" in result.content

    async def _check(session):
        artifacts = list((await session.execute(select(Artifact))).scalars())
        executions = list((await session.execute(select(ToolExecution))).scalars())
        source = await session.get(ToolExecution, f"source-{status}")
        retrieval = next(row for row in executions if row.tool_name == "read_artifact")
        raw = await read_artifact_bytes(session, artifact_id)
        return artifacts, source, retrieval, raw

    artifacts, source, retrieval, raw = await run_read_tx(session_factory, _check)
    assert len(artifacts) == 1 and raw == b"original-evidence"
    assert source.exit_status == status and source.artifact_id == artifact_id
    assert retrieval.exit_status == "success" and retrieval.retrieval_status == "success"
    assert retrieval.source_tool_execution_id == source.id and retrieval.artifact_id == artifact_id


async def test_artifact_read_cannot_cross_task_source_or_bytes(session_factory):
    artifact_id = await _seed_source(session_factory, "error", task_id="task-a")
    await _task(session_factory, "task-b", status="running")
    gate = ToolGate(
        session_factory,
        runtime=RealToolRuntime(session_factory),
        policy_gate=_allow_policy(),
    )
    result = await gate.invoke(
        ToolInvocation(id="read-cross", name="read_artifact", arguments={"artifact_id": artifact_id}),
        context=_context("task-b"),
    )
    assert result.is_error is True
    assert result.metadata["retrieval_status"] == "error"
    assert "source_tool_execution_id" not in result.metadata
    assert "original-evidence" not in result.content

    async def _check(session):
        original = await read_artifact_bytes(session, artifact_id)
        all_artifacts = list((await session.execute(select(Artifact))).scalars())
        return original, all_artifacts

    original, artifacts = await run_read_tx(session_factory, _check)
    assert original == b"original-evidence"
    assert len(artifacts) == 2  # Only the sanitized retrieval error is recorded for task B.


async def test_censys_credentials_cross_only_exec_environment(session_factory, monkeypatch, caplog):
    credential_id = "fixture-censys-id-9f27"
    credential_secret = "fixture-censys-secret-71bd"
    monkeypatch.setenv("CENSYS_API_ID", credential_id)
    monkeypatch.setenv("CENSYS_API_SECRET", credential_secret)
    await _task(session_factory, "censys-task", status="running")

    class _Executor:
        def __init__(self):
            self.calls = []

        async def which(self, binary):
            return binary in {"sh", "python3", "censys"}

        async def run_argv(self, argv, **kwargs):
            self.calls.append({"argv": list(argv), **kwargs})
            return ExecutorResult(
                argv=list(argv), exit_code=0, stdout=b"censys-fixture-result", stderr=b"", duration_ms=1.0
            )

    executor = _Executor()
    runtime = RealToolRuntime(session_factory, executor=executor, armory_tools=["censys-cli"])
    gate = ToolGate(session_factory, runtime=runtime, policy_gate=_allow_policy())
    result = await gate.invoke(
        ToolInvocation(
            id="censys",
            name="armory__censys-cli",
            arguments={"argv": ["search", "example.org"]},
        ),
        context=_context("censys-task"),
    )
    assert result.is_error is False
    assert len(executor.calls) == 1
    call = executor.calls[0]
    assert call["argv"] == ["censys", "search", "example.org"]
    assert call["env"] == {"CENSYS_API_ID": credential_id, "CENSYS_API_SECRET": credential_secret}

    readiness = json.dumps(runtime.readiness.cached("censys-task"))
    result_metadata = json.dumps(result.metadata)
    persisted_args = json.dumps(call["argv"])
    assert credential_id not in readiness + result_metadata + persisted_args + caplog.text + result.content
    assert credential_secret not in readiness + result_metadata + persisted_args + caplog.text + result.content

    async def _check(session):
        row = next(iter(list((await session.execute(select(ToolExecution))).scalars())))
        raw = await read_artifact_bytes(session, row.artifact_id)
        return row, raw

    row, raw = await run_read_tx(session_factory, _check)
    persisted = json.dumps(row.args) + json.dumps(row.diagnostics_json) + raw.decode()
    assert credential_id not in persisted and credential_secret not in persisted
    assert raw == b"censys-fixture-result"


async def test_timeout_filters_and_raw_artifact_headers_keep_source_outcome(session_factory, tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, _url, _password):
        sf = app.state.session_factory
        await _task(sf, "api-source-task", status="running")

        async def _w(session):
            artifact = await save_artifact(
                session,
                b"timeout-evidence",
                engagement_id="api-source-task",
                filename="timeout.txt",
                mime_type="text/plain",
            )
            session.add(
                ToolExecution(
                    id="source-timeout",
                    engagement_id="api-source-task",
                    tool_name="bash",
                    args={},
                    exit_status="timeout",
                    exit_code=None,
                    timed_out=True,
                    artifact_id=artifact.id,
                )
            )
            session.add(
                ToolExecution(
                    id="retrieval-success",
                    engagement_id="api-source-task",
                    tool_name="read_artifact",
                    args={"artifact_id": artifact.id},
                    exit_status="success",
                    exit_code=0,
                    retrieval_status="success",
                    source_tool_execution_id="source-timeout",
                    artifact_id=artifact.id,
                )
            )
            return artifact.id

        artifact_id = await run_write_tx(sf, _w)
        source_response = await client.get("/api/tool-executions?exit_status=timeout")
        assert source_response.status_code == 200
        assert [row["id"] for row in source_response.json()["items"]] == ["source-timeout"]
        retrieval_response = await client.get(
            "/api/tool-executions?record_kind=retrieval&source_exit_status=timeout"
        )
        assert retrieval_response.status_code == 200
        rows = retrieval_response.json()["items"]
        assert len(rows) == 1 and rows[0]["id"] == "retrieval-success"
        assert rows[0]["retrieval_status"] == "success"
        assert rows[0]["source_exit_status"] == "timeout" and rows[0]["source_timed_out"] is True
        invalid = await client.get("/api/tool-executions?source_exit_status=unknown")
        assert invalid.status_code == 400

        metadata = await client.get(f"/api/artifacts/{artifact_id}")
        assert metadata.status_code == 200
        assert metadata.json()["retrieval_status"] == "success"
        assert metadata.json()["source_exit_status"] == "timeout"
        raw = await client.get(f"/api/artifacts/{artifact_id}/raw")
        assert raw.status_code == 200 and raw.content == b"timeout-evidence"
        assert raw.headers["x-mendicant-retrieval-status"] == "success"
        assert raw.headers["x-mendicant-source-execution-id"] == "source-timeout"
        assert raw.headers["x-mendicant-source-exit-status"] == "timeout"
        assert raw.headers["x-mendicant-source-timed-out"] == "true"
        assert "x-mendicant-source-exit-code" not in raw.headers


async def test_execution_detail_redacts_registered_secrets_from_output_preview(session_factory, tmp_path):
    secret = "fixture-output-secret-9f27c81a"
    register_secret_value(secret)
    async with authed_asgi_context(tmp_path) as (app, client, _url, _password):
        sf = app.state.session_factory
        await _task(sf, "detail-redaction-task", status="running")

        async def _w(session):
            artifact = await save_artifact(
                session,
                f"safe-prefix {secret} safe-suffix".encode(),
                engagement_id="detail-redaction-task",
                filename="redaction.txt",
                mime_type="text/plain",
            )
            session.add(
                ToolExecution(
                    id="detail-redaction-execution",
                    engagement_id="detail-redaction-task",
                    tool_name="bash",
                    args={"command": f"fixture {secret}"},
                    exit_status="error",
                    exit_code=1,
                    diagnostics_json={"error": f"diagnostic {secret}"},
                    artifact_id=artifact.id,
                )
            )

        await run_write_tx(sf, _w)
        response = await client.get("/api/tool-executions/detail-redaction-execution")
        assert response.status_code == 200, response.text
        detail = response.json()
        assert secret not in response.text
        assert "safe-prefix" in detail["output_preview"]
        assert "safe-suffix" in detail["output_preview"]
        assert "<redacted>" in detail["output_preview"]
        assert "<redacted>" in json.dumps(detail["args"])
        assert "<redacted>" in json.dumps(detail["diagnostics"])
