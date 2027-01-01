"""Uniform API error envelope and exception handlers (PRD 8.1)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("mendicant.api.errors")


class APIError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def error_envelope(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


def _correlation_id(request: Request) -> str:
    cid = getattr(request.state, "correlation_id", None)
    if not cid:
        cid = uuid.uuid4().hex
        request.state.correlation_id = cid
    return cid


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(APIError)
    async def _api_error_handler(request: Request, exc: APIError) -> JSONResponse:
        body = error_envelope(exc.code, exc.message, exc.details)
        body["error"]["correlation_id"] = _correlation_id(request)
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        safe_errors: list[dict[str, Any]] = []
        for err in exc.errors():
            safe_errors.append(
                {
                    "loc": [str(part) for part in err.get("loc", ())],
                    "msg": str(err.get("msg", "invalid value")),
                    "type": str(err.get("type", "value_error")),
                }
            )
        body = error_envelope(
            "validation_error", "Request validation failed", {"errors": safe_errors}
        )
        body["error"]["correlation_id"] = _correlation_id(request)
        return JSONResponse(status_code=422, content=body)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            code = str(detail.get("code") or f"http_{exc.status_code}")
            message = str(detail.get("message") or detail.get("detail") or exc.status_code)
            details = {k: v for k, v in detail.items() if k not in {"code", "message", "detail"}}
        elif isinstance(detail, str) and detail.replace("_", "").isalnum() and detail.islower() and len(detail) < 64:
            code = detail
            message = detail.replace("_", " ")
            details = {}
        else:
            code = f"http_{exc.status_code}"
            message = str(detail)
            details = {}
        body = error_envelope(code, message, details)
        body["error"]["correlation_id"] = _correlation_id(request)
        headers = getattr(exc, "headers", None)
        return JSONResponse(status_code=exc.status_code, content=body, headers=headers)

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        cid = _correlation_id(request)
        logger.exception("unhandled API error correlation_id=%s", cid)
        body = error_envelope("internal_error", "Internal server error", {"correlation_id": cid})
        return JSONResponse(status_code=500, content=body)
