"""Phase 8 diagnostics, health, redaction and admin surface tests."""

from __future__ import annotations

import json

import pytest

from mendicant.agents.admin import (
    admin_status,
    check_migrations,
    export_diagnostics,
    render_migrations,
    render_status,
    validate_config_file,
)
from mendicant.agents.diagnostics import build_diagnostic_bundle, health_snapshot
from mendicant.agents.redaction import redact, redact_obj, redact_url, scan
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import LLMUsageEvent


def test_redaction_patterns_and_urls():
    secrets_text = (
        "api_key=sk-liveABCDEFGHIJKLMNOP123456 "
        "Authorization: Bearer abcdefghijklmnop123456 "
        "AKIA1234567890ABCDEF "
        "-----BEGIN RSA PRIVATE KEY-----\nsecretbytes\n-----END RSA PRIVATE KEY-----"
    )
    cleaned = redact(secrets_text)
    for needle in ("sk-live", "abcdefghijklmnop", "AKIA1234", "secretbytes"):
        assert needle not in cleaned
    assert "<redacted>" in cleaned
    found = scan(secrets_text)
    for name in ("kv_credential", "bearer_token", "aws_access_key", "private_key_block"):
        assert name in found

    dsn = "postgresql+asyncpg://mendicant:supersecretpw@db.internal:5432/eng"
    safe_dsn = redact_url(dsn)
    assert "supersecretpw" not in safe_dsn
    assert "db.internal:5432/eng" in safe_dsn
    assert redact_url("postgresql://u@localhost/db") == "postgresql://u@localhost/db"

    obj = redact_obj({"password": "hunter2hunter2", "nested": ["token=abcdef123456"]})
    assert obj["password"] == "<redacted>"
    assert "abcdef123456" not in obj["nested"][0]


@pytest.mark.asyncio
async def test_health_snapshot_ok_and_error_states(session_factory, migrated_db_url, tmp_path):
    h = await health_snapshot(session_factory=session_factory, pool=None, mcp=None)
    assert h["database"]["status"] == "ok"
    assert isinstance(h["database"]["latency_ms"], float)
    assert h["mcp"]["status"] == "not_configured"
    assert "status" in h["application"]
    assert "available" in h["host"] or "cpu_percent" in h["host"]

    # Point SQLite at an existing directory path so opening the DB file fails.
    bad_engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}", pool_min_size=1, pool_max_size=1)
    bad_sf = make_session_factory(bad_engine)
    try:
        bad_h = await health_snapshot(session_factory=bad_sf, pool=None, mcp=None)
        assert bad_h["database"]["status"] == "error"
        assert "error" in bad_h["database"]
    finally:
        await bad_engine.dispose()


@pytest.mark.asyncio
async def test_diagnostic_bundle_and_admin_operations(migrated_db_url, session_factory, tmp_path):
    async with session_factory() as session:
        session.add(LLMUsageEvent(profile_id="fixture_local", ok=False, error_class="timeout"))
        await session.commit()

    bundle = await build_diagnostic_bundle(
        session_factory=session_factory,
        build_info={"fixture": True, "note": "token=abcdef123456789"},
    )
    assert bundle["kind"] == "mendicant-diagnostic-bundle"
    assert bundle["error_taxonomy"].get("timeout") == 1
    assert len(bundle["error_history"]) == 1
    assert "abcdef123456789" not in json.dumps(bundle)

    status = await admin_status(migrated_db_url)
    assert status["read_only"] is True
    assert status["health"]["database"]["status"] == "ok"
    assert isinstance(render_status(status), str)

    migrations = await check_migrations(migrated_db_url)
    assert migrations["ok"] is True
    assert migrations["pending"] == []
    assert migrations["heads"] == ["0010_execution_readiness"]
    assert isinstance(render_migrations(migrations), str)

    diag = await export_diagnostics(migrated_db_url)
    assert "health" in diag

    good_cfg = tmp_path / "good.json"
    good_cfg.write_text("{}", encoding="utf-8")
    res = validate_config_file(good_cfg)
    assert res["read_only"] is True
    assert res["ok"] is True

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{not json", encoding="utf-8")
    assert validate_config_file(bad_cfg)["ok"] is False
    assert validate_config_file(tmp_path / "missing.json")["ok"] is False
