"""M2 online backup/restore with artifact blobs, CA routes, and offline scripts."""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from m1_auth_helpers import authed_asgi_context, csrf_header, url_to_db_file
from mendicant.db.models import Engagement
from mendicant.db.tx import run_write_tx
from mendicant.evidence.artifacts import save_artifact
from tests.m2_sandbox_fake import FakeProxyControlClient

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "offline_backup_restore.py"


async def _seed_eng_and_artifact(app, eng_id: str, payload: bytes) -> str:
    sf = app.state.session_factory

    async def _tx(session):
        session.add(Engagement(id=eng_id, name=f"eng {eng_id}", status="completed"))
        await session.flush()
        art = await save_artifact(
            session,
            payload,
            engagement_id=eng_id,
            kind="raw_output",
            mime_type="text/plain",
            artifact_root=Path(app.state.engine.url.database).resolve().parent / "artifacts",
        )
        return art.id

    return await run_write_tx(sf, _tx)


@pytest.mark.asyncio
async def test_online_backup_mutate_restore_preserves_blobs_and_integrity(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, url, _pw):
        h = csrf_header(client)
        blob_payload = __import__("os").urandom(512 * 1024)
        await _seed_eng_and_artifact(app, "engKeep0001", blob_payload)
        import hashlib as _hl
        art_dir_pre = url_to_db_file(url).parent / "artifacts"
        pre_blob_shas = {_hl.sha256(q.read_bytes()).hexdigest() for q in art_dir_pre.rglob("*") if q.is_file()}
        assert pre_blob_shas

        b = await client.post("/api/system/backup", json={}, headers=h)
        assert b.status_code == 200, b.text
        info = b.json()
        fname = info["filename"]

        db_path = url_to_db_file(url)
        # Verify backup archive contains the artifact blob with matching sha256
        with zipfile.ZipFile(Path(db_path).parent / "backups" / fname) as zf:
            man = json.loads(zf.read("manifest.json"))
            art_entries = [k for k in man["files"] if k.startswith("artifacts/")]
            assert len(art_entries) >= 1, man["files"].keys()
            for k in art_entries:
                assert hashlib.sha256(zf.read(k)).hexdigest() == man["files"][k]["sha256"]

        # Mutate DB and blobs after backup
        await _seed_eng_and_artifact(app, "engMutate001", b"post-backup-extra-blob")

        # Restore requires explicit confirm
        no_confirm = await client.post("/api/system/restore", json={"filename": fname}, headers=h)
        assert no_confirm.status_code == 400
        assert no_confirm.json()["error"]["code"] == "restore_confirmation_required"

        res = await client.post(
            "/api/system/restore",
            json={"filename": fname, "confirm": True},
            headers=h,
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["restored"] is True and body["integrity_check"] == "ok"
        assert body["artifacts_restored"] >= 1
        assert body["pre_restore_backup"]

        # Verify restored DB via fresh read sessions
        async def _ids(session):
            return set((await session.execute(select(Engagement.id))).scalars().all())

        ids = await __import__("mendicant.db.tx", fromlist=["run_read_tx"]).run_read_tx(app.state.session_factory, _ids)
        assert "engKeep0001" in ids
        assert "engMutate001" not in ids

        import sqlite3 as _sq

        with _sq.connect(f"file:{db_path}?mode=ro", uri=True) as con:
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (db_path.stat().st_mode & 0o777) == 0o600
        post_blob_shas = {_hl.sha256(q.read_bytes()).hexdigest() for q in (db_path.parent / "artifacts").rglob("*") if q.is_file()}
        assert pre_blob_shas.issubset(post_blob_shas)

        # Corrupt archive hash mismatch rejected without touching live DB
        bad_name = "mendicant-backup-20990101T000000Z-abcdef.zip"
        with zipfile.ZipFile(Path(db_path).parent / "backups" / fname) as src_zf, zipfile.ZipFile(
            Path(db_path).parent / "backups" / bad_name, "w"
        ) as out_zf:
            for n in src_zf.namelist():
                data = src_zf.read(n)
                if n == "mendicant.db":
                    data = b"tampered" + data[8:]
                out_zf.writestr(n, data)

        bad = await client.post("/api/system/restore", json={"filename": bad_name, "confirm": True}, headers=h)
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] in ("backup_integrity_failed", "backup_db_integrity_failed")
        ids_after = await __import__("mendicant.db.tx", fromlist=["run_read_tx"]).run_read_tx(app.state.session_factory, _ids)
        assert "engKeep0001" in ids_after

        # Zip-slip member rejected safely
        slip_name = "mendicant-backup-20990102T000000Z-abcdef.zip"
        with zipfile.ZipFile(Path(db_path).parent / "backups" / slip_name, "w") as zf:
            zf.writestr("../evil.txt", "pwned")
            zf.writestr("mendicant.db", b"")
            zf.writestr("manifest.json", "{}")
        slip = await client.post("/api/system/restore", json={"filename": slip_name, "confirm": True}, headers=h)
        assert slip.status_code == 400
        assert slip.json()["error"]["code"] in ("unsafe_archive_member", "invalid_backup_archive")

        # Active running task blocks restore with 409
        async def _run_row(session):
            session.add(Engagement(id="engRunning1", name="running", status="running"))
        await run_write_tx(app.state.session_factory, _run_row)
        blocked = await client.post("/api/system/restore", json={"filename": fname, "confirm": True}, headers=h)
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "active_tasks_running"


@pytest.mark.asyncio
async def test_proxy_ca_routes_and_status(tmp_path, monkeypatch):
    monkeypatch.delenv("MENDICANT_PROXY_CONTROL_URL", raising=False)
    async with authed_asgi_context(tmp_path / "srv") as (app, client, url, _pw):
        # No proxy configured -> clean 503, not 500
        r_none = await client.get("/api/proxy/ca.crt")
        assert r_none.status_code == 503
        assert r_none.json()["error"]["code"] == "proxy_not_configured"
        st = await client.get("/api/proxy/status")
        assert st.status_code == 200 and st.json()["configured"] is False

        fake = FakeProxyControlClient()
        app.state.proxy_control_client = fake
        for path in ("/api/proxy/ca.crt", "/api/traffic/ca-cert"):
            r = await client.get(path)
            assert r.status_code == 200
            assert b"BEGIN CERTIFICATE" in r.content and b"PRIVATE KEY" not in r.content

        fake.attribution_anomalies = 3
        st2 = await client.get("/api/proxy/status")
        assert st2.status_code == 200 and st2.json()["attribution_anomalies"] == 3

        fake.fail_ca = True
        r_fail = await client.get("/api/proxy/ca.crt")
        assert r_fail.status_code == 503 and r_fail.json()["error"]["code"] == "proxy_ca_unavailable"


def _make_plain_sqlite(path: Path, value: str) -> None:
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE sample(k TEXT PRIMARY KEY, v TEXT)")
        con.execute("INSERT INTO sample VALUES('row1', ?)", (value,))


def test_offline_backup_restore_script_and_flock_guard(tmp_path):
    db_dir = tmp_path / "data"
    db_dir.mkdir()
    db = db_dir / "mendicant.db"
    out_dir = db_dir / "backups"
    _make_plain_sqlite(db, "alpha")

    p1 = subprocess.run(
        [sys.executable, str(SCRIPT), "backup", "--db", str(db), "--out-dir", str(out_dir)],
        cwd="/",
        capture_output=True,
        text=True,
    )
    assert p1.returncode == 0, p1.stderr
    info = json.loads(p1.stdout)
    archive = Path(info["path"])
    assert archive.is_file() and info["sha256"] == __import__("hashlib").sha256(archive.read_bytes()).hexdigest()

    with sqlite3.connect(db) as con:
        con.execute("UPDATE sample SET v='beta' WHERE k='row1'")

    p2 = subprocess.run(
        [sys.executable, str(SCRIPT), "restore", "--db", str(db), "--archive", str(archive)],
        cwd="/",
        capture_output=True,
        text=True,
    )
    assert p2.returncode == 0, p2.stderr
    rinfo = json.loads(p2.stdout)
    assert rinfo["restored"] is True and rinfo["pre_restore_backup"]
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT v FROM sample WHERE k='row1'").fetchone()[0] == "alpha"

    # Server lock held -> offline restore refuses and leaves DB untouched
    with sqlite3.connect(db) as con:
        con.execute("UPDATE sample SET v='gamma' WHERE k='row1'")
    lock_fd = __import__("os").open(str(db_dir / ".mendicant.lock"), __import__("os").O_CREAT | __import__("os").O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        p3 = subprocess.run(
            [sys.executable, str(SCRIPT), "restore", "--db", str(db), "--archive", str(archive)],
            cwd="/",
            capture_output=True,
            text=True,
        )
        assert p3.returncode == 1, p3.stdout
        assert "locked" in p3.stderr
        with sqlite3.connect(db) as con:
            assert con.execute("SELECT v FROM sample WHERE k='row1'").fetchone()[0] == "gamma"
    finally:
        __import__("os").close(lock_fd)


@pytest.mark.asyncio
async def test_task_sandbox_ensure_and_stop_routes(tmp_path):
    async with authed_asgi_context(tmp_path / "srv") as (app, client, url, _pw):
        h = csrf_header(client)
        async def _mk(session):
            session.add(Engagement(id="tSBX0001", name="sbxtask", status="draft"))
        await run_write_tx(app.state.session_factory, _mk)

        class FakeOrch:
            enabled = True

            def __init__(self):
                self.stopped = []
                self.sandbox_info = {}

            async def ensure_task_sandbox(self, tid):
                info = {"state": "running", "container_id_short": "abc123def456", "network_mode": "proxy_only"}
                self.sandbox_info[tid] = dict(info)
                return info

            def info_for(self, tid):
                return self.sandbox_info.get(tid)

            async def stop_task_sandbox(self, tid):
                self.stopped.append(tid)
                return True

        fo = FakeOrch()
        app.state.sandbox_orchestrator = fo
        r = await client.post("/api/tasks/tSBX0001/sandbox/ensure", json={}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["container_id_short"] == "abc123def456"
        s = await client.get("/api/tasks/tSBX0001")
        assert s.status_code == 200 and s.json()["sandbox"]["state"] == "running"

        rs = await client.post("/api/tasks/tSBX0001/sandbox/stop", json={}, headers=h)
        assert rs.status_code == 200 and rs.json()["stopped"] is True
        assert fo.stopped == ["tSBX0001"]

        missing = await client.post("/api/tasks/nosuchtask99/sandbox/ensure", json={}, headers=h)
        assert missing.status_code == 404
