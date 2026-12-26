"""FastAPI dependency providers for database sessions and FHIR mapping."""

from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import config
from app.services.fhir_mapper import FhirMappingService
from app.services.storage import MinioService

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_session_factory() -> sessionmaker[Session]:
    """Lazily create and cache the default SQLAlchemy sessionmaker from app.config."""
    global _engine, _session_factory
    if _session_factory is None:
        _engine = create_engine(
            config.SQLALCHEMY_DATABASE_URI,
            future=True,
            pool_pre_ping=True,
        )
        _session_factory = sessionmaker(
            bind=_engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
    return _session_factory


def get_db() -> Generator[Session, None, None]:
    """Yield a SQLAlchemy Session per request and ensure cleanup on exit."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


def get_fhir_mapper() -> FhirMappingService:
    """Provide a stateless HL7 FHIR R4 mapping service configured with DEFAULT_TIMEZONE."""
    return FhirMappingService(default_timezone=config.DEFAULT_TIMEZONE)


def get_ingest_session_factory() -> sessionmaker[Session]:
    """Provide the SQLAlchemy sessionmaker for 2-phase DICOM ingestion."""
    return get_session_factory()


def get_storage_service() -> MinioService:
    """Provide a MinioService instance configured from app.config."""
    return MinioService()
