"""Milestone 3 Wave 1 backend tests: retests, reports, SPA serving, replay gate.

All tests run without Docker using real SQLite migrations, the real FastAPI app
lifespan, real TurnRunner tool-loop mechanics, and real policy scope evaluation.
Only the external LLM HTTP boundary and tool subprocess execution are faked in
the unit tests (L5 covers those end-to-end over real subprocess/HTTP).
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
import time
import uuid
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import func, select

from mendicant.db.models import (
    AuditLog,
    ChatMessage,
    ChatSession,
    Engagement,
    Evidence,
    Finding,
    FindingRetest,
    TrafficInteraction,
    ToolExecution,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import save_artifact
from mendicant.llm.types import LLMCallResult, ToolDispatchResult, ToolInvocation
from mendicant.reports.generator import collect_report_data
from mendicant.retest.runner import (
    VERDICT_TOOL_NAME,
    RetestManager,
    _standalone_scope,
    validate_verdict_args,
)
from mendicant.security.redaction import register_secret_value, unregister_secret_value
from tests.m1_auth_helpers import (
    authed_asgi_context,
    csrf_header,
    make_asgi_client,
)


class _FakeToolDef:
    def __init__(self, name: str):
        self.name = name

    def to_openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
            },
        }


class _FakeRuntime:
    async def list_tool_defs(self, engagement_id=None):
        return [_FakeToolDef("http_request"), _FakeToolDef("read_artifact")]


class ScriptedPool:
    """Fake pool driving TurnRunner by inspecting tool-result messages."""

    def __init__(self, on_call):
        self.on_call = on_call
        self.calls: list[list[dict]] = []

    async def reload_from_db(self):
        return None

    async def complete(self, *, messages, **kwargs):
        idx = len(self.calls)
        self.calls.append(messages)
        out = self.on_call(messages, idx)
        return await out if asyncio.iscoroutine(out) else out


class FakeGate:
    def __init__(self, fn=None):
        self.fn = fn
        self.calls: list[dict] = []

    async def invoke(self, invocation, **kwargs):
        self.calls.append({"name": invocation.name, "args": invocation.arguments, **kwargs})
        if self.fn is not None:
            res = self.fn(invocation, kwargs)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return ToolDispatchResult(
            content="HTTP 200 OK body=FLAG-123",
            metadata={"tool_execution_id": "exec-fixed-0001"},
        )


def _extract_exec_id(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "tool":
            mt = re.search(r"\[tool_execution_id=([^\]]+)\]", str(m.get("content") or ""))
            if mt:
                return mt.group(1)
    raise AssertionError("expected a tool result carrying [tool_execution_id=...]")


async def _wait_retest_done(client, rid: str, timeout: float = 6.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = await client.get(f"/api/retests/{rid}")
        assert r.status_code == 200, r.text
        body = r.json()
        if body["status"] in ("completed", "cancelled", "failed"):
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"retest {rid} did not finish within {timeout}s")


def test_validate_verdict_and_standalone_scope_contract():
    assert validate_verdict_args(
        {"conclusion": "fixed", "reasoning": "ok", "evidence_step_ids": ["a", "b", "a"]},
        {"a"},
    ) == ("fixed", ["a"], "")

    concl, cited, note = validate_verdict_args(
        {"conclusion": "still_reproducible", "reasoning": "claims bug", "evidence_step_ids": ["forged"]},
        {"real-1"},
    )
    assert concl == "cannot_confirm"
    assert cited == []
    assert "no verification evidence produced" in note

    assert validate_verdict_args(
        {"conclusion": "cannot_confirm", "reasoning": "lab offline", "evidence_step_ids": []},
        [],
    ) == ("cannot_confirm", [], "")

    for bad in (
        {"conclusion": "maybe", "evidence_step_ids": []},
        {"conclusion": "fixed", "evidence_step_ids": "not-a-list"},
        "not-a-dict",
    ):
        with pytest.raises(ValueError):
            validate_verdict_args(bad, {"x"})

    sc = _standalone_scope("http://127.0.0.1:8080/api/items/2?x=1", [])
    assert sc["allowed_networks"] == ["127.0.0.1/32"]
    sc2 = _standalone_scope("https://Example.COM:8443/login", [])
    assert sc2["allowed_domains"] == ["example.com"]
    sc3 = _standalone_scope("10.10.0.0/24", [])
    assert sc3["allowed_networks"] == ["10.10.0.0/24"]
    sc4 = _standalone_scope(None, ["example.org"])
    assert sc4["allowed_domains"] == ["example.org"]


@pytest.mark.asyncio
async def test_retest_verdict_updates_retest_status_preserves_original_and_trace(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        sf = app.state.session_factory
        old_rm = getattr(app.state, "retest_manager", None)
        if old_rm is not None:
            await old_rm.aclose()
        rid_holder: dict[str, str] = {}

        async def _seed(s):
            eng = Engagement(
                name="Retest Eng",
                status="running",
                company="Acme",
                mode="guided",
                scope_json={"allowed_networks": ["127.0.0.0/8"], "allowed_domains": []},
            )
            s.add(eng)
            await s.flush()
            art = await save_artifact(s, b"raw pcap evidence", kind="evidence", filename="ev.bin")
            f = Finding(
                title="IDOR on items",
                severity="high",
                status="verified",
                engagement_id=eng.id,
                description="IDOR exposes other users items",
                reproduction_steps="curl /api/items/2",
                remediation="Enforce object-level authorization",
            )
            s.add(f)
            await s.flush()
            rid_holder["eng_id"] = eng.id
            rid_holder["fid"] = f.id
            ev = Evidence(
                finding_id=f.id,
                engagement_id=eng.id,
                tool_name="http_request",
                sha256=hashlib.sha256(b"raw pcap evidence").hexdigest(),
                content_preview="FLAG-123",
                artifact_id=art.id,
            )
            s.add(ev)
            await s.flush()

        await run_write_tx(sf, _seed)
        fid = rid_holder["fid"]

        def on_call(messages, idx):
            if idx == 0:
                return LLMCallResult(
                    tool_calls=[
                        ToolInvocation(id="tc1", name="http_request", arguments={"url": "http://127.0.0.1:8080/api/items/2"})
                    ]
                )
            if idx == 1:
                exec_id = _extract_exec_id(messages)
                return LLMCallResult(
                    tool_calls=[
                        ToolInvocation(
                            id="tc2",
                            name=VERDICT_TOOL_NAME,
                            arguments={
                                "conclusion": "still_reproducible",
                                "reasoning": "Fresh response still contains FLAG-123",
                                "evidence_step_ids": [exec_id, "forged-id", exec_id],
                            },
                        )
                    ]
                )
            return LLMCallResult(content="Retest concluded: still reproducible.")

        pool = ScriptedPool(on_call)
        rm = RetestManager(sf, pool=pool, tool_runtime=_FakeRuntime(), tool_gate=FakeGate())
        app.state.retest_manager = rm
        try:
            h = csrf_header(client)
            r = await client.post(
                f"/api/findings/{fid}/retest",
                json={"context_note": "Verify patch status", "constraints": "GET only", "client_request_id": "m3-retest-req-1"},
                headers=h,
            )
            assert r.status_code == 202, r.text
            started = r.json()
            assert started["status"] == "running"
            assert started["context_note"] == "Verify patch status"

            done = await _wait_retest_done(client, started["id"])
            assert done["status"] == "completed", done
            assert done["conclusion"] == "still_reproducible"
            assert done["evidence_ids"] == ["exec-fixed-0001"]
            assert "forged-id" not in done["evidence_ids"]

            # Resolve evidence artifacts via a real ToolExecution row.
            step_id = done["evidence_ids"][0]
            async def _mk_exec(s):
                s.add(ToolExecution(id=step_id, tool_name="http_request", args={"url": "http://127.0.0.1:8080/api/items/2"}))
            await run_write_tx(sf, _mk_exec)
            detail = (await client.get(f"/api/retests/{started['id']}")).json()
            assert detail["evidence_artifacts"][0]["id"] == step_id
            assert detail["session_url"].startswith(f"/tasks/{rid_holder['eng_id']}?chat=open&session=")
            roles = [m["role"] for m in detail["messages"]]
            assert "user" in roles and "tool" in roles and "assistant" in roles
            assert any(m["payload"].get("is_verdict_tool") for m in detail["messages"] if m["role"] == "tool")

            async def _check_db(s):
                f = await s.get(Finding, fid)
                sess = await s.get(ChatSession, started["session_id"])
                ev_count = await s.scalar(select(func.count(Evidence.id)).where(Evidence.finding_id == fid))
                tool_msgs = await s.scalar(
                    select(func.count(ChatMessage.id)).where(
                        ChatMessage.session_id == started["session_id"], ChatMessage.role == "tool"
                    )
                )
                return f, sess, ev_count, tool_msgs

            f, sess, ev_count, tool_msgs = await run_read_tx(sf, _check_db)
            assert f.retest_status == "still_reproducible"
            assert f.status == "verified"
            assert f.reproduction_steps == "curl /api/items/2"
            assert f.remediation == "Enforce object-level authorization"
            assert ev_count == 1
            assert sess.kind == "retest" and sess.mode == "guided"
            assert tool_msgs == 2  # http_request + verdict, never duplicated

            # Idempotent client_request_id replays existing row without a second run.
            r_dup = await client.post(
                f"/api/findings/{fid}/retest",
                json={"client_request_id": "m3-retest-req-1"},
                headers=csrf_header(client),
            )
            assert r_dup.status_code == 202
            assert r_dup.json()["id"] == started["id"]
            lst = (await client.get(f"/api/findings/{fid}/retests")).json()
            assert lst["total"] == 1
            assert lst["items"][0]["session_url"] == detail["session_url"]

            # Invalid inputs: retracted, missing, bad profile, bad request id.
            async def _mk_special(s):
                s.add(Finding(id="f-retracted-1", title="Old", severity="low", status="retracted"))
            await run_write_tx(sf, _mk_special)
            h2 = csrf_header(client)
            assert (await client.post(f"/api/findings/{fid}/retest", json={"client_request_id": "bad"}, headers=h2)).status_code == 400
            r_ret = await client.post("/api/findings/f-retracted-1/retest", json={}, headers=h2)
            assert r_ret.status_code == 409 and r_ret.json()["error"]["code"] == "finding_retracted"
            r_404 = await client.post(f"/api/findings/{uuid.uuid4()}/retest", json={}, headers=h2)
            assert r_404.status_code == 404
            r_prof = await client.post(f"/api/findings/{fid}/retest", json={"llm_profile_id": "missing-prof"}, headers=h2)
            assert r_prof.status_code == 404 and r_prof.json()["error"]["code"] == "llm_profile_not_found"

            # Unauthenticated retest start is rejected.
            async with make_asgi_client(app) as unauth:
                r_un = await unauth.post(f"/api/findings/{fid}/retest", json={})
                assert r_un.status_code in (401, 403)
        finally:
            await rm.aclose()


@pytest.mark.asyncio
async def test_retest_cancel_concurrency_downgrade_and_standalone(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        sf = app.state.session_factory
        old_rm = getattr(app.state, "retest_manager", None)
        if old_rm is not None:
            await old_rm.aclose()

        async def _seed(s):
            s.add(Finding(id="f-conc-1", title="Concurrent target", severity="medium", status="verified", retest_status="fixed"))
            s.add(Finding(id="f-standalone-1", title="Standalone target", severity="medium", status="verified"))

        await run_write_tx(sf, _seed)
        h = csrf_header(client)

        # 1. Concurrency 409 + cancel leaves retest_status untouched.
        gate_entered = asyncio.Event()
        release_gate = asyncio.Event()

        async def slow_gate_fn(inv, kwargs):
            gate_entered.set()
            try:
                await asyncio.wait_for(release_gate.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass
            return ToolDispatchResult(content="slow done", metadata={"tool_execution_id": "exec-slow-1"})

        def slow_pool(messages, idx):
            if idx == 0:
                return LLMCallResult(tool_calls=[ToolInvocation(id="t1", name="http_request", arguments={"url": "http://127.0.0.1"})])
            return LLMCallResult(content="stopped")

        rm = RetestManager(sf, pool=ScriptedPool(slow_pool), tool_runtime=_FakeRuntime(), tool_gate=FakeGate(slow_gate_fn))
        app.state.retest_manager = rm
        try:
            r = await client.post("/api/findings/f-conc-1/retest", json={"scope_acknowledged": True, "target": "127.0.0.1"}, headers=h)
            assert r.status_code == 202
            rid = r.json()["id"]
            await asyncio.wait_for(gate_entered.wait(), timeout=3.0)
            r2 = await client.post("/api/findings/f-conc-1/retest", json={"scope_acknowledged": True, "target": "127.0.0.1"}, headers=csrf_header(client))
            assert r2.status_code == 409 and r2.json()["error"]["code"] == "retest_already_running"
            assert r2.json()["error"]["details"]["retest_id"] == rid

            rc = await client.post(f"/api/retests/{rid}/cancel", headers=csrf_header(client))
            assert rc.status_code == 200 and rc.json()["cancelled"] is True
            release_gate.set()
            await _wait_retest_done(client, rid)
            await asyncio.sleep(0.1)
            f = await run_read_tx(sf, lambda s: s.get(Finding, "f-conc-1"))
            assert f.status == "verified" and f.retest_status == "fixed"
            task_list = (await client.get("/api/tasks")).status_code  # sanity: unrelated routes unaffected
            assert task_list == 200
        finally:
            release_gate.set()
            await rm.aclose()

        # 2. Standalone scope gate + blocked tool execution cannot back a positive verdict.
        async def blocked_pool(messages, idx):
            if idx == 0:
                return LLMCallResult(tool_calls=[ToolInvocation(id="t1", name="http_request", arguments={"url": "http://10.0.0.5"})])
            if idx == 1:
                return LLMCallResult(
                    tool_calls=[
                        ToolInvocation(
                            id="t2",
                            name=VERDICT_TOOL_NAME,
                            arguments={
                                "conclusion": "still_reproducible",
                                "reasoning": "saw a response",
                                "evidence_step_ids": ["exec-blocked-only"],
                            },
                        )
                    ]
                )
            return LLMCallResult(content="done")

        gate = FakeGate(lambda inv, kw: ToolDispatchResult(content="blocked by scope", metadata={"tool_execution_id": "exec-blocked-only", "blocked_by_scope": True}))
        rm2 = RetestManager(sf, pool=ScriptedPool(blocked_pool), tool_runtime=_FakeRuntime(), tool_gate=gate)
        app.state.retest_manager = rm2
        try:
            r_no = await client.post("/api/findings/f-standalone-1/retest", json={}, headers=csrf_header(client))
            assert r_no.status_code == 400 and r_no.json()["error"]["code"] == "scope_confirmation_required"

            r_yes = await client.post(
                "/api/findings/f-standalone-1/retest",
                json={"scope_acknowledged": True, "target": "http://10.0.0.5:8080/x"},
                headers=csrf_header(client),
            )
            assert r_yes.status_code == 202, r_yes.text
            done = await _wait_retest_done(client, r_yes.json()["id"])
            assert done["conclusion"] == "cannot_confirm"
            assert done["engagement_id"] is None
            assert done["session_url"] == f"/tasks?session={done['session_id']}"
            assert done["evidence_ids"] == []
            assert "no verification evidence produced" in done["notes"]
            f = await run_read_tx(sf, lambda s: s.get(Finding, "f-standalone-1"))
            assert f.status == "verified" and f.retest_status == "cannot_confirm"

            # 3. Model that never calls submit_retest_verdict finishes cannot_confirm.
            rm3 = RetestManager(
                sf,
                pool=ScriptedPool(lambda m, i: LLMCallResult(content="I looked around and think it is gone.")),
                tool_runtime=_FakeRuntime(),
                tool_gate=FakeGate(),
            )
            app.state.retest_manager = rm3
            try:
                r_nv = await client.post(
                    "/api/findings/f-standalone-1/retest",
                    json={"scope_acknowledged": True, "target": "example.test"},
                    headers=csrf_header(client),
                )
                assert r_nv.status_code == 202
                done_nv = await _wait_retest_done(client, r_nv.json()["id"])
                assert done_nv["conclusion"] == "cannot_confirm"
                assert "Agent did not call submit_retest_verdict" in done_nv["notes"]
            finally:
                await rm3.aclose()

            # Task retests list returns 404 for unknown task and items for seeded task.
            assert (await client.get("/api/tasks/no-such-task/retests")).status_code == 404
            assert (await client.get(f"/api/retests/{uuid.uuid4()}")).status_code == 404
        finally:
            await rm2.aclose()


@pytest.mark.asyncio
async def test_reports_formats_redaction_xss_zip_manifest_and_audits(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        sf = app.state.session_factory
        secret = "SkTestSecretValue987654321"
        register_secret_value(secret)
        xss = '<script>window.__xss=1</script><img src=x onerror="window.__xss=2">'
        ids: dict[str, str] = {}

        async def _seed(s):
            eng = Engagement(
                name="Report Eng",
                status="completed",
                company="Example Corp",
                objective="Assess web app",
                rules_of_engagement="No DoS",
                mode="guided",
                network_mode="bridge_egress",
                scope_json={"allowed_domains": ["example.com"]},
            )
            s.add(eng)
            await s.flush()
            ids["eng_id"] = eng.id
            art = await save_artifact(s, b"EVIDENCE-BYTES-12345", kind="evidence", filename="proof.txt", mime_type="text/plain")
            f1 = Finding(
                title="Stored XSS <script>alert(1)</script>",
                severity="critical",
                status="verified",
                engagement_id=eng.id,
                description=f"Leak contains {secret} and payload {xss}",
                reproduction_steps="1. Open page",
                remediation="Escape output",
            )
            f2 = Finding(
                title="IDOR read access",
                severity="high",
                status="verified",
                engagement_id=eng.id,
                description="Reads other records",
            )
            fc = Finding(
                title="=HYPERLINK(evil) candidate",
                severity="low",
                status="candidate",
                engagement_id=eng.id,
                description="unverified candidate should be opt-in",
            )
            s.add_all([f1, f2, fc])
            await s.flush()
            ids["f1"], ids["f2"], ids["fc"] = f1.id, f2.id, fc.id
            s.add(
                Evidence(
                    finding_id=f1.id,
                    engagement_id=eng.id,
                    tool_name="http_request",
                    sha256=hashlib.sha256(b"EVIDENCE-BYTES-12345").hexdigest(),
                    content_preview=f"preview {secret}",
                    artifact_id=art.id,
                )
            )
            s.add(
                TrafficInteraction(
                    engagement_id=eng.id,
                    method="GET",
                    scheme="http",
                    host="127.0.0.1",
                    port=8080,
                    path="/api/items/1",
                    status_code=200,
                    req_headers={"Authorization": "Bearer topsecret-token", "Accept": "*/*"},
                    res_headers={"Content-Type": "application/json"},
                )
            )
            s.add(FindingRetest(finding_id=f1.id, status="completed", conclusion="fixed", evidence_ids=[]))

        try:
            await run_write_tx(sf, _seed)
            h = csrf_header(client)

            # Direct data collection checks.
            data_def = await collect_report_data(sf, scope={"type": "all"}, redact_secrets=True)
            assert data_def["summary"]["total_findings"] == 2
            assert all(f["status"] == "verified" for f in data_def["findings"])
            data_inc = await collect_report_data(
                sf,
                scope={"type": "all"},
                include_unverified_candidates=True,
                include_traffic_har=True,
                redact_secrets=True,
            )
            cand_rows = [f for f in data_inc["findings"] if f["status"] == "candidate"]
            assert len(cand_rows) == 1 and cand_rows[0]["status_label"] == "Unverified candidate"
            har_headers = data_inc["_traffic_har"]["log"]["entries"][0]["request"]["headers"]
            auth_hdr = next(hd for hd in har_headers if hd["name"].lower() == "authorization")
            assert auth_hdr["value"] == "[redacted]"

            # HTML export escaping + CSP + redaction + scope validation.
            rh = await client.post("/api/reports/generate", json={"format": "html", "include_traffic_har": True}, headers=h)
            assert rh.status_code == 200, rh.text
            body_h = rh.json()
            assert body_h["download_url"] == f"/api/reports/{body_h['report_id']}/download"
            dl = await client.get(body_h["download_url"])
            assert dl.status_code == 200
            assert "attachment" in dl.headers["content-disposition"]
            assert dl.headers["x-content-type-options"] == "nosniff"
            html_txt = dl.text
            assert "<script>window.__xss=1</script>" not in html_txt
            assert "<script>alert(1)</script>" not in html_txt
            assert "&lt;script&gt;" in html_txt
            assert "Content-Security-Policy" in html_txt and "default-src &#x27;none&#x27;" in html_txt or "default-src 'none'" in html_txt
            assert secret not in html_txt

            # All six formats through the API.
            md_r = (await client.get((await client.post("/api/reports/generate", json={"format": "markdown"}, headers=h)).json()["download_url"])).text
            assert "Mendicant Assessment Report" in md_r and secret not in md_r

            pdf_dl = await client.get((await client.post("/api/reports/generate", json={"format": "pdf"}, headers=h)).json()["download_url"])
            assert pdf_dl.content.startswith(b"%PDF")

            js_dl = await client.get((await client.post("/api/reports/generate", json={"format": "json"}, headers=h)).json()["download_url"])
            parsed = js_dl.json()
            assert parsed["summary"]["total_findings"] == 2 and "_evidence_files" not in parsed

            csv_dl = await client.get((await client.post("/api/reports/generate", json={"format": "csv", "include_unverified_candidates": True}, headers=h)).json()["download_url"])
            rows = list(csv.reader(io.StringIO(csv_dl.text)))
            assert len(rows) == 4
            formula_rows = [r for r in rows[1:] if "HYPERLINK" in r[1]]
            assert formula_rows and formula_rows[0][1].startswith("'")

            zp = await client.post(
                "/api/reports/generate",
                json={
                    "format": "zip",
                    "scope": {"type": "task", "task_id": ids["eng_id"]},
                    "include_unverified_candidates": True,
                    "include_traffic_har": True,
                    "client": "Example Corp",
                },
                headers=csrf_header(client),
            )
            assert zp.status_code == 200, zp.text
            zbytes = (await client.get(zp.json()["download_url"])).content
            with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                names = set(zf.namelist())
                for req in ("report.md", "report.html", "report.pdf", "findings.json", "findings.csv", "retests.json", "manifest.sha256", "evidence.sha256", "traffic.har"):
                    assert req in names, f"missing {req} in {names}"
                manifest_lines = zf.read("manifest.sha256").decode().strip().splitlines()
                manifest = {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in manifest_lines}
                assert set(manifest.keys()) == names - {"manifest.sha256"}
                for name, digest in manifest.items():
                    assert hashlib.sha256(zf.read(name)).hexdigest() == digest
                ev_lines = zf.read("evidence.sha256").decode().strip().splitlines()
                assert ev_lines, "expected at least one evidence file in bundle"
                for line in ev_lines:
                    path, digest = line.split("  ", 1)[1], line.split("  ", 1)[0]
                    assert path.startswith("evidence/")
                    assert hashlib.sha256(zf.read(path)).hexdigest() == digest
                fj = json.loads(zf.read("findings.json"))
                assert fj["summary"]["total_findings"] == 3
                har_j = json.loads(zf.read("traffic.har"))
                assert har_j["log"]["entries"][0]["response"]["status"] == 200

            # Unredacted export + download write audit rows and contain secret.
            ru = await client.post(
                "/api/reports/generate",
                json={"format": "markdown", "redact_secrets": False},
                headers=csrf_header(client),
            )
            assert ru.status_code == 200 and ru.json()["redacted"] is False
            raw_md = (await client.get(ru.json()["download_url"])).text
            assert secret in raw_md

            async def _audit_actions(s):
                rows = (await s.execute(select(AuditLog.action))).scalars().all()
                return list(rows)

            actions = await run_read_tx(sf, _audit_actions)
            assert "report.export_unredacted" in actions
            assert "report.download_unredacted" in actions

            # List/get/invalid format/scope validation.
            lst = await client.get("/api/reports")
            assert lst.status_code == 200
            assert (await client.get(f"/api/reports/{zp.json()['report_id']}")).json()["id"] == zp.json()["report_id"]
            assert (await client.get("/api/reports/nonexistent-report")).status_code == 404
            assert (await client.post("/api/reports/generate", json={"format": "docx"}, headers=csrf_header(client))).status_code == 400
            assert (await client.post("/api/reports/generate", json={"scope": {"type": "task"}}, headers=csrf_header(client))).status_code == 400
        finally:
            unregister_secret_value(secret)


@pytest.mark.asyncio
async def test_spa_serving_public_ui_tools_catalog_and_openapi(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<!doctype html><html><body><div id="root">mendicant-spa-shell</div></body></html>')
    (dist / "assets" / "app-123.js").write_text("console.log('spa-asset-marker');")
    (tmp_path / "secret-outside.txt").write_text("DO-NOT-LEAK-THIS-FILE")
    monkeypatch.setenv("MENDICANT_WEB_DIST", str(dist))

    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        for path in ("/", "/dashboard", "/settings/llm", "/tasks/abc-123", "/tasks/abc-123?chat=open&session=xyz"):
            r = await client.get(path)
            assert r.status_code == 200, path
            assert "mendicant-spa-shell" in r.text
            assert "text/html" in r.headers["content-type"]
            assert r.headers["x-content-type-options"] == "nosniff"
            assert "content-security-policy" in r.headers

        asset = await client.get("/assets/app-123.js")
        assert asset.status_code == 200 and "spa-asset-marker" in asset.text
        assert "immutable" in asset.headers.get("cache-control", "")

        # Unknown API routes must never fall back to index.html.
        api404 = await client.get("/api/does-not-exist-xyz")
        assert api404.status_code == 404 and "application/json" in api404.headers["content-type"]
        assert "mendicant-spa-shell" not in api404.text

        # Traversal attempts must not leak files outside dist.
        for trav in ("/assets/../../secret-outside.txt", "/%2e%2e/secret-outside.txt"):
            tr = await client.get(trav)
            assert "DO-NOT-LEAK-THIS-FILE" not in tr.text

        # Public UI settings require no session cookie and reflect PUT updates.
        async with make_asgi_client(app) as unauth:
            pub = await unauth.get("/api/settings/public-ui")
            assert pub.status_code == 200 and pub.json()["brand_name"] == "Mendicant"
            assert (await unauth.put("/api/settings/system", json={"brand_name": "Hax"})).status_code in (401, 403)

        put = await client.put("/api/settings/system", json={"brand_name": "AcmeSec", "theme": "dark"}, headers=csrf_header(client))
        assert put.status_code == 200, put.text
        pub2 = await client.get("/api/settings/public-ui")
        assert pub2.json()["brand_name"] == "AcmeSec" and pub2.json()["theme"] == "dark"
        assert (await client.put("/api/settings/system", json={"brand_name": "  "}, headers=csrf_header(client))).status_code == 400

        cat = await client.get("/api/tools/catalog")
        assert cat.status_code == 200
        assert len(cat.json()["items"]) > 0 and len(cat.json()["categories"]) > 0
        assert "name" in cat.json()["items"][0]

        spec = app.openapi()
        assert not any("{full_path}" in k for k in spec["paths"])
        assert "/api/findings/{finding_id}/retest" in spec["paths"]
        assert "/api/reports/generate" in spec["paths"]
        committed = json.loads((Path(__file__).resolve().parents[1] / "openapi.json").read_text())
        assert spec == committed


@pytest.mark.asyncio
async def test_traffic_replay_scope_gate_and_audit(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            payload = b"replayed-ok-body"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    try:
        async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
            sf = app.state.session_factory

            async def _seed(s):
                eng = Engagement(
                    name="Replay Eng",
                    status="running",
                    mode="guided",
                    scope_json={"allowed_networks": ["127.0.0.1/32"], "allowed_domains": []},
                )
                s.add(eng)
                await s.flush()
                s.add(TrafficInteraction(engagement_id=eng.id, method="GET", scheme="http", host="10.255.255.7", port=80, path="/out", status_code=200, req_headers={}, res_headers={}))
                s.add(TrafficInteraction(engagement_id=eng.id, method="GET", scheme="http", host="127.0.0.1", port=port, path="/in-scope", status_code=200, req_headers={"Host": "spoofed", "Connection": "close"}, res_headers={}))
                s.add(TrafficInteraction(engagement_id=None, method="GET", scheme="http", host="127.0.0.1", port=port, path="/standalone", status_code=200, req_headers={}, res_headers={}))

            await run_write_tx(sf, _seed)
            # Use an async query helper to read IDs.
            async def _ids(s):
                return list((await s.execute(select(TrafficInteraction.id).order_by(TrafficInteraction.id))).scalars().all())
            t_out, t_in, t_sa = await run_read_tx(sf, _ids)

            h = csrf_header(client)
            # 1. Out of scope -> 403 and zero packets sent to target.
            r_out = await client.post(f"/api/traffic/{t_out}/replay", json={}, headers=h)
            assert r_out.status_code == 403 and r_out.json()["error"]["code"] == "replay_out_of_scope"
            assert all("/out" not in p for p in hits)

            # 2. In scope loopback replay works and strips hop-by-hop Host spoofing.
            r_in = await client.post(f"/api/traffic/{t_in}/replay", json={}, headers=csrf_header(client))
            assert r_in.status_code == 200, r_in.text
            assert r_in.json()["status_code"] == 200
            assert "replayed-ok-body" in r_in.json()["body_preview"]
            assert hits and hits[-1] == "/in-scope"

            # 3. Standalone replay needs explicit scope confirmation.
            r_sa0 = await client.post(f"/api/traffic/{t_sa}/replay", json={}, headers=csrf_header(client))
            assert r_sa0.status_code == 400 and r_sa0.json()["error"]["code"] == "scope_confirmation_required"
            r_sa1 = await client.post(f"/api/traffic/{t_sa}/replay", json={"scope_acknowledged": True}, headers=csrf_header(client))
            assert r_sa1.status_code == 200 and "/standalone" in hits

            # 4. Missing traffic -> 404.
            assert (await client.post("/api/traffic/99999999/replay", json={}, headers=csrf_header(client))).status_code == 404

            async def _audit_actions(s):
                return list((await s.execute(select(AuditLog.action).where(AuditLog.action.in_(["traffic.replay", "traffic.replay_blocked"])))).scalars().all())

            actions = await run_read_tx(sf, _audit_actions)
            assert "traffic.replay" in actions and "traffic.replay_blocked" in actions
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_manual_retest_disposition_audited_and_preserves_status(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (_app, client, _url, _pw):
        from mendicant.db.tx import run_write_tx as _rwt

        async def _seed(s):
            s.add(Finding(id="f-disp-1", title="Disposition target", severity="medium", status="verified", retest_status="still_reproducible"))

        sf = _app.state.session_factory
        await _rwt(sf, _seed)
        r_bad = await client.post("/api/findings/f-disp-1/retest-disposition", json={"retest_status": "fixed", "reason": ""}, headers=csrf_header(client))
        assert r_bad.status_code in (400, 422)
        r_ok = await client.post(
            "/api/findings/f-disp-1/retest-disposition",
            json={"retest_status": "fixed", "reason": "Vendor patch 2.3.1 confirmed manually"},
            headers=csrf_header(client),
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["retest_status"] == "fixed" and r_ok.json()["status"] == "verified"

        async def _audit(s):
            row = await s.scalar(select(AuditLog).where(AuditLog.action == "finding.retest_disposition").limit(1))
            return row

        from mendicant.db.tx import run_read_tx as _rrd
        row = await _rrd(sf, _audit)
        assert row is not None and row.diff_json.get("reason") == "Vendor patch 2.3.1 confirmed manually"
        assert row.actor
