"""F-05 regression tests: session-scoped, expiring trusted approval rules.

Covers the pieces the gate-level tests in test_policy_gate_remediation.py do
not: the 0011_session_trusted_rules migration (fresh + 0010 upgrade path with
row backfill, unique-index scoping), the ApprovalService approve() wiring
(session_id persistence, real command prefix, rtool binding, TTL backstop),
and PolicyGate._load_trusted_rules / evaluate() session separation.

On the unpatched baseline the exploit assertions FAIL (RED): the migration
does not exist, approve() stores engagement-wide rules with binary-only
prefixes, and evaluate() applies every rule to every session.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from alembic import command

from mendicant.agents.scope import EngagementScope
from mendicant.db.base import make_engine
from mendicant.db.migrate import alembic_config, async_upgrade_database, upgrade_database
from mendicant.db.models import Engagement, TrustedRule
from mendicant.tools.approvals import ApprovalService, _SESSION_RULE_TTL
from mendicant.tools.policy_gate import PolicyContext, PolicyGate, _rules_for_context

SCOPE = EngagementScope.from_dict(
    {"allowed_networks": ["10.10.0.0/16"], "allowed_domains": ["lab.local"]}
)


def _ctx(session_id: str | None = None, always_ask=None) -> PolicyContext:
    return PolicyContext(
        engagement_id="e1",
        scope=SCOPE,
        mode="guided",
        always_ask_categories=always_ask or [],
        revision=1,
        session_id=session_id,
    )


# ---------------------------------------------------------- migration (sync)
def test_f05_migration_fresh_upgrade_reaches_0011(tmp_path):
    """Fresh DB upgrades to head at 0011 with session_id/expires_at columns."""
    url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"
    upgrade_database(url)
    conn = sqlite3.connect(tmp_path / "t.db")
    try:
        ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert ver == "0011_session_trusted_rules"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(trusted_rules)")}
        assert "session_id" in cols
        assert "expires_at" in cols
        idx_cols = {r[2] for r in conn.execute("PRAGMA index_info(uq_trusted_rules_scope_rule)")}
        assert idx_cols == {"engagement_id", "session_id", "rule_type", "rule_value"}
    finally:
        conn.close()


def _insert_legacy_rule(conn, rule_id: str) -> None:
    """Insert a trusted_rules row using ONLY the 0010-era columns (no
    session_id / expires_at), so the 0011 upgrade must backfill them."""
    conn.execute(
        "INSERT INTO trusted_rules (id, engagement_id, tool_name, rule_type, rule_value,"
        " created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (rule_id, "e1", "bash", "command_prefix", "nmap -sV", "operator",
         "2026-01-01 00:00:00"),
    )


def test_f05_upgrade_from_0010_backfills_legacy_rules(tmp_path):
    """0010 -> head: existing rows survive with session_id='' and no expiry."""
    db = tmp_path / "t.db"
    url = f"sqlite+aiosqlite:///{db}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0010_execution_readiness")
    conn = sqlite3.connect(db)
    # A real engagement row so the post-upgrade foreign_key_check passes.
    conn.execute(
        "INSERT INTO engagements (id, name, status, retention_policy) VALUES ('e1', 'legacy', 'draft', '{}')"
    )
    _insert_legacy_rule(conn, "r-legacy")
    conn.commit()
    conn.close()
    upgrade_database(url)  # -> head
    conn = sqlite3.connect(db)
    try:
        ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert ver == "0011_session_trusted_rules"
        row = conn.execute(
            "SELECT session_id, expires_at, rule_value FROM trusted_rules WHERE id='r-legacy'"
        ).fetchone()
        assert row == ("", None, "nmap -sV")
    finally:
        conn.close()


def test_f05_unique_index_scopes_rules_by_session(tmp_path):
    """Same (engagement, rule_type, rule_value) may exist per session, not twice."""
    url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"
    upgrade_database(url)
    conn = sqlite3.connect(tmp_path / "t.db")
    try:

        def ins(sid: str) -> None:
            conn.execute(
                "INSERT INTO trusted_rules (id, engagement_id, session_id, rule_type,"
                " rule_value, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), "e1", sid, "tool", "bash", "operator",
                 "2026-01-01 00:00:00"),
            )

        ins("sess-A")
        ins("sess-B")  # distinct sessions: allowed
        ins("")  # engagement-wide legacy: allowed alongside
        with pytest.raises(sqlite3.IntegrityError):
            ins("sess-A")  # duplicate within one session: rejected
    finally:
        conn.close()


# ----------------------------------------------------- gate level (dict rules)
def test_f05_rules_for_context_filters_session_and_expiry():
    """_rules_for_context drops other-session rules and expired rules."""
    now = datetime.now(timezone.utc)
    rules = [
        {"rule_type": "tool", "rule_value": "nmap", "session_id": ""},
        {"rule_type": "tool", "rule_value": "curl", "session_id": "sess-A"},
        {"rule_type": "tool", "rule_value": "wget", "session_id": "sess-A",
         "expires_at": now - timedelta(minutes=1)},
        {"rule_type": "tool", "rule_value": "sqlmap", "session_id": "sess-A",
         "expires_at": now + timedelta(hours=1)},
    ]
    kept_a = [r["rule_value"] for r in _rules_for_context(rules, "sess-A")]
    assert kept_a == ["nmap", "curl", "sqlmap"]
    kept_b = [r["rule_value"] for r in _rules_for_context(rules, "sess-B")]
    assert kept_b == ["nmap"]
    kept_none = [r["rule_value"] for r in _rules_for_context(rules, None)]
    assert kept_none == ["nmap"]


@pytest.mark.asyncio
async def test_f05_session_rule_does_not_leak_across_sessions():
    """A prefix rule granted in session A must not auto-approve session B."""
    pg = PolicyGate(None)
    rule = {"rule_type": "command_prefix", "rule_value": "nmap -sV",
            "tool_name": "bash", "session_id": "sess-A"}

    d_own = await pg.evaluate(
        tool_name="bash", args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon", category="shell",
        context=_ctx(session_id="sess-A", always_ask=["active_recon"]),
        trusted_rules=[rule],
    )
    assert d_own.allowed
    assert not d_own.requires_approval

    d_other = await pg.evaluate(
        tool_name="bash", args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon", category="shell",
        context=_ctx(session_id="sess-B", always_ask=["active_recon"]),
        trusted_rules=[rule],
    )
    assert not d_other.allowed or d_other.requires_approval

    # No session context: fail closed (engagement-wide rules only).
    d_nosess = await pg.evaluate(
        tool_name="bash", args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon", category="shell",
        context=_ctx(session_id=None, always_ask=["active_recon"]),
        trusted_rules=[rule],
    )
    assert not d_nosess.allowed or d_nosess.requires_approval


@pytest.mark.asyncio
async def test_f05_expired_rule_is_ignored():
    """An expired trusted rule never waives approval, even in its own session."""
    pg = PolicyGate(None)
    rule = {"rule_type": "command_prefix", "rule_value": "nmap -sV",
            "tool_name": "bash", "session_id": "sess-A",
            "expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    d = await pg.evaluate(
        tool_name="bash", args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon", category="shell",
        context=_ctx(session_id="sess-A", always_ask=["active_recon"]),
        trusted_rules=[rule],
    )
    assert not d.allowed or d.requires_approval


@pytest.mark.asyncio
async def test_f05_engagement_wide_rule_still_applies_in_sessions():
    """Control: legacy rules (no session_id) keep working inside any session."""
    pg = PolicyGate(None)
    rule = {"rule_type": "command_prefix", "rule_value": "nmap -sV", "tool_name": "bash"}
    d = await pg.evaluate(
        tool_name="bash", args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon", category="shell",
        context=_ctx(session_id="sess-Z", always_ask=["active_recon"]),
        trusted_rules=[rule],
    )
    assert d.allowed
    assert not d.requires_approval


# ------------------------------------------------------- service level (async)
@pytest.mark.asyncio
async def test_f05_approve_persists_session_scoped_rule_with_ttl(tmp_path):
    """approve(session_command_prefix) stores session_id, real prefix, rtool, TTL."""
    url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"
    await async_upgrade_database(url)
    engine = make_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            s.add(Engagement(id="e-sess", name="session-scope test"))
            await s.commit()

        svc = ApprovalService(factory)
        row = await svc.request_approval(
            engagement_id="e-sess",
            intent_id=None,
            tool_name="bash",
            args={"command": "curl http://10.10.0.5/ok"},
            session_id="sess-A",
        )
        await svc.approve(row.id, trust_scope="session_command_prefix", decided_by="operator")

        async with factory() as s:
            rules = list((await s.execute(select(TrustedRule))).scalars().all())
        assert len(rules) == 1
        r = rules[0]
        assert r.session_id == "sess-A"
        # F-05: the real command prefix is stored, not just the binary name.
        assert r.rule_value == "curl http://10.10.0.5/ok"
        # F-05: the rule is bound to the tool that requested it.
        assert r.tool_name == "bash"
        # F-05: bounded TTL backstop on session rules (SQLite stores naive
        # UTC datetimes; normalize before comparing).
        assert r.expires_at is not None
        exp = r.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        assert exp <= datetime.now(timezone.utc) + _SESSION_RULE_TTL + timedelta(seconds=30)

        pg = PolicyGate(factory)
        in_session = await pg._load_trusted_rules("e-sess", None, session_id="sess-A")
        assert len(in_session) == 1
        other_session = await pg._load_trusted_rules("e-sess", None, session_id="sess-B")
        assert len(other_session) == 0
        no_session = await pg._load_trusted_rules("e-sess", None, session_id=None)
        assert len(no_session) == 0

        # Expired rules stop applying.
        async with factory() as s:
            await s.execute(
                update(TrustedRule)
                .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
            )
            await s.commit()
        assert len(await pg._load_trusted_rules("e-sess", None, session_id="sess-A")) == 0
    finally:
        await engine.dispose()