"""Phase 7.1 evidence-integrity acceptance tests (FR-7.07 to FR-7.12, FR-7.18)."""

from __future__ import annotations

import pytest

from mendicant.agents.evidence import (
    EvidenceError,
    ProvenanceError,
    UnsupportedClaimError,
    WrongEngagementError,
    content_digest,
    open_engagement,
    propose_finding,
    record_evidence,
    retract_finding,
    verify_finding,
    EngagementRepository,
)
from mendicant.db.models import Evidence


@pytest.mark.asyncio
async def test_proposed_finding_lands_as_candidate_with_digest_provenance(session_factory):
    async with session_factory() as session:
        eng = await open_engagement(session, name="ev-prov-1")
        finding = await propose_finding(
            session, engagement_id=eng.id, title="Open port 8443", severity="medium"
        )
        assert finding.status == "candidate"
        assert finding.verified_by is None

        ev = await record_evidence(
            session,
            engagement_id=eng.id,
            tool_name="nmap_fixture",
            content=b"PORT 8443 open",
            source="fixture://scan/1",
            finding_id=finding.id,
        )
        assert ev.sha256 == content_digest(b"PORT 8443 open")
        assert ev.source == "fixture://scan/1"
        assert ev.acquired_at is not None
        assert len(content_digest("abc")) == 64
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["empty_refs", "unknown_evidence", "model_method"],
)
async def test_unsupported_claims_cannot_be_verified(session_factory, case):
    async with session_factory() as session:
        eng = await open_engagement(session, name=f"ev-unsupported-{case}")
        finding = await propose_finding(session, engagement_id=eng.id, title="Claim")
        if case == "empty_refs":
            ids, method = [], "human"
            expected = UnsupportedClaimError
        elif case == "unknown_evidence":
            ids, method = ["00000000-0000-0000-0000-000000000000"], "human"
            expected = UnsupportedClaimError
        else:
            ev = await record_evidence(
                session, engagement_id=eng.id, tool_name="t", content="x", source="s"
            )
            ids, method = [ev.id], "model_assertion"
            expected = EvidenceError

        with pytest.raises(expected):
            await verify_finding(
                session,
                finding_id=finding.id,
                reviewer="reviewer-1",
                method=method,
                evidence_ids=ids,
            )
        assert finding.status == "candidate"


@pytest.mark.asyncio
async def test_missing_provenance_and_cross_engagement_evidence_refused(session_factory):
    async with session_factory() as session:
        eng_a = await open_engagement(session, name="eng-a")
        eng_b = await open_engagement(session, name="eng-b")
        f_a = await propose_finding(session, engagement_id=eng_a.id, title="A finding")

        bare = Evidence(
            engagement_id=eng_a.id,
            tool_name="manual",
            retention="standard",
            content_preview="manual row without provenance",
        )
        session.add(bare)
        await session.flush()
        with pytest.raises(ProvenanceError):
            await verify_finding(
                session,
                finding_id=f_a.id,
                reviewer="reviewer",
                method="human",
                evidence_ids=[bare.id],
            )

        ev_b = await record_evidence(
            session, engagement_id=eng_b.id, tool_name="tool", content="b", source="src-b"
        )
        with pytest.raises(WrongEngagementError):
            await verify_finding(
                session,
                finding_id=f_a.id,
                reviewer="reviewer",
                method="deterministic",
                evidence_ids=[ev_b.id],
            )
        assert f_a.status == "candidate"


@pytest.mark.asyncio
async def test_claim_digest_binding_and_double_verify_refused(session_factory):
    from mendicant.agents.evidence import claim_digest

    async with session_factory() as session:
        eng = await open_engagement(session, name="claim-bind")
        f = await propose_finding(session, engagement_id=eng.id, title="Original title", severity="low")
        ev = await record_evidence(
            session, engagement_id=eng.id, tool_name="t", content="proof", source="fixture"
        )
        stale_digest = claim_digest(f)
        f.title = "Edited after review started"

        with pytest.raises(ProvenanceError):
            await verify_finding(
                session,
                finding_id=f.id,
                reviewer="alice",
                method="human",
                evidence_ids=[ev.id],
                expected_claim_sha256=stale_digest,
            )

        rec = await verify_finding(
            session,
            finding_id=f.id,
            reviewer="human:alice",
            method="human",
            evidence_ids=[ev.id],
            expected_claim_sha256=claim_digest(f),
        )
        assert f.status == "verified"
        assert f.verified_by == "human:alice"
        assert f.verification_id == rec.id
        assert rec.claim_sha256 == claim_digest(f)
        assert rec.evidence_ids == [ev.id]

        with pytest.raises(EvidenceError):
            await verify_finding(
                session,
                finding_id=f.id,
                reviewer="human:bob",
                method="human",
                evidence_ids=[ev.id],
            )


@pytest.mark.asyncio
async def test_retraction_lineage_and_successor_scope(session_factory):
    async with session_factory() as session:
        eng_a = await open_engagement(session, name="ret-a")
        eng_b = await open_engagement(session, name="ret-b")
        f = await propose_finding(session, engagement_id=eng_a.id, title="To retract")
        other = await propose_finding(session, engagement_id=eng_b.id, title="Wrong eng successor")
        ev = await record_evidence(session, engagement_id=eng_a.id, tool_name="t", content="p", source="s")

        with pytest.raises(WrongEngagementError):
            await retract_finding(
                session, finding_id=f.id, author="alice", reason="bad", superseded_by=other.id
            )

        retracted = await retract_finding(session, finding_id=f.id, author="alice", reason="false positive")
        assert retracted.status == "retracted"
        assert retracted.retracted_by == "alice"
        assert retracted.retraction_reason == "false positive"
        assert retracted.retracted_at is not None
        again = await retract_finding(session=session, finding_id=f.id, author="bob", reason="again")
        assert again.retracted_by == "alice" and again.retraction_reason == "false positive"

        with pytest.raises(EvidenceError):
            await verify_finding(
                session,
                finding_id=f.id,
                reviewer="bob",
                method="human",
                evidence_ids=[ev.id],
            )


@pytest.mark.asyncio
async def test_repository_isolation_redacted_export_and_ephemeral_purge(session_factory):
    async with session_factory() as session:
        eng_a = await open_engagement(session, name="iso-a")
        eng_b = await open_engagement(session, name="iso-b")
        fa = await propose_finding(session, engagement_id=eng_a.id, title="A only", severity="high")
        fb = await propose_finding(session, engagement_id=eng_b.id, title="B secret", severity="low")
        await record_evidence(
            session,
            engagement_id=eng_a.id,
            tool_name="t",
            content="api_key=sk-testABCDEFGHIJKLMNOP1234 output",
            source="fixture",
            finding_id=fa.id,
            retention="ephemeral",
        )
        await record_evidence(
            session,
            engagement_id=eng_a.id,
            tool_name="t",
            content="keep me",
            source="fixture",
            finding_id=fa.id,
            retention="standard",
        )
        await record_evidence(
            session, engagement_id=eng_b.id, tool_name="t", content="b-row", source="src", finding_id=fb.id
        )
        await session.commit()

        repo_a = EngagementRepository(session, eng_a.id)
        with pytest.raises(WrongEngagementError):
            await repo_a.evidence(finding_id=fb.id)
        with pytest.raises(WrongEngagementError):
            await repo_a._check_finding(fb.id)

        bundle = await repo_a.export_bundle()
        assert bundle["engagement_id"] == eng_a.id
        assert {row["title"] for row in bundle["findings"]} == {"A only"}
        serialized = repr(bundle)
        assert "b-row" not in serialized
        assert "sk-testABCDEFGHIJKLMNOP1234" not in serialized
        assert "<redacted>" in serialized

        removed = await repo_a.purge_ephemeral_evidence()
        assert removed == 1
        remaining = await repo_a.evidence()
        assert len(remaining) == 1
        assert remaining[0].retention == "standard"
        assert await EngagementRepository(session, eng_b.id).evidence()
