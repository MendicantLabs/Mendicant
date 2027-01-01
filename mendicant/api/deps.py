"""Shared FastAPI dependencies, pagination, and audit helper."""

from __future__ import annotations

from typing import Any

from fastapi import Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.errors import APIError
from mendicant.db.models import AuditLog
from mendicant.security.redaction import redact_data


def get_session_factory(request: Request):
    sf = getattr(request.app.state, "session_factory", None)
    if sf is None:
        raise APIError(503, "database_not_ready", "Database session factory is not initialized")
    return sf




def pagination_params(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> tuple[int, int]:
    return limit, offset


def paginated_envelope(items: list[Any], total: int, limit: int, offset: int) -> dict[str, Any]:
    return {"items": items, "total": int(total), "limit": limit, "offset": offset}


async def write_audit(
    session: AsyncSession,
    *,
    action: str,
    actor: str = "admin",
    target_type: str | None = None,
    target_id: str | None = None,
    remote_ip: str | None = None,
    diff: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> AuditLog:
    """Add a redacted audit_log row to the current session (caller commits)."""
    row = AuditLog(
        actor=(actor or "admin")[:128],
        action=action[:64],
        target_type=(target_type[:64] if target_type else None),
        target_id=(str(target_id)[:64] if target_id is not None else None),
        remote_ip=(remote_ip[:64] if remote_ip else None),
        diff_json=redact_data(diff or {}),
        correlation_id=correlation_id,
    )
    session.add(row)
    await session.flush()
    return row


def client_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"
