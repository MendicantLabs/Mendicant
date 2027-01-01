"""Shared atomic task scope replacement and approval invalidation logic."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import Engagement, ToolApproval
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event
from mendicant.security.redaction import redact_data


def validate_scope_payload(scope_dict: dict | None) -> EngagementScope:
    if scope_dict is not None and not isinstance(scope_dict, dict):
        raise APIError(400, "invalid_scope", "scope must be a JSON object")
    try:
        sc = EngagementScope.from_dict(scope_dict or {})
    except (ValueError, TypeError) as exc:
        raise APIError(400, "invalid_scope", str(exc)[:400]) from exc
    if sc.starts_at is not None and sc.ends_at is not None and sc.ends_at <= sc.starts_at:
        raise APIError(400, "invalid_scope_window", "ends_at must be after starts_at")
    return sc


def validate_expected_state_version(value: Any) -> int | None:
    """Reject bools, floats, strings, and other non-integer state versions."""
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise APIError(
            400, "invalid_precondition", "expected_state_version must be an integer"
        )
    return value


async def apply_scope_change_in_session(
    session: AsyncSession,
    *,
    engagement_id: str,
    new_scope_dict: dict,
    expected_state_version: int | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """Apply scope change inside an already-open write transaction (no commit here)."""
    expected_state_version = validate_expected_state_version(expected_state_version)
    sc = validate_scope_payload(new_scope_dict)
    normalized = sc.to_dict()

    # No-op UPDATE as first statement acquires SQLite writer lock immediately so
    # subsequent SELECT sees serialized state without read->write upgrade races.
    await session.execute(
        update(Engagement).where(Engagement.id == engagement_id).values(heartbeat_at=Engagement.heartbeat_at)
    )
    row = await session.get(Engagement, engagement_id)
    if row is None:
        raise APIError(404, "task_not_found", "Task not found")
    current_sv = int(row.state_version or 0)
    if expected_state_version is not None and expected_state_version != current_sv:
        raise APIError(
            409,
            "state_version_conflict",
            "Task state changed since request was prepared",
            {
                "current_state_version": current_sv,
                "state_version": current_sv,
                "current_status": row.status,
            },
        )

    old_scope = dict(row.scope_json or {})
    new_rev = int(row.policy_revision or 1) + 1
    new_sv = current_sv + 1
    now = datetime.now(timezone.utc)

    await session.execute(
        update(Engagement)
        .where(Engagement.id == engagement_id)
        .values(scope_json=normalized, policy_revision=new_rev, state_version=new_sv, updated_at=now)
    )
    invalidated_ids = list(
        (
            await session.execute(
                update(ToolApproval)
                .where(
                    ToolApproval.engagement_id == engagement_id,
                    ToolApproval.status == "pending",
                    (ToolApproval.policy_revision.is_(None)) | (ToolApproval.policy_revision < new_rev),
                )
                .values(status="rejected", decided_at=now, decided_by=actor, decided_via="policy")
                .returning(ToolApproval.id)
            )
        ).scalars()
    )
    for ap_id in invalidated_ids:
        await record_event(
            session,
            "approval.decided",
            engagement_id=engagement_id,
            actor=actor,
            payload={
                "approval_id": ap_id,
                "decision": "rejected",
                "decided_by": actor,
                "reason": "policy_revision_changed",
                "policy_revision": new_rev,
            },
        )
    await record_event(
        session,
        "task.scope_updated",
        engagement_id=engagement_id,
        actor=actor,
        payload={
            "task_id": engagement_id,
            "policy_revision": new_rev,
            "invalidated_approvals": len(invalidated_ids),
            "state_version": new_sv,
        },
    )
    await write_audit(
        session,
        action="task.scope_updated",
        actor=actor,
        target_type="engagement",
        target_id=engagement_id,
        diff=redact_data({"before": old_scope, "after": normalized, "policy_revision": new_rev}),
    )
    return {
        "applied": True,
        "policy_revision": new_rev,
        "invalidated_approvals": len(invalidated_ids),
        "state_version": new_sv,
        "invalidated_ids": invalidated_ids,
    }


async def apply_task_scope_change(
    session_factory: Any,
    engagement_id: str,
    scope_dict: dict,
    *,
    policy_center: Any | None = None,
    expected_state_version: int | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """Commit scope change atomically and update live in-memory policy after commit."""
    expected_state_version = validate_expected_state_version(expected_state_version)
    validate_scope_payload(scope_dict)

    async def _tx(session: AsyncSession) -> dict[str, Any]:
        return await apply_scope_change_in_session(
            session,
            engagement_id=engagement_id,
            new_scope_dict=scope_dict,
            expected_state_version=expected_state_version,
            actor=actor,
        )

    result = await run_write_tx(session_factory, _tx)
    if policy_center is not None:
        new_sc = validate_scope_payload(scope_dict)
        policy_center.apply_revision(new_sc, result["policy_revision"])
    return {
        "applied": True,
        "policy_revision": result["policy_revision"],
        "invalidated_approvals": result["invalidated_approvals"],
        "state_version": result["state_version"],
    }


__all__ = [
    "validate_scope_payload",
    "validate_expected_state_version",
    "apply_scope_change_in_session",
    "apply_task_scope_change",
]
