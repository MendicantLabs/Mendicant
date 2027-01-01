"""Durable HITL approval service with atomic SQLite CAS decisions.

First decision wins via UPDATE ... WHERE status='pending' RETURNING executed as
the first statement inside run_write_tx. In-memory futures are wake hints only;
every waiter re-reads the database so cross-process decisions also resolve.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.hitl import ToolRejected
from mendicant.agents.policy import StaleApproval, canonical_digest
from mendicant.api.deps import write_audit
from mendicant.db.models import Engagement, ToolApproval, TrustedRule
from mendicant.db.tx import enqueue_post_commit, run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.security.redaction import redact_text

__all__ = [
    "ApprovalService",
    "AlreadyDecidedError",
    "ToolRejected",
    "StaleApproval",
    "get_approval_service",
    "static_risk_summary",
]

_SERVICE_REGISTRY: dict[tuple[int, float | None], tuple[Any, ApprovalService]] = {}

# F-05: bounded TTL backstop for session-scoped trusted rules. A session rule
# granted via trust_scope="session_*" is only valid for its chat session; this
# caps how long a stale rule row can linger if the session never expires
# cleanly. NULL expires_at (engagement-wide legacy rows) is uncapped.
_SESSION_RULE_TTL = timedelta(hours=12)


class AlreadyDecidedError(Exception):
    def __init__(self, current_status: str) -> None:
        super().__init__(f"approval already decided (current status: {current_status})")
        self.current_status = current_status


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def static_risk_summary(tool_name: str, args: dict | None) -> str:
    args = args or {}
    target = args.get("url") or args.get("target") or args.get("host") or args.get("ip") or args.get("domain")
    cmd = args.get("command") or args.get("cmd")
    if cmd and not target:
        return redact_text(f"Runs shell command with {tool_name}: {str(cmd)[:160]}")
    if target:
        return redact_text(f"Executes {tool_name} against target {str(target)[:160]}")
    return redact_text(f"Executes tool {tool_name} with the supplied arguments")


def _rejected(message: str, tool_name: str = "tool", approval_id: str = "") -> ToolRejected:
    exc = ToolRejected(tool_name, approval_id)
    exc.args = (message,)
    exc.message = message  # type: ignore[attr-defined]
    return exc


def _field_changes(before: dict, after: dict) -> dict[str, Any]:
    keys = sorted(set(before) | set(after))
    changed = []
    added = []
    removed = []
    for key in keys:
        if key not in before:
            added.append(key)
        elif key not in after:
            removed.append(key)
        elif before[key] != after[key]:
            changed.append(key)
    return {"changed": changed, "added": added, "removed": removed}


class ApprovalService:
    def __init__(self, session_factory, *, default_ttl_s: float | None = 900.0) -> None:
        self.session_factory = session_factory
        self.default_ttl_s = default_ttl_s
        self._futures: dict[str, asyncio.Future] = {}

    def _get_future(self, approval_id: str) -> asyncio.Future:
        fut = self._futures.get(approval_id)
        if fut is None or fut.done():
            fut = asyncio.get_running_loop().create_future()
            self._futures[approval_id] = fut
        return fut

    def _wake_local(self, approval_id: str, status: str) -> None:
        fut = self._futures.get(approval_id)
        if fut is None or fut.done():
            return

        def _set() -> None:
            if not fut.done():
                fut.set_result(status)

        try:
            fut.get_loop().call_soon_threadsafe(_set)
        except RuntimeError:
            pass

    async def request_approval(
        self,
        *,
        engagement_id: str | None,
        intent_id: str | None,
        tool_name: str,
        args: dict,
        safety_class: str | None = None,
        policy_revision: int | None = None,
        correlation_id: str | None = None,
        summary_of_risk: str | None = None,
        timeout_s: float | None = None,
        session_id: str | None = None,
    ) -> ToolApproval:
        approval_id = str(uuid.uuid4())
        now = _utcnow()
        ttl = timeout_s if timeout_s is not None else self.default_ttl_s
        expires_at = now + timedelta(seconds=ttl) if ttl is not None else None
        risk_summary = redact_text(summary_of_risk) if summary_of_risk else static_risk_summary(tool_name, args)
        snapshot = dict(args or {})
        # F-05: persist the requesting chat session so approve() can scope
        # session_* trusted rules to it (stored in metadata; the ToolApproval
        # schema is unchanged to avoid API/OpenAPI drift).
        metadata: dict[str, Any] = {"summary_of_risk": risk_summary}
        if session_id:
            metadata["session_id"] = str(session_id)[:36]

        async def _tx(session: AsyncSession) -> ToolApproval:
            rev = policy_revision
            if rev is None and engagement_id:
                rev = (
                    await session.execute(
                        select(Engagement.policy_revision).where(Engagement.id == engagement_id)
                    )
                ).scalar_one_or_none()
            if rev is None:
                rev = 1
            row = ToolApproval(
                id=approval_id,
                engagement_id=engagement_id,
                intent_id=intent_id,
                tool_name=tool_name,
                args=snapshot,
                args_sha256=canonical_digest(snapshot),
                policy_revision=rev,
                correlation_id=correlation_id,
                status="pending",
                metadata_json=metadata,
                safety_class=safety_class,
                expires_at=expires_at,
            )
            session.add(row)
            await session.flush()
            await record_event(
                session,
                "approval.requested",
                engagement_id=engagement_id,
                actor="system",
                correlation_id=correlation_id,
                payload={
                    "approval_id": approval_id,
                    "tool_name": tool_name,
                    "safety_class": safety_class,
                    "intent_id": intent_id,
                    "task_id": engagement_id,
                    "summary_of_risk": risk_summary,
                },
            )
            _ = (row.id, row.status, row.args, row.args_sha256, row.policy_revision, row.metadata_json)
            return row

        row = await run_write_tx(self.session_factory, _tx, correlation_id=correlation_id)
        self._get_future(approval_id)
        return row

    async def approve(
        self,
        approval_id: str,
        *,
        edited_args: dict | None = None,
        decided_by: str = "operator",
        trust_scope: str = "once",
        decided_via: str = "ui",
    ) -> ToolApproval:
        now = _utcnow()

        async def _tx(session: AsyncSession) -> ToolApproval:
            stmt = (
                update(ToolApproval)
                .where(
                    ToolApproval.id == approval_id,
                    ToolApproval.status == "pending",
                    or_(ToolApproval.expires_at.is_(None), ToolApproval.expires_at > now),
                )
                .values(status="approved", decided_at=now, decided_by=decided_by, decided_via=decided_via)
                .returning(
                    ToolApproval.args,
                    ToolApproval.metadata_json,
                    ToolApproval.engagement_id,
                    ToolApproval.tool_name,
                    ToolApproval.intent_id,
                )
            )
            row = (await session.execute(stmt)).first()
            if row is None:
                cur = (
                    await session.execute(
                        select(
                            ToolApproval.status,
                            ToolApproval.expires_at,
                            ToolApproval.engagement_id,
                            ToolApproval.tool_name,
                        ).where(ToolApproval.id == approval_id)
                    )
                ).first()
                current = cur[0] if cur else None
                if cur is not None and current == "pending" and cur[1] is not None:
                    exp_dt = _aware(cur[1])
                    if exp_dt is not None and exp_dt <= now:
                        eres = await session.execute(
                            update(ToolApproval)
                            .where(ToolApproval.id == approval_id, ToolApproval.status == "pending")
                            .values(status="expired", decided_at=now, decided_via="policy", decided_by="policy")
                        )
                        if getattr(eres, "rowcount", 0):
                            await record_event(
                                session,
                                "approval.decided",
                                engagement_id=cur[2],
                                actor=decided_by or "policy",
                                payload={
                                    "approval_id": approval_id,
                                    "decision": "expired",
                                    "tool_name": cur[3],
                                    "task_id": cur[2],
                                },
                            )
                            await write_audit(
                                session,
                                action="approval.expired",
                                actor=decided_by or "operator",
                                target_type="tool_approval",
                                target_id=approval_id,
                                diff={"reason": "ttl_expired_before_decision"},
                            )
                            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "expired"))
                            return None, "expired"
                return None, (current or "missing")

            original_args = dict(row[0] or {})
            original_meta = dict(row[1] or {})
            engagement_id, tool_name, intent_id = row[2], row[3], row[4]
            final_args = dict(edited_args) if edited_args is not None else original_args
            before_sha = canonical_digest(original_args)
            after_sha = canonical_digest(final_args)
            meta = dict(original_meta)
            if edited_args is not None:
                trail = list(meta.get("edit_trail") or []) if isinstance(meta.get("edit_trail"), list) else []
                trail.append(
                    {
                        "before_sha256": before_sha,
                        "after_sha256": after_sha,
                        "edited_keys": sorted(set(original_args) ^ set(final_args) | {k for k in set(original_args) & set(final_args) if original_args[k] != final_args[k]}),
                        "fields": _field_changes(original_args, final_args),
                        "decided_by": decided_by,
                    }
                )
                meta["edit_trail"] = trail
            meta["decided_args_sha256"] = after_sha

            await session.execute(
                update(ToolApproval)
                .where(ToolApproval.id == approval_id)
                .values(args=final_args, args_sha256=after_sha, metadata_json=meta)
            )

            if trust_scope in ("session_tool", "session_command_prefix") and engagement_id:
                # F-05: scope session rules to the requesting chat session
                # ("" = engagement-wide legacy behaviour when no session
                # context exists) and give them a bounded TTL backstop.
                sid = str(meta.get("session_id") or "").strip()[:36]
                rule_expires = now + _SESSION_RULE_TTL if sid else None
                if trust_scope == "session_tool":
                    rtype, rvalue, rtool = "tool", tool_name, tool_name
                else:
                    cmd = str(final_args.get("command") or final_args.get("cmd") or "").strip()
                    # F-05: store the real command prefix (not just the binary
                    # name) and bind the rule to the tool that requested it,
                    # so a prefix rule granted for bash does not silently
                    # apply to unrelated tools.
                    rvalue = cmd[:255]
                    rtype, rtool = "command_prefix", tool_name
                if rvalue:
                    tstmt = (
                        sqlite_insert(TrustedRule)
                        .values(
                            id=str(uuid.uuid4()),
                            engagement_id=engagement_id,
                            session_id=sid,
                            tool_name=rtool,
                            rule_type=rtype,
                            rule_value=rvalue,
                            expires_at=rule_expires,
                            created_by=(decided_by or "operator")[:64],
                        )
                        .on_conflict_do_nothing(
                            index_elements=["engagement_id", "session_id", "rule_type", "rule_value"]
                        )
                    )
                    await session.execute(tstmt)

            await record_event(
                session,
                "approval.decided",
                engagement_id=engagement_id,
                actor=decided_by,
                payload={
                    "approval_id": approval_id,
                    "decision": "approved",
                    "decided_by": decided_by,
                    "edited": edited_args is not None,
                    "tool_name": tool_name,
                    "intent_id": intent_id,
                    "task_id": engagement_id,
                    "trust_scope": trust_scope,
                },
            )
            await write_audit(
                session,
                action="approval.approved",
                actor=decided_by,
                target_type="tool_approval",
                target_id=approval_id,
                diff={
                    "decision": "approved",
                    "trust_scope": trust_scope,
                    "edited": edited_args is not None,
                    "args_sha256": after_sha,
                    "decided_via": decided_via,
                },
            )
            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "approved"))
            fresh = (
                await session.execute(
                    select(ToolApproval)
                    .where(ToolApproval.id == approval_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            _ = (fresh.id, fresh.status, fresh.args, fresh.args_sha256, fresh.metadata_json)
            return fresh, None

        result, err_status = await run_write_tx(self.session_factory, _tx)
        if result is None:
            raise AlreadyDecidedError(err_status or "missing")
        self._wake_local(approval_id, "approved")
        return result

    async def reject(
        self,
        approval_id: str,
        *,
        reason: str | None = None,
        decided_by: str = "operator",
        decided_via: str = "ui",
    ) -> ToolApproval:
        now = _utcnow()

        async def _tx(session: AsyncSession) -> ToolApproval:
            stmt = (
                update(ToolApproval)
                .where(ToolApproval.id == approval_id, ToolApproval.status == "pending")
                .values(status="rejected", decided_at=now, decided_by=decided_by, decided_via=decided_via)
                .returning(ToolApproval.metadata_json, ToolApproval.engagement_id, ToolApproval.tool_name, ToolApproval.intent_id)
            )
            row = (await session.execute(stmt)).first()
            if row is None:
                current = (
                    await session.execute(
                        select(ToolApproval.status).where(ToolApproval.id == approval_id)
                    )
                ).scalar_one_or_none()
                raise AlreadyDecidedError(current or "missing")

            meta = dict(row[0] or {})
            meta["rejection_reason"] = reason or "operator rejected"
            engagement_id, tool_name, intent_id = row[1], row[2], row[3]
            await session.execute(
                update(ToolApproval)
                .where(ToolApproval.id == approval_id)
                .values(metadata_json=meta)
            )
            await record_event(
                session,
                "approval.decided",
                engagement_id=engagement_id,
                actor=decided_by,
                payload={
                    "approval_id": approval_id,
                    "decision": "rejected",
                    "decided_by": decided_by,
                    "reason": reason,
                    "tool_name": tool_name,
                    "intent_id": intent_id,
                    "task_id": engagement_id,
                },
            )
            await write_audit(
                session,
                action="approval.rejected",
                actor=decided_by,
                target_type="tool_approval",
                target_id=approval_id,
                diff={"decision": "rejected", "reason": reason, "decided_via": decided_via},
            )
            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "rejected"))
            fresh = (
                await session.execute(
                    select(ToolApproval)
                    .where(ToolApproval.id == approval_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            _ = (fresh.id, fresh.status, fresh.metadata_json, fresh.decided_at)
            return fresh

        result = await run_write_tx(self.session_factory, _tx)
        self._wake_local(approval_id, "rejected")
        return result

    async def _expire_ids(self, approval_ids: list[str], now: datetime) -> int:
        if not approval_ids:
            return 0

        async def _tx(session: AsyncSession) -> list[tuple]:
            stmt = (
                update(ToolApproval)
                .where(ToolApproval.id.in_(approval_ids), ToolApproval.status == "pending")
                .values(status="expired", decided_at=now, decided_via="policy", decided_by="policy")
                .returning(ToolApproval.id, ToolApproval.engagement_id, ToolApproval.tool_name)
            )
            return list((await session.execute(stmt)).all())

        rows = await run_write_tx(self.session_factory, _tx)
        for aid, _eid, _tool in rows:
            self._wake_local(aid, "expired")
        return len(rows)

    async def expire_stale(self, *, now: datetime | None = None) -> int:
        cutoff = now or _utcnow()
        now_utc = _aware(cutoff) or _utcnow()

        async def _tx(session: AsyncSession) -> list[tuple]:
            stmt = (
                update(ToolApproval)
                .where(
                    ToolApproval.status == "pending",
                    ToolApproval.expires_at.is_not(None),
                    ToolApproval.expires_at < now_utc,
                )
                .values(status="expired", decided_at=now_utc, decided_via="policy", decided_by="policy")
                .returning(ToolApproval.id, ToolApproval.engagement_id, ToolApproval.tool_name)
            )
            rows = list((await session.execute(stmt)).all())
            for aid, eid, tool_name in rows:
                await record_event(
                    session,
                    "approval.decided",
                    engagement_id=eid,
                    actor="policy",
                    payload={"approval_id": aid, "decision": "expired", "tool_name": tool_name, "task_id": eid},
                )
                await write_audit(
                    session,
                    action="approval.expired",
                    actor="policy",
                    target_type="tool_approval",
                    target_id=aid,
                    diff={"status": "expired"},
                )
                enqueue_post_commit(session, lambda aid=aid: self._wake_local(aid, "expired"))
            return rows

        rows = await run_write_tx(self.session_factory, _tx)
        for aid, _eid, _tool in rows:
            self._wake_local(aid, "expired")
        return len(rows)

    async def _read_with_revision(self, approval_id: str) -> tuple[ToolApproval | None, int | None]:
        async def _q(session: AsyncSession) -> tuple[ToolApproval | None, int | None]:
            row = await session.get(ToolApproval, approval_id)
            if row is None:
                return None, None
            # Materialize all attributes needed after session close.
            _ = (
                row.id,
                row.status,
                row.args,
                row.args_sha256,
                row.policy_revision,
                row.engagement_id,
                row.metadata_json,
                row.tool_name,
                row.intent_id,
                row.expires_at,
                row.decided_at,
                row.created_at,
                row.safety_class,
                row.decided_by,
                row.decided_via,
            )
            rev = None
            if row.engagement_id:
                rev = (
                    await session.execute(
                        select(Engagement.policy_revision).where(Engagement.id == row.engagement_id)
                    )
                ).scalar_one_or_none()
            return row, rev

        return await run_read_tx(self.session_factory, _q)

    async def _mark_expired(self, approval_id: str) -> bool:
        now = _utcnow()

        async def _tx(session: AsyncSession) -> tuple | None:
            row = (
                await session.execute(
                    update(ToolApproval)
                    .where(ToolApproval.id == approval_id, ToolApproval.status == "pending")
                    .values(status="expired", decided_at=now, decided_via="policy", decided_by="policy")
                    .returning(ToolApproval.engagement_id, ToolApproval.tool_name)
                )
            ).first()
            if row is None:
                return None
            await record_event(
                session,
                "approval.decided",
                engagement_id=row[0],
                actor="policy",
                payload={"approval_id": approval_id, "decision": "expired", "tool_name": row[1]},
            )
            await write_audit(
                session,
                action="approval.expired",
                actor="policy",
                target_type="tool_approval",
                target_id=approval_id,
                diff={"status": "expired"},
            )
            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "expired"))
            return (row[0], row[1])

        res = await run_write_tx(self.session_factory, _tx)
        self._wake_local(approval_id, "expired")
        return res is not None

    async def _invalidate_tampered_args(self, approval_id: str, tool_name: str | None) -> None:
        async def _tx(session: AsyncSession) -> None:
            res = await session.execute(
                update(ToolApproval)
                .where(ToolApproval.id == approval_id, ToolApproval.status == "approved")
                .values(status="rejected", decided_via="policy", decided_by="policy")
                .returning(ToolApproval.metadata_json, ToolApproval.engagement_id)
            )
            row = res.first()
            if row is None:
                return
            meta = dict(row[0] or {})
            meta["invalidation_reason"] = "args_digest_mismatch"
            await session.execute(
                update(ToolApproval).where(ToolApproval.id == approval_id).values(metadata_json=meta)
            )
            eid = row[1]
            await record_event(
                session,
                "approval.decided",
                engagement_id=eid,
                actor="policy",
                payload={
                    "approval_id": approval_id,
                    "decision": "rejected",
                    "reason": "args_digest_mismatch",
                    "tool_name": tool_name,
                    "task_id": eid,
                },
            )
            await write_audit(
                session,
                action="approval.invalidated",
                actor="policy",
                target_type="tool_approval",
                target_id=approval_id,
                diff={"invalidation_reason": "args_digest_mismatch"},
            )
            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "rejected"))

        await run_write_tx(self.session_factory, _tx)
        self._wake_local(approval_id, "rejected")

    async def _invalidate_stale(self, approval_id: str) -> None:
        now = _utcnow()

        async def _tx(session: AsyncSession) -> None:
            row = (
                await session.execute(
                    update(ToolApproval)
                    .where(ToolApproval.id == approval_id, ToolApproval.status == "approved")
                    .values(status="rejected", decided_at=now, decided_via="policy", decided_by="policy")
                    .returning(ToolApproval.metadata_json, ToolApproval.engagement_id, ToolApproval.tool_name)
                )
            ).first()
            if row is None:
                return
            meta = dict(row[0] or {})
            meta["invalidation_reason"] = "policy_revision_changed"
            await session.execute(
                update(ToolApproval).where(ToolApproval.id == approval_id).values(metadata_json=meta)
            )
            await record_event(
                session,
                "approval.decided",
                engagement_id=row[1],
                actor="policy",
                payload={
                    "approval_id": approval_id,
                    "decision": "rejected",
                    "reason": "policy_revision_changed",
                    "tool_name": row[2],
                },
            )
            await write_audit(
                session,
                action="approval.invalidated",
                actor="policy",
                target_type="tool_approval",
                target_id=approval_id,
                diff={"invalidation_reason": "policy_revision_changed"},
            )
            enqueue_post_commit(session, lambda: self._wake_local(approval_id, "rejected"))

        await run_write_tx(self.session_factory, _tx)
        self._wake_local(approval_id, "rejected")

    async def wait_for_decision(
        self,
        approval_id: str,
        *,
        cancel_event: asyncio.Event | None = None,
        timeout_s: float | None = None,
        poll_interval_s: float = 1.0,
    ) -> ToolApproval:
        deadline = (asyncio.get_running_loop().time() + timeout_s) if timeout_s is not None else None
        interval = max(0.02, min(float(poll_interval_s or 1.0), 5.0))
        fut = self._get_future(approval_id)

        try:
            while True:
                row, current_rev = await self._read_with_revision(approval_id)
                if row is None:
                    raise _rejected("approval not found", "unknown", approval_id)
                status = row.status
                if status == "approved":
                    if row.expires_at is not None and row.decided_at is not None:
                        exp_d = _aware(row.expires_at)
                        dec_d = _aware(row.decided_at)
                        if exp_d is not None and dec_d is not None and dec_d > exp_d:
                            raise _rejected("approval decided after expiry", row.tool_name or "tool", approval_id)
                    if row.args_sha256 is not None and canonical_digest(dict(row.args or {})) != row.args_sha256:
                        await self._invalidate_tampered_args(approval_id, row.tool_name)
                        raise _rejected(
                            "approved arguments failed integrity digest verification",
                            row.tool_name or "tool",
                            approval_id,
                        )
                    if (
                        row.engagement_id
                        and row.policy_revision is not None
                        and current_rev is not None
                        and row.policy_revision != current_rev
                    ):
                        await self._invalidate_stale(approval_id)
                        raise StaleApproval(
                            f"approval policy revision {row.policy_revision} no longer matches {current_rev}"
                        )
                    return row
                if status in ("rejected", "expired", "cancelled"):
                    meta = row.metadata_json or {}
                    reason = (
                        meta.get("rejection_reason")
                        or meta.get("invalidation_reason")
                        or ("approval expired" if status == "expired" else "approval rejected")
                    )
                    raise _rejected(str(reason), row.tool_name, approval_id)

                # status == pending from here on
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        await self.reject(
                            approval_id,
                            reason="task_stopped",
                            decided_by="system",
                            decided_via="cancel",
                        )
                    except AlreadyDecidedError:
                        pass
                    raise _rejected("task_stopped", row.tool_name, approval_id)

                now = _utcnow()
                expires_at = _aware(row.expires_at)
                remaining_ttl = None
                if expires_at is not None:
                    remaining_ttl = (expires_at - now).total_seconds()
                    if remaining_ttl <= 0:
                        await self._mark_expired(approval_id)
                        raise _rejected("approval expired", row.tool_name, approval_id)

                remaining_wait = None
                if deadline is not None:
                    remaining_wait = deadline - asyncio.get_running_loop().time()
                    if remaining_wait <= 0:
                        await self._mark_expired(approval_id)
                        raise _rejected("approval_expired", row.tool_name, approval_id)

                wait_s = min(interval, 1.0)
                for candidate in (remaining_ttl, remaining_wait):
                    if candidate is not None:
                        wait_s = min(wait_s, max(0.01, candidate))
                try:
                    await asyncio.wait_for(asyncio.shield(fut), timeout=wait_s)
                    fut = self._get_future(approval_id)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._futures.pop(approval_id, None)

    async def reject_pending_for_engagement(
        self, engagement_id: str, *, reason: str = "task_stopped"
    ) -> int:
        now = _utcnow()

        async def _tx(session: AsyncSession) -> list[tuple]:
            stmt = (
                update(ToolApproval)
                .where(ToolApproval.engagement_id == engagement_id, ToolApproval.status == "pending")
                .values(status="rejected", decided_at=now, decided_by="system", decided_via="cancel")
                .returning(ToolApproval.id, ToolApproval.metadata_json, ToolApproval.tool_name)
            )
            rows = list((await session.execute(stmt)).all())
            for aid, old_meta, tool_name in rows:
                meta = dict(old_meta or {})
                meta["rejection_reason"] = reason
                await session.execute(
                    update(ToolApproval).where(ToolApproval.id == aid).values(metadata_json=meta)
                )
                await record_event(
                    session,
                    "approval.decided",
                    engagement_id=engagement_id,
                    actor="system",
                    payload={
                        "approval_id": aid,
                        "decision": "rejected",
                        "reason": reason,
                        "tool_name": tool_name,
                        "task_id": engagement_id,
                    },
                )
            if rows:
                await write_audit(
                    session,
                    action="approval.bulk_rejected",
                    actor="system",
                    target_type="engagement",
                    target_id=engagement_id,
                    diff={"count": len(rows), "reason": reason},
                )
                for aid, _m, _t in rows:
                    enqueue_post_commit(session, lambda aid=aid: self._wake_local(aid, "rejected"))
            return rows

        rows = await run_write_tx(self.session_factory, _tx)
        for aid, _m, _t in rows:
            self._wake_local(aid, "rejected")
        return len(rows)


def get_approval_service(session_factory, *, default_ttl_s: float | None = 900.0) -> ApprovalService:
    key = (id(session_factory), float(default_ttl_s) if default_ttl_s is not None else None)
    entry = _SERVICE_REGISTRY.get(key)
    if entry is None or entry[0] is not session_factory:
        svc = ApprovalService(session_factory, default_ttl_s=default_ttl_s)
        entry = (session_factory, svc)
        _SERVICE_REGISTRY[key] = entry
    return entry[1]
