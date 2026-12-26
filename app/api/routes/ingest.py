"""Separate non-FHIR DICOM upload ingestion endpoint (POST /api/ingest)."""

from __future__ import annotations

import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app import config
from app.api.dependencies import get_ingest_session_factory, get_storage_service
from app.ingestion.audit import record_rejected_audit
from app.ingestion.service import MetadataUpdatePolicy, ingest_file
from app.services.storage import MinioService

router = APIRouter(prefix="/api", tags=["DICOM Ingestion"])

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_filename(raw_name: str | None, fallback_index: int) -> str:
    """Return a safe single-component filename compatible with Windows and POSIX."""
    fallback = f"upload_{fallback_index}.dcm"
    if not raw_name:
        return fallback
    basename = Path(raw_name.replace("\\", "/")).name.strip()
    if not basename or basename in (".", ".."):
        return fallback
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", basename).strip(" .")
    return cleaned or fallback


def _select_http_status(
    *,
    processed: int,
    stored: int,
    duplicate: int,
    conflict: int,
    rejected: int,
    failed: int,
) -> int:
    """Map batch/single ingestion counts to an explicit HTTP status code."""
    success_total = stored + duplicate
    error_total = conflict + rejected + failed

    if error_total == 0:
        return 201 if stored > 0 else 200
    if success_total > 0:
        return 207
    if failed == processed:
        return 502
    if conflict == processed:
        return 409
    if rejected == processed:
        return 422
    return 207


@router.post("/ingest")
async def ingest_dicom_uploads(
    files: list[UploadFile] = File(...),
    update_policy: str = Form(default="supplement"),
    session_factory: sessionmaker[Session] = Depends(get_ingest_session_factory),
    storage_service: MinioService = Depends(get_storage_service),
) -> JSONResponse:
    """Stream one or more DICOM files to temporary storage and run 2-phase ingestion."""
    closed_indices: set[int] = set()
    try:
        try:
            policy = MetadataUpdatePolicy(update_policy.strip().lower())
        except ValueError as exc:
            valid_values = ", ".join(p.value for p in MetadataUpdatePolicy)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid update_policy '{update_policy}'. "
                    f"Allowed values: {valid_values}."
                ),
            ) from exc

        max_files = config.MAX_UPLOAD_FILES_PER_REQUEST
        if len(files) == 0:
            raise HTTPException(
                status_code=422,
                detail="At least one DICOM file must be uploaded in 'files'.",
            )
        if len(files) > max_files:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Too many files ({len(files)}); "
                    f"maximum allowed per request is {max_files}."
                ),
            )

        batch_id = uuid.uuid4()
        max_file_bytes = config.MAX_UPLOAD_FILE_BYTES
        chunk_bytes = config.UPLOAD_CHUNK_BYTES

        stored = 0
        duplicate = 0
        conflict = 0
        rejected = 0
        failed = 0
        metadata_updated = 0
        results: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory(prefix="vna_upload_") as tmp_root:
            tmp_root_path = Path(tmp_root)

            for idx, upload in enumerate(files):
                display_name = _sanitize_filename(upload.filename, idx + 1)
                slot_dir = tmp_root_path / f"f_{idx}"
                slot_dir.mkdir(parents=True, exist_ok=True)
                temp_path = slot_dir / display_name

                bytes_written = 0
                exceeded_limit = False

                try:
                    with open(temp_path, "wb") as out_fh:
                        while True:
                            chunk = await upload.read(chunk_bytes)
                            if not chunk:
                                break
                            bytes_written += len(chunk)
                            if bytes_written > max_file_bytes:
                                exceeded_limit = True
                                break
                            out_fh.write(chunk)
                finally:
                    await upload.close()
                    closed_indices.add(idx)

                if exceeded_limit:
                    try:
                        temp_path.unlink(missing_ok=True)
                        shutil.rmtree(slot_dir, ignore_errors=True)
                    except OSError:
                        pass

                    msg = (
                        f"File '{display_name}' exceeds maximum allowed upload size "
                        f"of {max_file_bytes} bytes."
                    )
                    details = {
                        "reason_code": "FILE_TOO_LARGE",
                        "max_bytes": max_file_bytes,
                        "observed_bytes": bytes_written,
                    }
                    await run_in_threadpool(
                        record_rejected_audit,
                        session_factory,
                        batch_id=batch_id,
                        source_path=display_name,
                        reason_code="FILE_TOO_LARGE",
                        message=msg,
                        details=details,
                    )
                    rejected += 1
                    results.append(
                        {
                            "filename": display_name,
                            "status": "REJECTED",
                            "reason_code": "FILE_TOO_LARGE",
                            "message": msg,
                            "sop_uid": None,
                            "study_uid": None,
                            "object_key": None,
                            "sha256": None,
                            "file_size": bytes_written,
                            "metadata_updated": False,
                        }
                    )
                    continue

                try:
                    ingest_res = await run_in_threadpool(
                        ingest_file,
                        temp_path,
                        batch_id,
                        session_factory=session_factory,
                        storage_service=storage_service,
                        update_policy=policy,
                    )
                finally:
                    temp_path.unlink(missing_ok=True)
                    shutil.rmtree(slot_dir, ignore_errors=True)

                if ingest_res.status == "STORED":
                    stored += 1
                elif ingest_res.status == "DUPLICATE":
                    duplicate += 1
                elif ingest_res.status == "CONFLICT":
                    conflict += 1
                elif ingest_res.status == "REJECTED":
                    rejected += 1
                else:
                    failed += 1

                if ingest_res.metadata_updated:
                    metadata_updated += 1

                results.append(
                    {
                        "filename": display_name,
                        "status": ingest_res.status,
                        "reason_code": ingest_res.reason_code,
                        "message": ingest_res.message,
                        "sop_uid": ingest_res.sop_uid,
                        "study_uid": ingest_res.study_uid,
                        "object_key": ingest_res.object_key,
                        "sha256": ingest_res.sha256,
                        "file_size": ingest_res.file_size,
                        "metadata_updated": ingest_res.metadata_updated,
                    }
                )

        processed = len(results)
        http_status = _select_http_status(
            processed=processed,
            stored=stored,
            duplicate=duplicate,
            conflict=conflict,
            rejected=rejected,
            failed=failed,
        )

        return JSONResponse(
            status_code=http_status,
            content={
                "batch_id": str(batch_id),
                "update_policy": policy.value,
                "summary": {
                    "processed": processed,
                    "stored": stored,
                    "duplicate": duplicate,
                    "conflict": conflict,
                    "rejected": rejected,
                    "failed": failed,
                    "metadata_updated": metadata_updated,
                },
                "results": results,
            },
        )
    finally:
        for idx, upload in enumerate(files):
            if idx not in closed_indices:
                await upload.close()
