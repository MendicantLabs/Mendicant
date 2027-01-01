"""M4 tests: WAL maintenance, 7-daily/4-weekly retention, audit completeness and benchmarks."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from mendicant.db.models import AuditLog, Engagement, Intent
from mendicant.db.tx import run_write_tx
from mendicant.maintenance import (
    apply_auto_backup_retention,
    parse_auto_backup_timestamp,
    parse_backup_hhmm,
    passive_checkpoint_sync,
    run_auto_backup,
)
from tests.m1_auth_helpers import authed_asgi_context, csrf_header

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def test_retention_policy_seven_daily_four_weekly_and_sentinel(tmp_path: Path):
    auto_dir = tmp_path / "backups" / "auto"
    auto_dir.mkdir(parents=True)
    sentinel = tmp_path / "backups" / "mendicant-backup-20260101T000000Z-abcdef.zip"
    sentinel.write_bytes(b"manual sentinel")

    base = datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc)
    for d in range(45):
        dt = base + timedelta(days=d)
        name = f"mendicant-backup-{dt.strftime('%Y%m%dT%H%M%SZ')}-a1b2c3.zip"
        (auto_dir / name).write_bytes(b"dummy")
        # extra same-day snapshot
        dt2 = dt + timedelta(hours=2)
        (auto_dir / f"mendicant-backup-{dt2.strftime('%Y%m%dT%H%M%SZ')}-d4e5f6.zip").write_bytes(b"dummy2")
    # Non-matching filename must never be deleted.
    (auto_dir / "notes.txt").write_text("keep")

    out = apply_auto_backup_retention(auto_dir, daily_keep=7, weekly_keep=4)
    remaining = sorted(p.name for p in auto_dir.glob("*.zip"))
    assert set(remaining) == set(out["kept"])
    assert len(remaining) <= 11
    # Independent expected union: newest archive of 7 newest UTC dates + newest of 4 newest ISO weeks.
    # Recompute from the originally generated names list:
    orig_names = []
    for d in range(45):
        dt = base + timedelta(days=d)
        orig_names.append(f"mendicant-backup-{dt.strftime('%Y%m%dT%H%M%SZ')}-a1b2c3.zip")
        dt2 = dt + timedelta(hours=2)
        orig_names.append(f"mendicant-backup-{dt2.strftime('%Y%m%dT%H%M%SZ')}-d4e5f6.zip")
    by_day, by_wk = {}, {}
    for nm in sorted(orig_names, reverse=True):
        ts = parse_auto_backup_timestamp(nm)
        assert ts is not None
        by_day.setdefault(ts.date(), nm)
        iso = ts.isocalendar()
        by_wk.setdefault((iso.year, iso.week), nm)
    exp_set = set()
    for d in sorted(by_day, reverse=True)[:7]:
        exp_set.add(by_day[d])
    for w in sorted(by_wk, key=lambda k: by_wk[k], reverse=True)[:4]:
        exp_set.add(by_wk[w])
    assert set(remaining) == exp_set
    assert sentinel.is_file()
    assert (auto_dir / "notes.txt").exists()

    again = apply_auto_backup_retention(auto_dir, daily_keep=7, weekly_keep=4)
    assert again["pruned"] == []
    assert parse_auto_backup_timestamp("../../etc/passwd") is None
    assert parse_auto_backup_timestamp("mendicant-backup-notatime-abcdef.zip") is None


def test_backup_time_parsing_and_passive_checkpoint(tmp_path: Path):
    from scripts.benchmark_m4 import fixture_plan, percentile, summarize_ms

    assert parse_backup_hhmm("03:15") == (3, 15)
    assert parse_backup_hhmm("25:00") == (3, 0)
    assert parse_backup_hhmm("junk") == (3, 0)
    assert percentile([10, 20, 30], 50) == 20
    assert summarize_ms([1.0, 2.0, 3.0])["count"] == 3
    plan = fixture_plan({"exploration_nodes": 50_000})
    assert plan["exploration_nodes"] == 50_000
    assert (plan["goals"], plan["intents"], plan["facts"]) == (1000, 15000, 34000)

    # Fresh sqlite file in WAL mode: passive checkpoint succeeds on no-op WAL.
    import sqlite3

    db = tmp_path / "ckpt.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    res = passive_checkpoint_sync(db)
    assert res["busy"] == 0 and res["wal_bytes_after"] >= 0


@pytest.mark.asyncio
async def test_real_auto_backup_restore_and_api_visibility(tmp_path: Path):
    from scripts.soak_wal_m4 import _seed_minimal_db, verify_archive_on_disk
    from scripts.offline_backup_restore import restore_backup

    db_path = tmp_path / "srv" / "app.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    eid, _a1, _a2 = await _seed_minimal_db(db_path)
    out = await run_auto_backup(db_path, session_factory=None)
    arc = Path(out["auto_dir"]) / out["archive"]["filename"]
    v = await asyncio.to_thread(verify_archive_on_disk, arc, tmp_path)
    assert v["ok"] is True

    dest_dir = tmp_path / "second-machine"
    restored_db = dest_dir / "mendicant.db"
    rr = await asyncio.to_thread(
        restore_backup,
        restored_db,
        arc,
        backups_dir=dest_dir / "backups",
        check_lock=True,
    )
    assert rr["restored"] is True and rr["integrity"] == "ok"
    import sqlite3

    con = sqlite3.connect(str(restored_db))
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT count(*) FROM engagements").fetchone()[0] == 1
    finally:
        con.close()

    # Place auto archive under a real ASGI app's backups/auto/ and confirm list + download.
    async with authed_asgi_context(tmp_path / "api-srv") as (app, client, _url, _pw):
        from mendicant.db.seed import database_path_from_session_factory

        app_db = Path(database_path_from_session_factory(app.state.session_factory))
        app_auto = app_db.parent / "backups" / "auto"
        app_auto.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.copy2(arc, app_auto / arc.name)
        r = await client.get("/api/backups")
        assert r.status_code == 200, r.text
        assert arc.name in [item["filename"] for item in r.json()["items"]]
        dl = await client.get(f"/api/backups/{arc.name}/download")
        assert dl.status_code == 200 and len(dl.content) == arc.stat().st_size


@pytest.mark.asyncio
async def test_retest_start_single_and_cancel_audit_rows(tmp_path: Path):
    from mendicant.retest.runner import RetestManager
    from mendicant.llm.types import ToolDispatchResult
    from mendicant.llm.types import LLMCallResult, ToolInvocation

    from tests.test_m3_wave1_backend import ScriptedPool, _FakeRuntime, FakeGate

    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        sf = app.state.session_factory
        old_rm = getattr(app.state, "retest_manager", None)
        if old_rm is not None:
            await old_rm.aclose()

        # Use a verified standalone-style finding (no task) with explicit target.
        async def _mk(s):
            from mendicant.db.models import Finding

            s.add(Finding(id="f-audit-cancel", title="Audit cancel target", severity="medium", status="verified"))

        await run_write_tx(sf, _mk)
        gate_entered = asyncio.Event()
        release_gate = asyncio.Event()

        async def slow_gate(inv, kwargs):
            gate_entered.set()
            try:
                await asyncio.wait_for(release_gate.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            return ToolDispatchResult(content="slow done", metadata={"tool_execution_id": "exec-audit-1"})

        def pool_fn(messages, idx):
            if idx == 0:
                return LLMCallResult(tool_calls=[ToolInvocation(id="t1", name="http_request", arguments={"url": "http://127.0.0.1"})])
            return LLMCallResult(content="done")

        rm = RetestManager(sf, pool=ScriptedPool(pool_fn), tool_runtime=_FakeRuntime(), tool_gate=FakeGate(slow_gate))
        app.state.retest_manager = rm
        try:
            h = csrf_header(client)
            r = await client.post(
                "/api/findings/f-audit-cancel/retest",
                json={"scope_acknowledged": True, "target": "127.0.0.1"},
                headers=h,
            )
            assert r.status_code == 202, r.text
            rid = r.json()["id"]
            await asyncio.wait_for(gate_entered.wait(), timeout=3.0)

            cr = await client.post(f"/api/retests/{rid}/cancel", headers=csrf_header(client))
            assert cr.status_code == 200, cr.text

            async def _audits(s):
                rows = (await s.execute(select(AuditLog).where(AuditLog.action.in_(["finding.retest_started", "retest.started", "finding.retest_cancelled"])))).scalars().all()
                return [(x.action, x.diff_json) for x in rows]

            rows = await asyncio.wait_for(run_write_tx(sf, _audits), timeout=5.0)
            names = [a for a, _ in rows]
            assert names.count("finding.retest_started") == 1
            assert "retest.started" not in names
            assert names.count("finding.retest_cancelled") == 1
        finally:
            release_gate.set()
            await rm.aclose()


@pytest.mark.asyncio
async def test_requeue_and_sandbox_stop_audits(tmp_path: Path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, _url, _pw):
        sf = app.state.session_factory
        eid = "55555555-5555-4555-8555-555555555555"
        iid = "66666666-6666-4666-8666-666666666666"

        async def _seed(s):
            s.add(Engagement(id=eid, name="Audit task", status="draft", scope_json={"allowed_networks": ["127.0.0.1/32"]}))
            s.add(Intent(id=iid, engagement_id=eid, instruction="requeue me", status="failed", max_attempts=2))

        await run_write_tx(sf, _seed)
        h = csrf_header(client)
        rq = await client.post(f"/api/intents/{iid}/requeue-as-new", json={}, headers=h)
        assert rq.status_code in (200, 201), rq.text
        sb = await client.post(f"/api/tasks/{eid}/sandbox/stop", headers=h)
        assert sb.status_code == 200, sb.text

        async def _count_actions(s):
            rows = (await s.execute(select(AuditLog).where(AuditLog.action.in_(["intent.requeued_as_new", "task.sandbox_stop"])))).scalars().all()
            return [r.action for r in rows]

        actions = await run_write_tx(sf, _count_actions)
        assert "intent.requeued_as_new" in actions
        assert "task.sandbox_stop" in actions


def test_audit_coverage_inventory_zero_unclassified():
    from scripts.audit_coverage_m4 import collect_audit_inventory

    inv = collect_audit_inventory()
    c = inv["counts"]
    assert c["needs_review"] == 0
    assert c["mutating_routes_total"] >= 86
    assert c["audited_total_including_service_and_helpers"] + c["exempt"] + c["diagnostic_or_runtime_reload"] == c["mutating_routes_total"]


@pytest.mark.asyncio
async def test_mini_soak_harness_completes_and_restores(tmp_path: Path):
    from scripts.soak_wal_m4 import parse_args, run_soak

    ns = parse_args([
        "--work-dir", str(tmp_path / "mini-soak"),
        "--duration-s", "2.5",
        "--checkpoint-interval-s", "0.8",
        "--backup-interval-s", "0",
        "--writer-tasks", "2",
        "--writer-sleep-s", "0.02",
    ])
    report = await run_soak(ns)
    assert report["pass"] is True, report["workload_totals"]
    assert report["checkpoints"]["count"] >= 2
    assert report["workload_totals"]["write_tx_count"] > 0
    assert report["restore_verification"]["final_archive_restored"] is True
    assert report["pragmas_match_fr_nfr_02"] is True
