"""FHIR JSON response helpers, domain exceptions, pagination links, and error handlers."""

from __future__ import annotations

import logging
import urllib.parse

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.repositories.fhir_repository import FhirBadRequestError
from app.services.fhir_mapper import build_operation_outcome, serialize_fhir

logger = logging.getLogger(__name__)

FHIR_MEDIA_TYPE = "application/fhir+json"

_HTTP_STATUS_TO_ISSUE_CODE: dict[int, str] = {
    400: "invalid",
    401: "forbidden",
    403: "forbidden",
    404: "not-found",
    405: "not-supported",
    409: "conflict",
    422: "invalid",
}


class FhirNotFoundError(Exception):
    """Raised when a requested FHIR resource does not exist or is not available."""


class FHIRJSONResponse(JSONResponse):
    """JSONResponse enforcing HL7 FHIR R4 ``application/fhir+json`` Content-Type."""

    media_type = FHIR_MEDIA_TYPE


def build_pagination_links(
    request: Request,
    total: int,
    count: int,
    offset: int,
) -> tuple[str, str | None, str | None]:
    """Build ``(self_url, next_url, prev_url)`` preserving all non-pagination query params."""
    self_url = str(request.url)
    base_url = str(request.url.replace(query=""))
    preserved_params = [
        (k, v)
        for k, v in request.query_params.multi_items()
        if k not in ("_count", "_offset")
    ]

    def _page_url(target_offset: int) -> str:
        query_items = [
            *preserved_params,
            ("_count", str(count)),
            ("_offset", str(target_offset)),
        ]
        return f"{base_url}?{urllib.parse.urlencode(query_items)}"

    next_url: str | None = None
    if count > 0 and offset + count < total:
        next_url = _page_url(offset + count)

    prev_url: str | None = None
    if count > 0 and offset > 0:
        prev_url = _page_url(max(0, offset - count))

    return self_url, next_url, prev_url


def _is_fhir_request(request: Request) -> bool:
    path = request.url.path
    return path == "/fhir" or path.startswith("/fhir/")


def _outcome_response(
    status_code: int,
    severity: str,
    code: str,
    diagnostics: str,
    headers: dict[str, str] | None = None,
) -> FHIRJSONResponse:
    outcome = build_operation_outcome(
        severity=severity,
        code=code,
        diagnostics=diagnostics,
    )
    return FHIRJSONResponse(
        status_code=status_code,
        content=serialize_fhir(outcome),
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register global exception handlers producing HL7 FHIR OperationOutcome responses."""

    @app.exception_handler(FhirNotFoundError)
    async def handle_fhir_not_found(
        request: Request, exc: FhirNotFoundError
    ) -> FHIRJSONResponse:
        return _outcome_response(
            status_code=404,
            severity="error",
            code="not-found",
            diagnostics=str(exc) or "Requested FHIR resource was not found",
        )

    @app.exception_handler(FhirBadRequestError)
    async def handle_fhir_bad_request(
        request: Request, exc: FhirBadRequestError
    ) -> FHIRJSONResponse:
        return _outcome_response(
            status_code=400,
            severity="error",
            code="invalid",
            diagnostics=str(exc) or "Invalid search or request parameter",
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        parts = []
        for err in exc.errors():
            loc = ".".join(str(item) for item in err.get("loc", ()))
            msg = err.get("msg", "Invalid value")
            parts.append(f"{loc}: {msg}" if loc else msg)
        diagnostics = "; ".join(parts) if parts else "Request validation error"
        if _is_fhir_request(request):
            return _outcome_response(
                status_code=400,
                severity="error",
                code="invalid",
                diagnostics=diagnostics,
            )
        return JSONResponse(
            status_code=422,
            content={"detail": diagnostics},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        headers = dict(exc.headers) if exc.headers else None
        if _is_fhir_request(request):
            issue_code = _HTTP_STATUS_TO_ISSUE_CODE.get(exc.status_code, "processing")
            return _outcome_response(
                status_code=exc.status_code,
                severity="error",
                code=issue_code,
                diagnostics=str(exc.detail) if exc.detail else f"HTTP {exc.status_code}",
                headers=headers,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=headers,
        )

    @app.exception_handler(SQLAlchemyError)
    async def handle_sqlalchemy_error(
        request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        logger.error(
            "Database error on %s %s",
            request.method,
            request.url.path,
            exc_info=True,
        )
        if _is_fhir_request(request):
            return _outcome_response(
                status_code=500,
                severity="fatal",
                code="exception",
                diagnostics="Internal server error",
            )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.error(
            "Unhandled exception on %s %s",
            request.method,
            request.url.path,
            exc_info=True,
        )
        if _is_fhir_request(request):
            return _outcome_response(
                status_code=500,
                severity="fatal",
                code="exception",
                diagnostics="Internal server error",
            )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )


__all__ = [
    "FHIR_MEDIA_TYPE",
    "FHIRJSONResponse",
    "FhirBadRequestError",
    "FhirNotFoundError",
    "build_pagination_links",
    "register_exception_handlers",
]
