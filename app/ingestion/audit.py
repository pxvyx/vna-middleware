import uuid
from typing import Any
from sqlalchemy.orm import Session, sessionmaker
from app.models.models import IngestionAudit


def record_rejected_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    source_path: str,
    reason_code: str,
    message: str,
    details: dict[str, Any],
    sha256_incoming: str | None = None,
    sop_uid: str | None = None,
    study_uid: str | None = None,
) -> None:
    """Write a REJECTED event into ingestion_audit in its own short transaction."""
    payload = dict(details)
    payload["reason_code"] = reason_code

    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="REJECTED",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=None,
                message=message,
                details=payload,
            )
            audit_session.add(audit_row)


def record_stored_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    sop_uid: str,
    study_uid: str,
    sha256_incoming: str,
    source_path: str | None = None,
    object_key: str | None = None,
    file_size: int | None = None,
    message: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Write a STORED event into ingestion_audit in its own short transaction."""
    payload = dict(details or {})
    if object_key is not None:
        payload["object_key"] = object_key
    if file_size is not None:
        payload["file_size"] = file_size

    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="STORED",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=None,
                message=message,
                details=payload if payload else None,
            )
            audit_session.add(audit_row)


def record_duplicate_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    sop_uid: str,
    study_uid: str,
    sha256_incoming: str,
    sha256_existing: str,
    source_path: str | None = None,
    message: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Write a DUPLICATE event into ingestion_audit in its own short transaction."""
    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="DUPLICATE",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=sha256_existing,
                message=message,
                details=details,
            )
            audit_session.add(audit_row)


def record_conflict_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    sop_uid: str,
    study_uid: str,
    sha256_incoming: str,
    sha256_existing: str,
    existing_status: str,
    source_path: str | None = None,
    message: str | None = None,
    reason_code: str = "SHA256_MISMATCH",
) -> None:
    """Write a CONFLICT event into ingestion_audit in its own short transaction."""
    details = {
        "reason_code": reason_code,
        "existing_status": existing_status,
    }
    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="CONFLICT",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=sha256_existing,
                message=message or f"CONFLICT: incoming sha256={sha256_incoming} != existing sha256={sha256_existing}",
                details=details,
            )
            audit_session.add(audit_row)


def record_failed_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    sop_uid: str,
    study_uid: str,
    sha256_incoming: str,
    message: str,
    source_path: str | None = None,
    object_key: str | None = None,
    error_type: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Write a FAILED event into ingestion_audit in its own short transaction."""
    payload = dict(details or {})
    if object_key is not None:
        payload["object_key"] = object_key
    if error_type is not None:
        payload["error_type"] = error_type

    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="FAILED",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=None,
                message=message,
                details=payload if payload else None,
            )
            audit_session.add(audit_row)


def record_metadata_updated_audit(
    session_factory: sessionmaker[Session],
    *,
    batch_id: uuid.UUID,
    sop_uid: str,
    study_uid: str,
    sha256_incoming: str,
    policy: str,
    changes: dict[str, Any],
    source_path: str | None = None,
    message: str | None = None,
) -> None:
    """Write a METADATA_UPDATED event into ingestion_audit in its own short transaction."""
    details = {
        "policy": policy,
        "changes": changes,
    }
    with session_factory() as audit_session:
        with audit_session.begin():
            audit_row = IngestionAudit(
                batch_id=batch_id,
                event_type="METADATA_UPDATED",
                sop_uid=sop_uid,
                study_uid=study_uid,
                source_path=source_path,
                sha256_incoming=sha256_incoming,
                sha256_existing=None,
                message=message or f"Metadata updated using policy '{policy}'",
                details=details,
            )
            audit_session.add(audit_row)
