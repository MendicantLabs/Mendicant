"""Foundation tests for M1 shared crypto, tx, outbox, ssrf, and artifact store."""

from __future__ import annotations


import pytest
from sqlalchemy import select

from mendicant.db.models import ActivityEvent, Engagement
from mendicant.db.tx import enqueue_post_commit, run_read_tx, run_write_tx, tx_stats
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import read_artifact_bytes, save_artifact
from mendicant.security import crypto
from mendicant.security.passwords import hash_password, verify_password
from mendicant.security.redaction import clear_registered_secrets, redact_text, register_secret_value
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url


def test_crypto_roundtrip_aad_and_wrong_key(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "unit-test-master-key-material-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_SECRET_KEY_FILE", str(tmp_path / "k.key"))
    crypto.reset_crypto_cache()
    ct, nonce = crypto.encrypt_value("sk-super-secret-value-1234", aad="profile-1:api_key")
    assert crypto.decrypt_value(ct, nonce, aad="profile-1:api_key") == "sk-super-secret-value-1234"
    with pytest.raises(ValueError):
        crypto.decrypt_value(ct, nonce, aad="profile-2:api_key")
    packed = crypto.pack_secret(ct, nonce)
    c2, n2 = crypto.unpack_secret(packed)
    assert crypto.decrypt_value(c2, n2, aad="profile-1:api_key") == "sk-super-secret-value-1234"


def test_password_argon2id_and_strength():
    h = hash_password("V100S-Strata-Lab-2026!x")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "V100S-Strata-Lab-2026!x") is True
    assert verify_password(h, "wrong-password-value-99") is False
    with pytest.raises(ValueError):
        hash_password("short")


def test_redaction_registered_secret():
    clear_registered_secrets()
    try:
        register_secret_value("local-custom-token-abcdef987654321")
        out = redact_text("Authorization failed for local-custom-token-abcdef987654321")
        assert "abcdef987654321" not in out and "<redacted>" in out
    finally:
        clear_registered_secrets()


def test_ssrf_url_rules():
    assert validate_outbound_url("http://127.0.0.1:8000/v1") == "http://127.0.0.1:8000/v1"
    for bad in ("file:///etc/passwd", "gopher://127.0.0.1/x", "http://169.254.169.254/latest/meta-data", "http://user:pw@127.0.0.1/v1"):
        with pytest.raises(UnsafeURLError):
            validate_outbound_url(bad)


@pytest.mark.asyncio
async def test_run_write_tx_rollback_discards_callbacks_and_outbox(session_factory):
    fired: list[str] = []

    async def boom(session):
        await record_event(session, "test.event", payload={"n": 1})
        enqueue_post_commit(session, lambda: fired.append("ran"))
        raise RuntimeError("force rollback")

    with pytest.raises(RuntimeError):
        await run_write_tx(session_factory, boom)

    def check_fired():
        assert fired == []
    check_fired()

    async def good(session):
        eng = Engagement(name="tx-eng", status="draft")
        session.add(eng)
        await session.flush()
        ev = await record_event(session, "task.status_changed", engagement_id=eng.id, payload={"to_status": "running"})
        enqueue_post_commit(session, lambda: fired.append("committed"))
        return ev.id

    ev_id = await run_write_tx(session_factory, good)
    assert fired == ["committed"]
    assert tx_stats()["write_tx_samples"] >= 1

    async def read_rows(session):
        return (await session.execute(select(ActivityEvent).where(ActivityEvent.id == ev_id))).scalars().all()

    rows = await run_read_tx(session_factory, read_rows)
    assert len(rows) == 1 and rows[0].kind == "task.status_changed"

    # Only committed row survived; rolled back event id was not committed.
    async def max_ids(session):
        rows_all = (await session.execute(select(ActivityEvent.id))).scalars().all()
        return rows_all

    all_ids = await run_read_tx(session_factory, max_ids)
    assert all_ids == [ev_id]


@pytest.mark.asyncio
async def test_artifact_store_db_and_volume_roundtrip(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "artifact-test-key-0123456789")
    small = b"PORT 22/tcp open\n" * 50
    big = b"A" * (1024 * 1024) + b"B" * (700 * 1024)  # incompressible-ish random below
    import os
    random_big = os.urandom(1024 * 1024)  # 1 MiB incompressible raw, zlib > 512KB -> volume
    big = random_big

    async def write_both(session):
        a1 = await save_artifact(session, small, kind="stdout", mime_type="text/plain", artifact_root=tmp_path)
        a2 = await save_artifact(session, big, kind="stdout", mime_type="application/octet-stream", artifact_root=tmp_path)
        return a1.id, a2.id, a1.storage, a2.storage

    a1_id, a2_id, st1, st2 = await run_write_tx(session_factory, write_both)
    assert st1 == "db" and st2 == "volume"
    assert (await run_read_tx(session_factory, lambda s: read_artifact_bytes(s, a1_id, artifact_root=tmp_path))) == small
    assert (await run_read_tx(session_factory, lambda s: read_artifact_bytes(s, a2_id, artifact_root=tmp_path))) == big
