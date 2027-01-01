"""Evidence artifact records, verification invariants, and candidate proposals."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select

from mendicant.agents.evidence import UnsupportedClaimError, WrongEngagementError, verify_finding
from mendicant.db.models import ActivityEvent, Engagement, ExplorationEdge, Finding, FindingEvidence
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.evidence.service import (
    create_evidence_record,
    link_evidence_to_finding,
    propose_candidate_finding,
    unlink_evidence_from_finding,
    update_finding,
)


@pytest_asyncio.fixture
async def ids(session_factory):
    async def _tx(s):
        ea = Engagement(name="ev-a")
        eb = Engagement(name="ev-b")
        s.add_all([ea, eb])
        await s.flush()
        return ea.id, eb.id
    return await run_write_tx(session_factory, _tx)


@pytest.mark.asyncio
async def test_evidence_artifact_and_candidate_finding_invariants(session_factory, ids):
    ea, eb = ids

    async def _tx(s):
        ev_a = await create_evidence_record(
            s, tool_name="curl", content="HTTP/1.1 200 OK proof token", engagement_id=ea, source="scan://proof"
        )
        raw = await read_artifact_bytes(s, ev_a.artifact_id)
        assert raw == b"HTTP/1.1 200 OK proof token"
        ev_b = await create_evidence_record(s, tool_name="curl", content="other", engagement_id=eb, source="scan://b")

        f = await propose_candidate_finding(
            s, engagement_id=ea, title="Open debug endpoint", severity="medium",
            evidence_ids=[ev_a.id], description="Debug route exposed",
        )
        return ev_a.id, ev_b.id, f.id

    ev_a, ev_b, fid = await run_write_tx(session_factory, _tx)

    async def _try_cross_link(s):
        await link_evidence_to_finding(s, fid, ev_b)

    with pytest.raises(WrongEngagementError):
        await run_write_tx(session_factory, _try_cross_link)

    async def _verify_cross(s):
        await verify_finding(s, finding_id=fid, reviewer="human:admin", method="human", evidence_ids=[ev_b])

    with pytest.raises(WrongEngagementError):
        await run_write_tx(session_factory, _verify_cross)

    # Verify cleanly, then edit title -> resets verified state and clears verification_id.
    async def _verify(s):
        rec = await verify_finding(s, finding_id=fid, reviewer="human:admin", method="human", evidence_ids=[ev_a])
        return rec.id
    ver_id = await run_write_tx(session_factory, _verify)
    assert ver_id is not None

    async def _edit(s):
        f = await update_finding(s, fid, {"title": "Open debug endpoint (updated title)"})
        assert f.status == "candidate"
        assert f.verified_by is None and f.verified_at is None and f.verification_id is None
        assert f.metadata_json["verification_reset_reason"] == "claim_edited_after_verification"
        return f.status
    assert await run_write_tx(session_factory, _edit) == "candidate"

    # Unsupported claim without evidence refused.
    with pytest.raises(UnsupportedClaimError):
        await run_write_tx(
            session_factory,
            lambda s: verify_finding(s, finding_id=fid, reviewer="human:admin", method="human", evidence_ids=[]),
        )

    async def _check(s):
        f = await s.get(Finding, fid)
        ev_rows = (await s.execute(select(FindingEvidence).where(FindingEvidence.finding_id == fid))).scalars().all()
        unlinked = await unlink_evidence_from_finding(s, fid, ev_a)
        ev_a_row = (await s.execute(select(FindingEvidence).where(FindingEvidence.finding_id == fid))).scalars().all()
        events = (await s.execute(select(ActivityEvent).where(ActivityEvent.kind == "finding.proposed"))).scalars().all()
        return f.status, len(ev_rows), unlinked, len(ev_a_row), len(events)
    st, before_links, unlinked, after_links, proposed_events = await run_write_tx(session_factory, _check)
    assert st == "candidate" and before_links >= 1 and unlinked is True and after_links == before_links - 1
    assert proposed_events == 1


@pytest.mark.asyncio
async def test_candidate_proposal_links_intent_lineage_and_validates(session_factory, ids):
    ea, eb = ids
    from mendicant.db.models import Intent

    async def seed(s):
        ia = Intent(engagement_id=ea, instruction="probe")
        ib = Intent(engagement_id=eb, instruction="other")
        s.add_all([ia, ib])
        await s.flush()
        return ia.id, ib.id
    ia, ib = await run_write_tx(session_factory, seed)

    async def ok(s):
        f = await propose_candidate_finding(s, engagement_id=ea, intent_id=ia, title="Candidate", severity="low")
        return f.id
    fid = await run_write_tx(session_factory, ok)
    async def edges(s):
        return list((await s.execute(select(ExplorationEdge).where(ExplorationEdge.dst_id == fid))).scalars().all())
    er = await run_read_tx(session_factory, edges)
    assert len(er) == 1 and er[0].src_id == ia and er[0].relation == "yields"

    with pytest.raises(WrongEngagementError):
        await run_write_tx(
            session_factory,
            lambda s: propose_candidate_finding(s, engagement_id=ea, intent_id=ib, title="Bad", severity="low"),
        )
    with pytest.raises(ValueError):
        await run_write_tx(
            session_factory,
            lambda s: propose_candidate_finding(s, engagement_id=ea, title="Bad sev", severity="bogus"),
        )
