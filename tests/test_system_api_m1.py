"""M1 tests for system settings, proxy secrets, version, backups, metrics, dashboard."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import AppSetting, AssetNode, Engagement, Fact, Finding, LLMUsageEvent, ToolExecution
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.crypto import decrypt_value, unpack_secret
from mendicant.security.redaction import clear_registered_secrets, register_secret_value

from tests.m1_auth_helpers import authed_asgi_context, csrf_header, url_to_db_file


@pytest.fixture(autouse=True)
def _clean_secret_registry():
    clear_registered_secrets()
    yield
    clear_registered_secrets()


@pytest.mark.asyncio
async def test_system_settings_validation_storage_and_audit_filters(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        initial = await client.get("/api/settings/system")
        assert initial.status_code == 200
        body = initial.json()
        for key in (
            "theme",
            "max_running_tasks",
            "log_level",
            "block_unreviewed_skills",
            "budget_defaults",
            "report_defaults",
            "planner_fallback_tick_s",
            "planner_debounce_s",
        ):
            assert key in body

        assert body["max_running_tasks"] == 1
        patch = {
            "theme": "light",
            "log_level": "WARNING",
            "block_unreviewed_skills": True,
            "budget_defaults": {"tokens": 500000},
            "report_defaults": {"format": "html"},
            "planner_fallback_tick_s": 45,
            "planner_debounce_s": 3,
        }
        put = await client.put("/api/settings/system", json=patch, headers=csrf_header(client))
        assert put.status_code == 200 and put.json()["theme"] == "light" and put.json()["max_running_tasks"] == 1
        put_one = await client.put("/api/settings/system", json={"max_running_tasks": 1}, headers=csrf_header(client))
        assert put_one.status_code == 200 and put_one.json()["max_running_tasks"] == 1
        after = (await client.get("/api/settings/system")).json()
        assert after == put.json()

        # Stored in app_settings as {"v": value} per key.
        engine = make_engine(url)
        sf = make_session_factory(engine)
        try:
            rows = await run_read_tx(
                sf,
                lambda s: _setting_rows(s, ["theme", "max_running_tasks", "budget_defaults"]),
            )
            row_map = {r.key: r.value_json for r in rows}
            assert row_map["theme"] == {"v": "light"}
            assert row_map.get("max_running_tasks", {"v": 1}) == {"v": 1}
            assert row_map["budget_defaults"] == {"v": {"tokens": 500000}}
        finally:
            await engine.dispose()

        # Every invalid type/range rejected with 400 and leaves settings unchanged.
        bad_payloads = [
            {"theme": "neon"},
            {"global_concurrency": 8},
            {"local_only_llm": True},
            {"max_running_tasks": 2},
            {"max_running_tasks": 21},
            {"max_running_tasks": 0},
            {"max_running_tasks": True},
            {"log_level": "TRACE"},
            {"block_unreviewed_skills": 1},
            {"budget_defaults": [1, 2]},
            {"report_defaults": "x"},
            {"planner_fallback_tick_s": 0},
            {"planner_fallback_tick_s": 301},
            {"planner_debounce_s": 0},
            {"planner_debounce_s": 11},
            {"unknown_key": 1},
        ]
        for bad in bad_payloads:
            resp = await client.put("/api/settings/system", json=bad, headers=csrf_header(client))
            assert resp.status_code == 400, f"{bad} -> {resp.status_code} {resp.text}"
        assert (await client.get("/api/settings/system")).json()["theme"] == "light"

        # Audit rows written and filtered via /api/system/audit-log.
        audit = await client.get("/api/system/audit-log", params={"action": "settings.system_updated", "limit": 10, "offset": 0})
        assert audit.status_code == 200
        data = audit.json()
        assert data["total"] >= 1 and data["items"][0]["action"] == "settings.system_updated"
        assert any(item["diff"].get("after", {}).get("theme") == "light" for item in data["items"])
        # Legacy rows stored with higher values still serialize as effective limit 1.
        engine2 = make_engine(url)
        sf2 = make_session_factory(engine2)
        try:
            async def _legacy_max(s):
                r = await s.get(AppSetting, "max_running_tasks")
                if r is not None:
                    r.value_json = {"v": 4}
                else:
                    s.add(AppSetting(key="max_running_tasks", value_json={"v": 4}, is_secret=False))
            await run_write_tx(sf2, _legacy_max)
        finally:
            await engine2.dispose()
        assert (await client.get("/api/settings/system")).json()["max_running_tasks"] == 1
        setup_audit = await client.get("/api/system/audit-log", params={"action": "setup.completed"})
        assert setup_audit.json()["total"] == 1
        by_target = await client.get("/api/system/audit-log", params={"target_id": "1"})
        assert by_target.status_code == 200 and by_target.json()["total"] >= 1


async def _setting_rows(session, keys):
    rows = await session.execute(select(AppSetting).where(AppSetting.key.in_(keys)))
    return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_proxy_settings_password_encrypted_and_ssrf_validated(tmp_path):
    password_plain = "SuperSecretProxyPass99"
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        proxy_put = await client.put(
            "/api/settings/proxy",
            json={
                "proxy_enabled": True,
                "proxy_auto_bind": False,
                "capture_binary_bodies": False,
                "max_traffic_body_bytes": 2_097_152,
                "proxy_outbound": f"http://proxyuser:{password_plain}@127.0.0.1:18080",
            },
            headers=csrf_header(client),
        )
        assert proxy_put.status_code == 200, proxy_put.text
        body = proxy_put.json()
        assert body["proxy_enabled"] is True and body["capture_binary_bodies"] is False
        assert body["proxy_runtime"] == "not_started (M2)"
        assert password_plain not in json.dumps(body)
        assert "***" in body["proxy_outbound"]

        # Ciphertext packed in app_settings under is_secret=True and decrypts with contract AAD.
        engine = make_engine(url)
        sf = make_session_factory(engine)
        try:
            rows = await run_read_tx(sf, lambda s: _setting_rows(s, ["proxy_outbound", "proxy_outbound_secret"]))
            rmap = {r.key: r for r in rows}
            secret_row = rmap["proxy_outbound_secret"]
            assert secret_row.is_secret is True
            packed = secret_row.value_json["v"]
            assert password_plain not in packed and packed.startswith("v1:")
            ct_b64, nonce_b64 = unpack_secret(packed)
            assert decrypt_value(ct_b64, nonce_b64, aad="app_settings:proxy_outbound") == password_plain
            assert password_plain not in rmap["proxy_outbound"].value_json["v"]
        finally:
            await engine.dispose()

        for bad_url in ("file:///etc/passwd", "http://169.254.169.254:80/latest", "not-a-url"):
            r = await client.put("/api/settings/proxy", json={"proxy_outbound": bad_url}, headers=csrf_header(client))
            assert r.status_code == 400, f"{bad_url} -> {r.status_code}"


@pytest.mark.asyncio
async def test_system_version_metrics_logs_and_about(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        ver = await client.get("/api/system/version")
        assert ver.status_code == 200, ver.text
        vbody = ver.json()
        assert vbody["alembic_current"] == vbody["alembic_head"] == "0010_execution_readiness"
        assert vbody["db_engine"] == "sqlite"
        assert vbody["sqlite_version"] and vbody["python_version"] and vbody["app_version"]
        assert isinstance(vbody["encryption_key_fingerprint"], str) and vbody["encryption_key_fingerprint"]

        metrics = await client.get("/api/metrics")
        assert metrics.status_code == 200
        mbody = metrics.json()
        for key in ("tx_stats", "db_size_bytes", "wal_size_bytes", "active_leases", "running_tasks", "broker_generation"):
            assert key in mbody
        assert mbody["db_size_bytes"] > 0

        logs_dir = Path(url_to_db_file(url).parent / "logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        secret_val = "my-custom-api-secret-99887766"
        register_secret_value(secret_val)
        (logs_dir / "app.log").write_text(
            f"INFO normal startup line\nWARNING leaked token {secret_val} here\nERROR unrelated error\n",
            encoding="utf-8",
        )
        logs = await client.get("/api/system/logs", params={"lines": 50, "q": "leaked"})
        assert logs.status_code == 200
        assert len(logs.json()["items"]) == 1
        assert secret_val not in logs.json()["items"][0]

        about = await client.get("/api/meta/about")
        assert about.status_code == 200 and about.json()["license"] == "AGPL-3.0-only" and about.json()["name"] == "Mendicant"


@pytest.mark.asyncio
async def test_dashboard_summary_counts_series_and_range_validation(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        engine = make_engine(url)
        sf = make_session_factory(engine)

        async def _seed(session):
            e1 = Engagement(name="running-eng", status="running")
            e2 = Engagement(name="paused-eng", status="paused")
            session.add_all([e1, e2])
            await session.flush()
            session.add_all(
                [
                    AssetNode(node_type="domain", value="in.example.com", in_scope=True),
                    AssetNode(node_type="domain", value="out.example.com", in_scope=False),
                    Finding(title="crit verified", severity="critical", status="verified", engagement_id=e1.id),
                    Finding(title="high verified", severity="high", status="verified", engagement_id=e1.id),
                    Finding(title="candidate finding", severity="medium", status="candidate", engagement_id=e1.id),
                    ToolExecution(tool_name="nmap", args={}, duration_ms=10.0),
                    ToolExecution(tool_name="curl", args={}, duration_ms=5.0),
                    LLMUsageEvent(profile_id="p1", input_tokens=1000, output_tokens=200, cache_read_tokens=200, cost_usd=None),
                ]
            )
            await session.flush()

        await run_write_tx(sf, _seed)
        first = (await client.get("/api/dashboard/summary", params={"range": "7d"})).json()
        assert first["active_tasks"]["running"] >= 1 and first["active_tasks"]["paused"] >= 1
        assert first["confirmed_findings"]["total"] == 2 and first["confirmed_findings"]["critical"] == 1
        assert first["confirmed_findings"]["pending"] == 1
        assert first["asset_nodes"] == {"total": 2, "in_scope": 1}
        assert first["tool_executions"]["total"] == 2 and first["tool_executions"]["last_24h"] == 2
        assert first["token_usage"]["input_tokens"] == 1000
        assert first["token_usage"]["cost_usd"] is None  # unpriced rows -> None, never 0
        assert len(first["token_series"]) == 7
        assert len(first["top_findings"]) == 2  # only verified findings
        assert isinstance(first["recent_activity"], list)

        # Add priced row -> cost_usd sums priced values.
        async def _add_priced(session):
            session.add(LLMUsageEvent(profile_id="p1", input_tokens=50, output_tokens=10, cost_usd=0.75))
        await run_write_tx(sf, _add_priced)
        priced = (await client.get("/api/dashboard/summary", params={"range": "30d"})).json()
        assert priced["token_usage"]["cost_usd"] == pytest.approx(0.75)
        assert len(priced["token_series"]) == 30
        assert len((await client.get("/api/dashboard/summary", params={"range": "90d"})).json()["token_series"]) == 90
        bad = await client.get("/api/dashboard/summary", params={"range": "14d"})
        assert bad.status_code == 400
        await engine.dispose()


@pytest.mark.asyncio
async def test_online_backup_create_list_download_checksums_and_traversal(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        engine = make_engine(url)
        sf = make_session_factory(engine)

        async def _seed(session):
            e = Engagement(name="backup-target-task", status="running")
            session.add(e)
            await session.flush()
            session.add_all(
                [
                    Fact(engagement_id=e.id, statement="discovered port 443 open"),
                    Finding(title="backup finding", severity="low", status="verified"),
                ]
            )
        await run_write_tx(sf, _seed)

        created = await client.post("/api/system/backup", headers=csrf_header(client))
        assert created.status_code == 200, created.text
        info = created.json()
        fname = info["filename"]
        assert fname.endswith(".zip") and info["size_bytes"] > 0

        db_dir = url_to_db_file(url).parent
        zip_path = db_dir / "backups" / fname
        assert zip_path.is_file()
        # Staging directories cleaned up, pre-existing .db files not listed as zips.
        assert not list((db_dir / "backups").glob(".staging-*"))
        listed = await client.get("/api/backups")
        assert listed.status_code == 200
        assert any(item["filename"] == fname for item in listed.json()["items"])

        downloaded = await client.get(f"/api/backups/{fname}/download")
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"].startswith("application/zip")
        assert "attachment" in downloaded.headers.get("content-disposition", "")
        assert hashlib.sha256(downloaded.content).hexdigest() == info["sha256"]

        with zipfile.ZipFile(io.BytesIO(downloaded.content)) as zf:
            names = set(zf.namelist())
            assert {"mendicant.db", "manifest.json", "SHA256SUMS"} <= names
            db_bytes = zf.read("mendicant.db")
            manifest_bytes = zf.read("manifest.json")
            sums_text = zf.read("SHA256SUMS").decode("utf-8")
            for line in sums_text.strip().splitlines():
                expected_sha, member_name = line.split(None, 1)
                member_bytes = zf.read(member_name.strip())
                assert hashlib.sha256(member_bytes).hexdigest() == expected_sha
            manifest = json.loads(manifest_bytes)
            assert manifest["counts"] == {"tasks": 1, "facts": 1, "findings": 1}
            assert manifest["files"]["mendicant.db"]["sha256"] == hashlib.sha256(db_bytes).hexdigest()

            # Extracted snapshot DB is valid standalone SQLite with committed rows checkpointed.
            extracted = tmp_path / "verify-snapshot.db"
            extracted.write_bytes(db_bytes)
            sconn = sqlite3.connect(str(extracted))
            try:
                assert sconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert sconn.execute("SELECT count(*) FROM engagements").fetchone()[0] == 1
            finally:
                sconn.close()

        # Traversal and malformed filenames rejected before touching disk.
        for bad_name in ("not-a-backup.zip", "mendicant-backup-..-evil.zip", "mendicant-backup-20260101T000000Z-%2F..%2Fevil.zip"):
            r = await client.get(f"/api/backups/{bad_name}/download")
            assert r.status_code in (400, 404), f"{bad_name} -> {r.status_code}"
            if r.status_code == 400:
                assert r.json()["error"]["code"] == "invalid_backup_filename"

        # Audit log rows on create and download.
        logs = await client.get("/api/system/audit-log", params={"limit": 50})
        actions = [item["action"] for item in logs.json()["items"]]
        assert "backup.created" in actions and "backup.downloaded" in actions
        await engine.dispose()
