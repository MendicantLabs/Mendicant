"""Proxy public CA certificate and proxy status routes (PRD 11.2).

Serves ONLY the public CA certificate fetched from the proxy control API on
``ingest-net``. CA private keys never leave the ``proxy-data`` volume.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Request, Response

from mendicant.api.errors import APIError

router = APIRouter()


def _client_for(request: Request):
    existing = getattr(request.app.state, "proxy_control_client", None)
    if existing is not None:
        return existing
    base_url = (os.environ.get("MENDICANT_PROXY_CONTROL_URL") or "").strip()
    if not base_url:
        return None
    from mendicant.proxy.client import ProxyControlClient

    token = (os.environ.get("MENDICANT_INTERNAL_TOKEN") or "").strip()
    return ProxyControlClient(base_url, token)


async def _serve_ca_cert(request: Request) -> Response:
    client = _client_for(request)
    if client is None:
        raise APIError(503, "proxy_not_configured", "MITM proxy control URL is not configured")
    try:
        pem = await client.get_ca_cert_pem()
    except Exception as exc:
        raise APIError(503, "proxy_ca_unavailable", "Proxy CA certificate is currently unavailable") from exc
    if "PRIVATE KEY" in pem or "BEGIN CERTIFICATE" not in pem:
        raise APIError(502, "proxy_ca_invalid", "Proxy returned an invalid public certificate")
    return Response(
        content=pem.encode("utf-8"),
        media_type="application/x-pem-file",
        headers={"Content-Disposition": 'attachment; filename="mendicant-proxy-ca.crt"'},
    )


@router.get("/api/proxy/ca.crt")
async def download_proxy_ca(request: Request) -> Response:
    return await _serve_ca_cert(request)


@router.get("/api/traffic/ca-cert")
async def traffic_ca_cert(request: Request) -> Response:
    return await _serve_ca_cert(request)


@router.get("/api/proxy/status")
async def proxy_status(request: Request) -> dict:
    client = _client_for(request)
    if client is None:
        return {"configured": False, "ok": False}
    try:
        data = await client.get_status()
    except Exception as exc:
        raise APIError(503, "proxy_unavailable", "Proxy control API is currently unreachable") from exc
    data["configured"] = True
    return data
