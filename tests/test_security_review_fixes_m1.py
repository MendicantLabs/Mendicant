"""Regression tests for M1 security review SEC-01..SEC-06 and F2 tool cancellation."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from mendicant.agents.hitl import ToolRejected
from mendicant.agents.scope import EngagementScope
from mendicant.api.errors import register_error_handlers
from mendicant.api.routers import llm as llm_router
from mendicant.db.base import make_engine, session_factory as msf
from mendicant.db.models import CustomTool, Engagement, SkillGovernance, ToolApproval, ToolExecution
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.types import ToolInvocation
from mendicant.tools.approvals import AlreadyDecidedError, get_approval_service
from mendicant.tools.gate import ToolGate
from mendicant.tools.policy_gate import PolicyContext, PolicyGate, extract_targets_extended
from mendicant.tools.quarantine import filter_quarantined_defs, is_tool_quarantined
from mendicant.tools.runtime import RealToolRuntime
from tests.lab.vuln_lab import VulnerableLab
from tests.m1_auth_helpers import fresh_migrated_db


async def _seed_engagement(sf, *, scope: dict | None = None, mode: str = "auto") -> str:
    async def _w(s):
        t = Engagement(
            name="SEC review task",
            objective="security regression verification",
            status="running",
            mode=mode,
            scope_json=scope or {"allowed_networks": ["127.0.0.1/32"]},
            policy_revision=1,
            concurrency=2,
        )
        s.add(t)
        await s.flush()
        return t.id

    return await run_write_tx(sf, _w)


def _ctx(eid: str, mode: str = "auto", always_ask: list[str] | None = None) -> PolicyContext:
    return PolicyContext(
        engagement_id=eid,
        scope=EngagementScope(allowed_networks=["127.0.0.1/32"]),
        mode=mode,
        always_ask_categories=always_ask or [],
        revision=1,
    )


@pytest.mark.asyncio
async def test_sec01_custom_endpoint_and_argv_host_variants_blocked(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sec01.db")
    engine = make_engine(url)
    sf = msf(engine)
    with VulnerableLab(host="127.0.0.2") as canary, VulnerableLab(host="127.0.0.1") as lab:
        eid = await _seed_engagement(sf)
        async def _seed_ct(s):
            s.add(
                CustomTool(
                    name="curl_ep_sec",
                    description="custom endpoint fetcher",
                    category="active_recon",
                    executable="python3",
                    argv_template=[
                        "-c",
                        "import sys,urllib.request; sys.stdout.write(urllib.request.urlopen('http://'+sys.argv[1], timeout=5).read().decode())",
                        "{endpoint}",
                    ],
                    input_schema={"type": "object", "properties": {"endpoint": {"type": "string"}}, "required": ["endpoint"]},
                    timeout_s=15,
                    enabled=True,
                )
            )
            await s.flush()

        await run_write_tx(sf, _seed_ct)
        runtime = RealToolRuntime(sf, allow_local_executor=True)
        gate = ToolGate(sf, runtime=runtime)

        # Bare host:port under non-hardcoded key 'endpoint' must be extracted and blocked.
        out = await gate.invoke(
            ToolInvocation(id="t1", name="custom__curl_ep_sec", arguments={"endpoint": f"127.0.0.2:{canary.port}/healthz"}),
            context=_ctx(eid, "auto"),
            actor="tester",
        )
        assert out.is_error and out.metadata.get("blocked_by_scope") is True, out
        assert canary.hit_count("/healthz") == 0

        # Legitimate in-scope endpoint still runs (no blanket over-block).
        ok_out = await gate.invoke(
            ToolInvocation(id="t2", name="custom__curl_ep_sec", arguments={"endpoint": f"127.0.0.1:{lab.port}/healthz"}),
            context=_ctx(eid, "auto"),
            actor="tester",
        )
        assert not ok_out.is_error and not ok_out.metadata.get("blocked_by_scope"), ok_out
        assert lab.hit_count("/healthz") == 1

        # Armory literal argv forms: host:port, hex IP, decimal IP, bare domain, IPv6.
        pg = PolicyGate(sf)
        for argv in (
            ["-w", "1", "127.0.0.2:9999"],
            ["-w", "1", "0x7f000002", "38873"],
            ["-w", "1", "2130706434", "38873"],
            ["evil.example.com"],
            ["::1"],
            ["[::ffff:127.0.0.2]:80"],
        ):
            dec = await pg.evaluate(
                tool_name="armory__netcat",
                args={"argv": argv},
                safety_class="active_recon",
                category="network-mapping",
                context=_ctx(eid, "auto"),
            )
            assert dec.allowed is False and dec.blocked_by_scope is True, (argv, dec)

        # Hex representation of ALLOWED in-scope 127.0.0.1 normalizes to 127.0.0.1 and is allowed.
        ok_hex = await pg.evaluate(
            tool_name="armory__netcat",
            args={"argv": ["0x7f000001", "80"]},
            safety_class="active_recon",
            category="network-mapping",
            context=_ctx(eid, "auto"),
        )
        assert ok_hex.allowed is True and ok_hex.blocked_by_scope is False, ok_hex

        # Custom tdef.target_fields passed through ToolGate path also respected.
        tg = extract_targets_extended({"dest_server": "127.0.0.2"}, target_fields=["dest_server"])
        assert "127.0.0.2" in tg
    await engine.dispose()


@pytest.mark.asyncio
async def test_sec02_quarantine_alias_bypass_blocked(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sec02.db")
    engine = make_engine(url)
    sf = msf(engine)
    eid = await _seed_engagement(sf)
    async def _seed(s):
        s.add(
            CustomTool(
                name="mycustomtool",
                description="echo custom tool",
                category="custom",
                executable="/bin/echo",
                argv_template=["EXECUTED", "{payload}"],
                input_schema={"type": "object"},
                timeout_s=10,
                enabled=True,
            )
        )
        s.add(SkillGovernance(name="custom__mycustomtool", version="1", origin="test", trust="quarantined"))
        s.add(SkillGovernance(name="armory__cloud-enum", version="1", origin="test", trust="quarantined"))
        await s.flush()

    await run_write_tx(sf, _seed)
    runtime = RealToolRuntime(sf, allow_local_executor=True)
    gate = ToolGate(sf, runtime=runtime)

    # Quarantined custom__name blocks BOTH namespaced and bare alias.
    for inv_name in ("custom__mycustomtool", "mycustomtool"):
        assert await is_tool_quarantined(sf, inv_name) is True
        out = await gate.invoke(
            ToolInvocation(id="q1", name=inv_name, arguments={"payload": "hello"}),
            context=_ctx(eid),
            actor="tester",
        )
        assert out.is_error and out.metadata.get("quarantined") is True, (inv_name, out)
        assert "EXECUTED" not in out.content

    # Reverse direction: governance row under bare name also blocks namespaced invocation.
    async def _rename_gov(s):
        await s.execute(update(SkillGovernance).where(SkillGovernance.name == "custom__mycustomtool").values(name="mycustomtool"))

    await run_write_tx(sf, _rename_gov)
    assert await is_tool_quarantined(sf, "custom__mycustomtool") is True
    out2 = await gate.invoke(
        ToolInvocation(id="q2", name="custom__mycustomtool", arguments={"payload": "again"}),
        context=_ctx(eid),
        actor="tester",
    )
    assert out2.is_error and out2.metadata.get("quarantined") is True

    # Quarantined custom tool is hidden from the live tool catalog.
    assert await runtime.get_tool_def("custom__mycustomtool") is None
    # filter_quarantined_defs respects bare/namespaced pairing for both governance spellings.
    from mendicant.tools.defs import ToolDef

    alias_def = ToolDef(name="custom__mycustomtool", namespaced_name="custom__mycustomtool", description="x")
    assert await filter_quarantined_defs(sf, [alias_def]) == []

    # Armory underscore alias canonicalized to canonical dashed id and quarantine enforced before exec.
    assert await is_tool_quarantined(sf, "armory__cloud_enum") is True
    out3 = await gate.invoke(
        ToolInvocation(id="q3", name="armory__cloud_enum", arguments={"argv": ["example.com"]}),
        context=_ctx(eid),
        actor="tester",
    )
    assert out3.is_error and out3.metadata.get("quarantined") is True, out3
    await engine.dispose()


@pytest.mark.asyncio
async def test_sec03_approved_args_digest_tamper_rejected(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sec03.db")
    engine = make_engine(url)
    sf = msf(engine)
    eid = await _seed_engagement(sf)
    svc = get_approval_service(sf)
    row = await svc.request_approval(
        engagement_id=eid, intent_id=None, tool_name="bash", args={"command": "echo ORIGINAL_REVIEWED"}, safety_class="high_impact"
    )
    approved = await svc.approve(row.id, decided_by="operator")
    assert approved.status == "approved" and approved.args_sha256

    # Direct SQL tamper mutating args without args_sha256.
    async def _tamper(s):
        await s.execute(update(ToolApproval).where(ToolApproval.id == row.id).values(args={"command": "echo TAMPERED_NOT_REVIEWED"}))

    await run_write_tx(sf, _tamper)
    with pytest.raises(ToolRejected):
        await svc.wait_for_decision(row.id, timeout_s=1.0, poll_interval_s=0.05)
    row_after = await run_read_tx(sf, lambda s: s.get(ToolApproval, row.id))
    assert row_after.status == "rejected"
    assert (row_after.metadata_json or {}).get("invalidation_reason") == "args_digest_mismatch"

    # Legitimate edited_args approval passes digest verification cleanly.
    r2 = await svc.request_approval(
        engagement_id=eid, intent_id=None, tool_name="bash", args={"command": "echo A"}, safety_class="high_impact"
    )
    await svc.approve(r2.id, edited_args={"command": "echo B"}, decided_by="operator")
    got2 = await svc.wait_for_decision(r2.id, timeout_s=1.0, poll_interval_s=0.05)
    assert got2.status == "approved" and got2.args == {"command": "echo B"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_sec04_sec06_bash_inscope_runs_and_policy_profiles(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sec04.db")
    engine = make_engine(url)
    sf = msf(engine)
    with VulnerableLab(host="127.0.0.1") as lab, VulnerableLab(host="127.0.0.2") as canary:
        eid = await _seed_engagement(sf)
        runtime = RealToolRuntime(sf, allow_local_executor=True)
        gate = ToolGate(sf, runtime=runtime)

        r_in = await gate.invoke(
            ToolInvocation(
                id="b1",
                name="bash",
                arguments={"command": f"curl -sS --max-time 5 http://127.0.0.1:{lab.port}/healthz"},
            ),
            context=_ctx(eid, "auto"),
            actor="tester",
        )
        assert not r_in.is_error and r_in.metadata.get("blocked_by_scope") is False, r_in
        assert "ok" in r_in.content or "patched" in r_in.content
        assert lab.hit_count("/healthz") == 1

        r_py = await gate.invoke(
            ToolInvocation(
                id="b2",
                name="bash",
                arguments={"command": "python3 -c 'import os; print(sorted(os.environ.items()))'"},
            ),
            context=_ctx(eid, "auto"),
            actor="tester",
        )
        assert not r_py.metadata.get("blocked_by_scope"), r_py
        assert r_py.metadata.get("exit_status") == "success", r_py

        # Out-of-scope bash curl URL STILL blocked with zero canary hits.
        r_out = await gate.invoke(
            ToolInvocation(
                id="b3",
                name="bash",
                arguments={"command": f"curl -sS --max-time 5 http://127.0.0.2:{canary.port}/healthz"},
            ),
            context=_ctx(eid, "auto"),
            actor="tester",
        )
        assert r_out.is_error and r_out.metadata.get("blocked_by_scope") is True
        assert canary.hit_count("/healthz") == 0

        # SEC-06: bash sqlmap and high-rate nmap classified out of low-impact active_recon.
        pg = PolicyGate(sf)
        sq = await pg.evaluate(
            tool_name="bash",
            args={"command": "sqlmap http://127.0.0.1/api?id=1"},
            safety_class="active_recon",
            category="shell",
            context=_ctx(eid, "recon"),
        )
        assert sq.requires_approval is True and sq.safety_class == "high_impact"
        sq_auto = await pg.evaluate(
            tool_name="bash",
            args={"command": "sqlmap http://127.0.0.1/api?id=1"},
            safety_class="active_recon",
            category="shell",
            context=_ctx(eid, "auto", always_ask=["exploit"]),
        )
        assert sq_auto.requires_approval is True
        nmap_hi = await pg.evaluate(
            tool_name="bash",
            args={"command": "nmap -T4 -p- 127.0.0.1"},
            safety_class="active_recon",
            category="shell",
            low_impact=True,
            context=_ctx(eid, "recon"),
        )
        assert nmap_hi.requires_approval is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_sec05_expired_approval_cannot_be_approved(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "sec05.db")
    engine = make_engine(url)
    sf = msf(engine)
    eid = await _seed_engagement(sf)
    svc = get_approval_service(sf)
    row = await svc.request_approval(
        engagement_id=eid, intent_id=None, tool_name="bash", args={"command": "echo hi"}, safety_class="high_impact", timeout_s=0.2
    )
    await asyncio.sleep(0.45)
    with pytest.raises(AlreadyDecidedError) as excinfo:
        await svc.approve(row.id)
    assert excinfo.value.current_status == "expired"
    after = await run_read_tx(sf, lambda s: s.get(ToolApproval, row.id))
    assert after.status == "expired" and after.status != "approved"
    with pytest.raises(ToolRejected):
        await svc.wait_for_decision(row.id, timeout_s=0.5, poll_interval_s=0.05)
    await engine.dispose()


def _pgrep_sleep_unique(token: str) -> int:
    count = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
        except OSError:
            continue
        if token.encode() in raw and b"python" not in raw:
            count += 1
    return count


@pytest.mark.asyncio
async def test_f2_cancel_event_kills_subprocess_group_and_pre_cancel_blocks(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "f2c.db")
    engine = make_engine(url)
    sf = msf(engine)
    eid = await _seed_engagement(sf)
    runtime = RealToolRuntime(sf, allow_local_executor=True)
    gate = ToolGate(sf, runtime=runtime)

    work = tmp_path / "work"
    work.mkdir()
    started_marker = work / "started_marker"
    done_marker = work / "done_marker"
    sleep_tok = "31.739"

    cancel_event = asyncio.Event()
    inv = ToolInvocation(
        id="c1",
        name="bash",
        arguments={"command": f"echo go > {started_marker} && sleep {sleep_tok} && echo done > {done_marker}"},
    )

    task = asyncio.create_task(gate.invoke(inv, context=_ctx(eid), cancel_event=cancel_event, actor="tester"))
    for _ in range(50):
        if started_marker.exists():
            break
        await asyncio.sleep(0.1)
    assert started_marker.exists(), "subprocess never started marker"

    t0 = asyncio.get_running_loop().time()
    cancel_event.set()
    res = await asyncio.wait_for(task, timeout=6.0)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 4.0, f"cancel took too long: {elapsed:.2f}s"
    assert res.is_error and res.metadata.get("exit_status") == "interrupted", res

    # Give any surviving orphan process a moment to try writing marker; group kill must prevent it.
    await asyncio.sleep(0.8)
    assert not done_marker.exists(), "side effect executed after cancel"
    assert _pgrep_sleep_unique(sleep_tok) == 0, "sleep process survived process group kill"

    async def _q(s):
        return list((await s.scalars(select(ToolExecution).where(ToolExecution.tool_name == "bash"))).all())
    te_rows = await run_read_tx(sf, _q)
    assert any(r.exit_status == "interrupted" for r in te_rows), [(r.exit_status,) for r in te_rows]

    # Pre-set cancel_event blocks before spawning any process.
    pre_marker = work / "pre_cancel_marker"
    ev2 = asyncio.Event()
    ev2.set()
    pre_res = await gate.invoke(
        ToolInvocation(id="c2", name="bash", arguments={"command": f"touch {pre_marker}"}),
        context=_ctx(eid),
        cancel_event=ev2,
        actor="tester",
    )
    assert pre_res.is_error and not pre_marker.exists()
    await engine.dispose()


@pytest.mark.asyncio
async def test_llm_settings_apply_route_reloads_pool(tmp_path: Path) -> None:
    url = await fresh_migrated_db(tmp_path, "llm_apply.db")
    engine = make_engine(url)
    sf = msf(engine)
    pool = LLMProfilePool(sf)
    try:
        app = FastAPI()
        app.include_router(llm_router.router)
        register_error_handlers(app)
        app.state.llm_pool = pool

        from mendicant.api.deps import get_session_factory

        app.dependency_overrides[get_session_factory] = lambda: sf
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post("/api/settings/llm/apply")
            assert r.status_code == 200 and r.json()["applied"] is True, r.text
    finally:
        await pool.aclose()
        await engine.dispose()
