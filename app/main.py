"""FastAPI application entry point for VNA Middleware HL7 FHIR R4 API."""

from __future__ import annotations

from fastapi import FastAPI

from app.api.responses import register_exception_handlers
from app.api.routes import health, imaging_study, metadata, patient


def create_app() -> FastAPI:
    """Create and configure the read-only HL7 FHIR R4 FastAPI application."""
    application = FastAPI(
        title="VNA Middleware HL7 FHIR R4 API",
        version="1.0.0",
        description=(
            "Read-only HL7 FHIR R4 (v4.0.1) RESTful API exposing Patient and "
            "ImagingStudy resources backed by PostgreSQL VNA metadata."
        ),
    )

    register_exception_handlers(application)

    application.include_router(health.router)
    application.include_router(metadata.router)
    application.include_router(patient.router)
    application.include_router(imaging_study.router)

    return application


app = create_app()
