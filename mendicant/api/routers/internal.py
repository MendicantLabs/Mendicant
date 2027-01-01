"""Internal machine-to-machine HTTP traffic ingest endpoint (W2-C).

``SecurityMiddleware`` enforces ``Authorization: Bearer <MENDICANT_INTERNAL_TOKEN>``
and rejects browser ``Origin`` headers on every ``/internal/*`` path before
requests reach this router. No router-level auth dependencies are added here.
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import get_session_factory
from mendicant.api.errors import APIError
from mendicant.db.models import Engagement, TrafficInteraction
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import save_artifact
from mendicant.tools.executors import data_dir_for_session_factory

router = APIRouter()

MAX_BATCH_SIZE = 500
CHUNK_SIZE = 200
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_HEADERS = 100
MAX_HEADER_VALUE = 4096


def _clean_headers(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise APIError(400, "invalid_batch_item", "Headers must be a JSON object")
    out: dict[str, str] = {}
    for k, v in list(raw.items())[:MAX_HEADERS]:
        if not isinstance(k, str):
            raise APIError(400, "invalid_batch_item", "Header names must be strings")
        key = k[:256]
        if v is None:
            val = ""
        elif isinstance(v, (str, int, float, bool)):
            val = str(v)
        elif isinstance(v, list) and all(isinstance(x, str) for x in v):
            val = ", ".join(v)
        else:
            raise APIError(
                400, "invalid_batch_item", "Header values must be scalars or lists of strings"
            )
        out[key] = val[:MAX_HEADER_VALUE]
    return out


def _header_ci(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _extract_body(item: dict[str, Any], plain_key: str, b64_key: str) -> tuple[bytes, bool]:
    raw: bytes = b""
    b64_val = item.get(b64_key)
    if isinstance(b64_val, str) and b64_val.strip():
        try:
            raw = base64.b64decode(b64_val, validate=True)
        except (binascii.Error, ValueError):
            raw = b""
    else:
        plain = item.get(plain_key)
        if isinstance(plain, str):
            raw = plain.encode("utf-8", errors="replace")
        elif isinstance(plain, (bytes, bytearray)):
            raw = bytes(plain)
    if len(raw) > MAX_BODY_BYTES:
        return raw[:MAX_BODY_BYTES], True
    return raw, False


def _sanitize_item(item: Any, default_tag: Any, default_eng: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise APIError(400, "invalid_batch_item", "Each batch item must be a JSON object")

    for skey in ("method", "host", "scheme", "path", "url"):
        if skey in item and item[skey] is not None and not isinstance(item[skey], str):
            raise APIError(400, "invalid_batch_item", f"{skey} must be a string")
    for ikey in ("status_code", "port"):
        if ikey in item and item[ikey] is not None and (
            isinstance(item[ikey], bool) or not isinstance(item[ikey], int)
        ):
            raise APIError(400, "invalid_batch_item", f"{ikey} must be an integer")
    if "duration_ms" in item and item["duration_ms"] is not None and (
        isinstance(item["duration_ms"], bool)
        or not isinstance(item["duration_ms"], (int, float))
    ):
        raise APIError(400, "invalid_batch_item", "duration_ms must be a number")

    method = str(item.get("method") or "GET").upper()[:16]
    url_val = item.get("url")
    if isinstance(url_val, str) and url_val.strip():
        try:
            parts = urlsplit(url_val.strip())
            port = parts.port
        except ValueError as exc:
            raise APIError(400, "invalid_traffic_url", f"Invalid URL in batch item: {exc}") from exc
        scheme = (parts.scheme or "http").lower()
        if scheme not in ("http", "https"):
            raise APIError(400, "invalid_traffic_url", f"Unsupported URL scheme '{scheme}'")
        host = (parts.hostname or "").strip().lower()
        if not host or len(host) > 255:
            raise APIError(400, "invalid_traffic_url", "URL must contain a valid host")
        if port is None:
            port = 443 if scheme == "https" else 80
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
    else:
        scheme = str(item.get("scheme") or "http").strip().lower()
        if scheme not in ("http", "https"):
            raise APIError(400, "invalid_traffic_url", f"Unsupported URL scheme '{scheme}'")
        host = str(item.get("host") or "").strip().lower()
        if not host or len(host) > 255:
            raise APIError(400, "invalid_traffic_url", "Traffic item must include host")
        port = item.get("port")
        if port is None:
            port = 443 if scheme == "https" else 80
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise APIError(400, "invalid_traffic_port", "port must be an integer in 1..65535")
        path_val = item.get("path")
        path = str(path_val) if isinstance(path_val, str) and path_val else "/"

    status_code = item.get("status_code")
    if isinstance(status_code, bool) or not isinstance(status_code, int) or not (100 <= status_code <= 599):
        status_code = None

    req_headers = _clean_headers(item.get("req_headers"))
    res_headers = _clean_headers(item.get("res_headers"))
    req_body, req_trunc = _extract_body(item, "req_body", "req_body_b64")
    res_body, res_trunc = _extract_body(item, "res_body", "res_body_b64")
    req_trunc = bool(req_trunc or item.get("req_truncated") is True)
    res_trunc = bool(res_trunc or item.get("res_truncated") is True)

    task_tag_raw = item.get("task_tag", default_tag)
    task_tag = str(task_tag_raw) if task_tag_raw is not None and str(task_tag_raw) else None
    eng_candidate = item.get("engagement_id", default_eng)
    eng_candidate = str(eng_candidate) if eng_candidate else None

    duration_ms = item.get("duration_ms")
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        duration_ms = None

    return {
        "method": method,
        "scheme": scheme,
        "host": host,
        "port": int(port),
        "path": path[:8192],
        "status_code": status_code,
        "req_headers": req_headers,
        "res_headers": res_headers,
        "req_body": req_body,
        "res_body": res_body,
        "req_truncated": req_trunc,
        "res_truncated": res_trunc,
        "duration_ms": float(duration_ms) if duration_ms is not None else None,
        "task_tag": task_tag,
        "eng_candidate": eng_candidate,
    }


@router.post("/internal/traffic/ingest")
async def ingest_traffic(request: Request, payload: Any = Body(...)) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise APIError(400, "invalid_batch", "Request body must be a JSON object with a batch list")
    batch = payload.get("batch")
    if not isinstance(batch, list):
        raise APIError(400, "invalid_batch", "batch must be a JSON array")
    if len(batch) == 0:
        return {"inserted": 0, "ids": []}
    if len(batch) > MAX_BATCH_SIZE:
        raise APIError(400, "batch_too_large", f"batch size must not exceed {MAX_BATCH_SIZE}")

    # Validate and sanitize the ENTIRE batch before opening any write transaction
    # so malformed items never produce partial ingestion.
    default_tag = payload.get("task_tag")
    default_eng = payload.get("engagement_id")
    items = [_sanitize_item(item, default_tag, default_eng) for item in batch]

    sf = get_session_factory(request)
    tag_map = getattr(request.app.state, "task_tag_map", None)
    if not isinstance(tag_map, dict):
        tag_map = {}

    # Authoritative tag_map attribution must not conflict with explicit engagement_id.
    for it in items:
        tag = it["task_tag"]
        mapped = tag_map.get(tag) if tag else None
        if mapped:
            mapped_id = str(mapped)
            it["tag_mapped_eng"] = mapped_id
            if it["eng_candidate"] is not None and it["eng_candidate"] != mapped_id:
                raise APIError(
                    400,
                    "engagement_tag_mismatch",
                    "engagement_id conflicts with the task_tag mapping",
                )

    # Resolve candidate engagement ids and verify each exists to protect FK integrity.
    candidates: set[str] = set()
    for it in items:
        if it["eng_candidate"]:
            candidates.add(it["eng_candidate"])
        tag = it["task_tag"]
        if tag:
            candidates.add(tag)
            mapped = tag_map.get(tag)
            if mapped:
                candidates.add(str(mapped))

    existing_ids: set[str] = set()
    if candidates:
        async def _existing(session: AsyncSession) -> set[str]:
            rows = (
                await session.execute(select(Engagement.id).where(Engagement.id.in_(sorted(candidates))))
            ).scalars().all()
            return set(rows)

        existing_ids = await run_read_tx(sf, _existing)

    for it in items:
        resolved: str | None = None
        if it.get("tag_mapped_eng"):
            mapped_id = it["tag_mapped_eng"]
            if mapped_id in existing_ids:
                resolved = mapped_id
        elif it["eng_candidate"] and it["eng_candidate"] in existing_ids:
            resolved = it["eng_candidate"]
        else:
            tag = it["task_tag"]
            if tag and tag in existing_ids:
                resolved = tag
            elif tag and tag_map.get(tag) and str(tag_map[tag]) in existing_ids:
                resolved = str(tag_map[tag])
        it["engagement_id"] = resolved
        it["proxy_task_tag"] = it["task_tag"][:64] if it["task_tag"] else None

    artifact_root: Path = data_dir_for_session_factory(sf) / "artifacts"
    all_ids: list[int] = []
    now = datetime.now(timezone.utc)

    for start in range(0, len(items), CHUNK_SIZE):
        chunk = items[start : start + CHUNK_SIZE]

        async def _chunk_tx(session: AsyncSession, chunk_items=chunk) -> list[int]:
            ids: list[int] = []
            hosts: list[str] = []
            first_eng: str | None = None
            for it in chunk_items:
                req_art_id = None
                res_art_id = None
                if it["req_body"]:
                    art = await save_artifact(
                        session,
                        it["req_body"],
                        engagement_id=it["engagement_id"],
                        kind="http_req_body",
                        mime_type=_header_ci(it["req_headers"], "content-type") or "application/octet-stream",
                        artifact_root=artifact_root,
                    )
                    req_art_id = art.id
                if it["res_body"]:
                    art = await save_artifact(
                        session,
                        it["res_body"],
                        engagement_id=it["engagement_id"],
                        kind="http_res_body",
                        mime_type=_header_ci(it["res_headers"], "content-type") or "application/octet-stream",
                        artifact_root=artifact_root,
                    )
                    res_art_id = art.id
                row = TrafficInteraction(
                    engagement_id=it["engagement_id"],
                    tool_execution_id=None,
                    proxy_task_tag=it["proxy_task_tag"],
                    method=it["method"],
                    scheme=it["scheme"],
                    host=it["host"],
                    port=it["port"],
                    path=it["path"],
                    status_code=it["status_code"],
                    req_headers=it["req_headers"],
                    res_headers=it["res_headers"],
                    req_body_artifact_id=req_art_id,
                    res_body_artifact_id=res_art_id,
                    req_truncated=it["req_truncated"],
                    res_truncated=it["res_truncated"],
                    duration_ms=it["duration_ms"],
                    created_at=now,
                )
                session.add(row)
                await session.flush()
                ids.append(int(row.id))
                hosts.append(it["host"])
                if first_eng is None and it["engagement_id"] is not None:
                    first_eng = it["engagement_id"]

            await record_event(
                session,
                "traffic.recorded",
                engagement_id=first_eng,
                payload={
                    "batch_count": len(ids),
                    "task_id": first_eng,
                    "sample_ids": ids[:5],
                    "top_hosts": sorted(set(hosts))[:5],
                },
            )
            return ids

        chunk_ids = await run_write_tx(sf, _chunk_tx)
        all_ids.extend(chunk_ids)

    return {"inserted": len(all_ids), "ids": all_ids}
