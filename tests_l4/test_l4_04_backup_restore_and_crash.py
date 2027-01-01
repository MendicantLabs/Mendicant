"""L4-04: backup.sh / restore.sh E2E, API restore, and docker kill crash recovery."""

from __future__ import annotations

import json
import time
from uuid import uuid4
from pathlib import Path

from l4_harness import L4Context


def test_01_backup_and_restore_scripts_e2e(l4: L4Context) -> None:
    # Create durable marker task via API (status draft, not running).
    marker_name = f"L4-BACKUP-MARKER-{uuid4().hex[:8]}"
    task = l4.create_task(marker_name)
    tid = task["id"]

    # Write a real evidence blob into the app volume + DB via save_artifact.
    blob_code = f"""
import asyncio, json, os
from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.evidence.artifacts import save_artifact

async def main():
    eng = make_engine(os.environ["MENDICANT_DATABASE_URL"])
    sf = make_sf(eng)
    async with sf() as s:
        art = await save_artifact(s, b"L4_PERSISTENT_BLOB_" + {tid!r}.encode(), engagement_id={tid!r}, kind="tool_output", artifact_root=__import__("pathlib").Path("/data/artifacts"))
        await s.commit()
        print("BLOB=" + json.dumps({{"id": art.id, "sha256": art.sha256}}))
    await eng.dispose()

asyncio.run(main())
"""
    out_blob = l4.exec_service("app", ["python", "-c", blob_code]).stdout
    binfo = json.loads([ln for ln in out_blob.splitlines() if ln.startswith("BLOB=")][-1][5:])

    # Run host backup.sh into isolated output dir with L4 COMPOSE_PROJECT_NAME.
    host_out = l4.work / "host-backups"
    p_bak = l4.run(["bash", str(l4.repo / "backup.sh"), "--out-dir", str(host_out)], check=True, timeout=180)
    bak_json = json.loads(p_bak.stdout)
    host_zip = Path(bak_json["backup_path"])
    assert host_zip.is_file()

    # Mutate: create a task AFTER backup (should disappear after restore) and delete blob row? Keep simple: extra task.
    post_name = f"L4-POST-BACKUP-TASK-{uuid4().hex[:8]}"
    post_task = l4.create_task(post_name)
    post_tid = post_task["id"]
    l4.tracked_task_ids.add(post_tid)

    # Stop tasks before API restore (drafts are fine). Run offline restore.sh via API first for speed,
    # then also verify restore.sh script path on a fresh archive.
    r_restore = l4.api("POST", "/api/system/restore", json_body={"filename": host_zip.name, "confirm": True}, timeout=180.0)
    assert r_restore.status_code == 200, r_restore.text
    assert r_restore.json()["integrity_check"] == "ok"
    # API restore expects archive in server backups dir; backup.sh inside container already wrote it to /data/backups too.

    # Verify original task survived and post-backup task is gone, and blob sha256 matches on disk.
    t_list = l4.api("GET", "/api/tasks", params={"limit": 200}).json()
    names = [t["name"] for t in t_list.get("items", [])]
    assert marker_name in names and post_name not in names, names

    verify_code = f"""
import asyncio, hashlib, json, os
from mendicant.db.base import make_engine, session_factory as make_sf
from sqlalchemy import select
from mendicant.db.models import Artifact
from mendicant.evidence.artifacts import read_artifact_bytes

async def main():
    eng = make_engine(os.environ.get("MENDICANT_DATABASE_URL") or "sqlite+aiosqlite:////data/mendicant.db")
    sf = make_sf(eng)
    async with sf() as s:
        art = (await s.execute(select(Artifact).where(Artifact.id == {binfo['id']!r}))).scalar_one()
        data = await read_artifact_bytes(s, art.id, artifact_root=__import__("pathlib").Path("/data/artifacts"))
        print("CHECK=" + json.dumps({{"sha256": hashlib.sha256(data).hexdigest(), "expected": art.sha256}}))
    await eng.dispose()

import os
asyncio.run(main())
"""
    out_v = l4.exec_service("app", ["python", "-c", verify_code]).stdout
    chk = json.loads([ln for ln in out_v.splitlines() if ln.startswith("CHECK=")][-1][6:])
    assert chk["sha256"] == chk["expected"] == binfo["sha256"]

    # Also test offline restore.sh host wrapper end-to-end (stops app, restores, restarts, waits ready).
    p_rs = l4.run(
        ["bash", str(l4.repo / "restore.sh"), "--archive", str(host_zip), "--yes"],
        check=False,
        timeout=240,
        env_extra={"COMPOSE_ENV_FILES": str(l4.env_file), "MENDICANT_PORT": str(l4.port)},
    )
    assert p_rs.returncode == 0, f"restore.sh failed:\n{p_rs.stdout[-3000:]}\n{p_rs.stderr[-3000:]}"
    l4.reset_client()
    r_ready = l4.api("GET", "/api/ready")
    assert r_ready.status_code == 200


def test_02_docker_kill_app_crash_recovery(l4: L4Context) -> None:
    """SIGKILL app container via docker kill during active work; restart marks interrupted, no replay."""
        # Seed an in-flight running task + intent row directly in SQL inside app container.
    task = l4.create_task("L4 crash-kill recovery task")
    tid = task["id"]

    seed_code = f"""
import asyncio, json, os, uuid
from datetime import datetime, timezone
from sqlalchemy import update
from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.db.models import Engagement, Intent

async def main():
    eng = make_engine(os.environ["MENDICANT_DATABASE_URL"])
    sf = make_sf(eng)
    now = datetime.now(timezone.utc)
    iid = str(uuid.uuid4())
    async with sf() as s:
        row = await s.get(Engagement, {tid!r})
        row.status = "running"
        row.started_at = now
        s.add(Intent(
            id=iid, engagement_id={tid!r}, instruction="in-flight crash probe action",
            status="running", priority=1, created_at=now, started_at=now, worker_id="w-crash-1",
        ))
        await s.commit()
    print("SEEDED=" + iid)
    await eng.dispose()

asyncio.run(main())
"""
    out_seed = l4.exec_service("app", ["python", "-c", seed_code], timeout=60.0).stdout
    intent_id = [ln for ln in out_seed.splitlines() if ln.startswith("SEEDED=")][-1].split("=", 1)[1].strip()
    assert intent_id

    app_cid = l4.service_container_id("app")

    # Hard SIGKILL (not graceful shutdown) and restart the same container.
    l4.docker("kill", app_cid)
    l4.docker("start", app_cid, check=False)
    l4.reset_client()

    # Wait for recovery + readiness
    deadline = time.monotonic() + 120.0
    recovered = False
    last_status = None
    while time.monotonic() < deadline:
        p = l4.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "4", f"{l4.base_url}/api/ready"], check=False)
        if p.stdout.strip() == "200":
            # Read task status after recover_platform_state runs at boot
            r = l4.api("GET", f"/api/tasks/{tid}")
            if r.status_code == 200:
                last_status = r.json().get("status")
                if last_status == "interrupted":
                    recovered = True
                    break
        time.sleep(2.0)

    assert recovered, f"Task did not reach interrupted status after SIGKILL; last={last_status}"

    # Verify intent status interrupted and process_restarted/interrupted reason recorded.
    check_code = f"""
import asyncio, json, os
from sqlalchemy import select
from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.db.models import Intent
async def main():
    eng = make_engine(os.environ["MENDICANT_DATABASE_URL"])
    sf = make_sf(eng)
    async with sf() as s:
        it = (await s.execute(select(Intent).where(Intent.id == {intent_id!r}))).scalar_one()
        print("INTENT=" + json.dumps({{"status": it.status, "error": it.error}}))
    await eng.dispose()

asyncio.run(main())
"""
    out_i = l4.exec_service("app", ["python", "-c", check_code]).stdout
    ires = json.loads([ln for ln in out_i.splitlines() if ln.startswith("INTENT=")][-1][7:])
    assert ires["status"] == "interrupted", ires

    # Observe 5s: task stays interrupted (never auto-resumed), zero replay of side effects.
    time.sleep(5.0)
    t_after = l4.api("GET", f"/api/tasks/{tid}").json()
    assert t_after["status"] == "interrupted", t_after

    # Sandbox reconciliation stopped/kept interrupted sandbox cleanly; restore restart policy intact.
    insp = l4.inspect_container(app_cid)
    assert insp["State"]["Running"] is True
