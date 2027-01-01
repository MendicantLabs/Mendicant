"""HTTP traffic read and HAR export routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.db.models import TrafficInteraction
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.security.redaction import redact_text

router = APIRouter()

_SENSITIVE = {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key"}


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _mask_headers(headers: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        out[str(k)] = "<redacted>" if str(k).lower() in _SENSITIVE else str(v)
    return out


def _conds(task_id, host, method, status_code, tool_execution_id, q):
    conds = []
    if task_id == "standalone":
        conds.append(TrafficInteraction.engagement_id.is_(None))
    elif task_id:
        conds.append(TrafficInteraction.engagement_id == task_id)
    if host:
        conds.append(TrafficInteraction.host.like(f"%{host.replace('%', '').replace('_', '')}%"))
    if method:
        conds.append(TrafficInteraction.method == method.upper())
    if status_code is not None:
        conds.append(TrafficInteraction.status_code == status_code)
    if tool_execution_id:
        conds.append(TrafficInteraction.tool_execution_id == tool_execution_id)
    if q:
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conds.append(
            or_(
                TrafficInteraction.host.like(f"%{esc}%", escape="\\"),
                TrafficInteraction.path.like(f"%{esc}%", escape="\\"),
            )
        )
    return conds


def _serialize_summary(r: TrafficInteraction) -> dict[str, Any]:
    return {
        "id": r.id,
        "engagement_id": r.engagement_id,
        "task_id": r.engagement_id,
        "tool_execution_id": r.tool_execution_id,
        "method": r.method,
        "scheme": r.scheme,
        "host": r.host,
        "port": r.port,
        "path": r.path,
        "status_code": r.status_code,
        "duration_ms": r.duration_ms,
        "created_at": _iso(r.created_at),
        "req_truncated": bool(r.req_truncated),
        "res_truncated": bool(r.res_truncated),
    }


@router.get("/api/traffic")
async def list_traffic(
    request: Request,
    task_id: str | None = None,
    host: str | None = None,
    method: str | None = None,
    status_code: int | None = None,
    tool_execution_id: str | None = None,
    q: str | None = None,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    conds = _conds(task_id, host, method, status_code, tool_execution_id, q)

    async def _q(session):
        total = int(await session.scalar(select(func.count(TrafficInteraction.id)).where(*conds)) or 0)
        rows = list(
            (
                await session.execute(
                    select(TrafficInteraction).where(*conds).order_by(TrafficInteraction.id.desc()).limit(limit).offset(offset)
                )
            ).scalars()
        )
        return rows, total

    rows, total = await run_read_tx(sf, _q)
    return paginated_envelope([_serialize_summary(r) for r in rows], total, limit, offset)


def _har_headers(headers: dict, redact_secrets: bool) -> list[dict[str, str]]:
    out = []
    for k, v in (headers or {}).items():
        val = str(v)
        if redact_secrets and str(k).lower() in _SENSITIVE:
            val = "<redacted>"
        elif redact_secrets:
            val = redact_text(val)
        out.append({"name": str(k), "value": val})
    return out


@router.get("/api/traffic/export.har")
async def export_har(
    request: Request,
    task_id: str | None = None,
    redact_secrets: bool = True,
    limit: int = 2000,
) -> JSONResponse:
    sf = get_session_factory(request)
    limit = min(10000, max(1, int(limit)))
    session = sf()
    try:
        conds = _conds(task_id, None, None, None, None, None)
        rows = list(
            (
                await session.execute(
                    select(TrafficInteraction).where(*conds).order_by(TrafficInteraction.id.asc()).limit(limit)
                )
            ).scalars()
        )
        entries = []
        for r in rows:
            host_part = r.host if ":" not in r.host else f"[{r.host}]"
            default_port = 443 if r.scheme == "https" else 80
            url = f"{r.scheme}://{host_part}{':' + str(r.port) if r.port and r.port != default_port else ''}{r.path}"
            req_text = res_text = None
            req_size = res_size = 0
            if r.req_body_artifact_id:
                try:
                    rb = await read_artifact_bytes(session, r.req_body_artifact_id)
                    req_size = len(rb)
                    req_text = rb.decode("utf-8", errors="replace")[:262144]
                except Exception:
                    pass
            if r.res_body_artifact_id:
                try:
                    rb = await read_artifact_bytes(session, r.res_body_artifact_id)
                    res_size = len(rb)
                    res_text = rb.decode("utf-8", errors="replace")[:262144]
                except Exception:
                    pass
            if redact_secrets:
                req_text = redact_text(req_text) if req_text is not None else None
                res_text = redact_text(res_text) if res_text is not None else None
            res_mime = next((str(v) for k, v in (r.res_headers or {}).items() if str(k).lower() == "content-type"), "application/octet-stream")
            entry = {
                "startedDateTime": _iso(r.created_at) or "",
                "time": float(r.duration_ms or 0.0),
                "request": {
                    "method": r.method,
                    "url": url,
                    "headers": _har_headers(r.req_headers or {}, redact_secrets),
                    "bodySize": req_size,
                },
                "response": {
                    "status": int(r.status_code or 0),
                    "statusText": str(r.status_code or ""),
                    "headers": _har_headers(r.res_headers or {}, redact_secrets),
                    "content": {
                        "size": res_size,
                        "mimeType": res_mime,
                        "text": res_text,
                    },
                },
                "timings": {"send": 0, "wait": float(r.duration_ms or 0.0), "receive": 0},
            }
            if req_text is not None:
                entry["request"]["postData"] = {"text": req_text, "mimeType": "text/plain"}
            entries.append(entry)
    finally:
        await session.close()
    if not redact_secrets:
        async def _audit(session):
            await write_audit(session, action="traffic.export_unredacted", target_type="traffic", diff={"count": len(entries)})

        await run_write_tx(sf, _audit)
    har = {
        "log": {
            "version": "1.2",
            "creator": {"name": "Mendicant", "version": "0.2"},
            "entries": entries,
        }
    }
    return JSONResponse(
        content=har,
        headers={"Content-Disposition": 'attachment; filename="traffic.har"'},
    )


@router.get("/api/traffic/{traffic_id}")
async def get_traffic(request: Request, traffic_id: int, reveal_headers: bool = False) -> dict[str, Any]:
    sf = get_session_factory(request)
    async def _q(session):
        return await session.get(TrafficInteraction, traffic_id)

    row = await run_read_tx(sf, _q)
    if row is None:
        raise APIError(404, "traffic_not_found", "Traffic interaction not found")
    if reveal_headers:
        async def _audit(session):
            await write_audit(
                session,
                action="traffic.headers_revealed",
                target_type="traffic_interaction",
                target_id=str(traffic_id),
                diff={"traffic_id": traffic_id},
            )

        await run_write_tx(sf, _audit)
    out = _serialize_summary(row)
    out["proxy_task_tag"] = row.proxy_task_tag
    out["req_headers"] = {str(k): str(v) for k, v in (row.req_headers or {}).items()} if reveal_headers else _mask_headers(row.req_headers)
    out["res_headers"] = {str(k): str(v) for k, v in (row.res_headers or {}).items()} if reveal_headers else _mask_headers(row.res_headers)
    out["sensitive_headers_masked"] = not reveal_headers
    out["req_body_artifact_id"] = row.req_body_artifact_id
    out["res_body_artifact_id"] = row.res_body_artifact_id
    out["req_body_url"] = f"/api/artifacts/{row.req_body_artifact_id}/raw" if row.req_body_artifact_id else None
    out["res_body_url"] = f"/api/artifacts/{row.res_body_artifact_id}/raw" if row.res_body_artifact_id else None
    return out
