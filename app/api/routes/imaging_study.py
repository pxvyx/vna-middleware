"""HL7 FHIR R4 read-only ImagingStudy endpoints (/fhir/ImagingStudy)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.api.dependencies import get_db, get_fhir_mapper
from app.api.responses import (
    FHIRJSONResponse,
    FhirBadRequestError,
    FhirNotFoundError,
    build_pagination_links,
)
from app.repositories.fhir_repository import (
    FhirRepository,
    parse_modality_token,
    parse_patient_reference,
    parse_started_date,
)
from app.services.fhir_mapper import (
    FhirMappingService,
    StudyNotAvailableError,
    serialize_fhir,
)

router = APIRouter(prefix="/fhir", tags=["FHIR ImagingStudy"])


@router.get("/ImagingStudy", response_class=FHIRJSONResponse)
def search_imaging_studies(
    request: Request,
    subject: str | None = Query(default=None),
    patient: str | None = Query(default=None),
    modality: str | None = Query(default=None),
    started: str | None = Query(default=None),
    count: int = Query(default=50, ge=0, le=100, alias="_count"),
    offset: int = Query(default=0, ge=0, alias="_offset"),
    db: Session = Depends(get_db),
    mapper: FhirMappingService = Depends(get_fhir_mapper),
) -> FHIRJSONResponse:
    """Search available ImagingStudy resources (with stored instances) with pagination."""
    subject_uuid = (
        parse_patient_reference(subject) if subject is not None else None
    )
    patient_uuid_param = (
        parse_patient_reference(patient) if patient is not None else None
    )
    if (
        subject_uuid is not None
        and patient_uuid_param is not None
        and subject_uuid != patient_uuid_param
    ):
        raise FhirBadRequestError(
            "Conflicting 'subject' and 'patient' parameters resolve to different Patient IDs"
        )
    resolved_patient_uuid = subject_uuid or patient_uuid_param

    resolved_modality = (
        parse_modality_token(modality) if modality is not None else None
    )
    resolved_started = (
        parse_started_date(started) if started is not None else None
    )

    repo = FhirRepository(db)
    studies, total = repo.search_available_studies(
        patient_uuid=resolved_patient_uuid,
        modality=resolved_modality,
        started_date=resolved_started,
        count=count,
        offset=offset,
    )
    fhir_studies = [mapper.map_imaging_study(st) for st in studies]

    self_url, next_url, prev_url = build_pagination_links(
        request=request,
        total=total,
        count=count,
        offset=offset,
    )
    base_resource_url = str(request.url.replace(query=""))
    bundle = mapper.build_searchset_bundle(
        resources=fhir_studies,
        total=total,
        self_url=self_url,
        base_resource_url=base_resource_url,
        next_url=next_url,
        prev_url=prev_url,
    )
    return FHIRJSONResponse(content=serialize_fhir(bundle))


@router.get("/ImagingStudy/{study_uid}", response_class=FHIRJSONResponse)
def read_imaging_study(
    study_uid: str,
    db: Session = Depends(get_db),
    mapper: FhirMappingService = Depends(get_fhir_mapper),
) -> FHIRJSONResponse:
    """Read a single available FHIR ImagingStudy resource by Study Instance UID."""
    repo = FhirRepository(db)
    study = repo.get_available_study_by_uid(study_uid)
    if study is None:
        raise FhirNotFoundError(f"ImagingStudy '{study_uid}' not found")

    try:
        fhir_study = mapper.map_imaging_study(study)
    except StudyNotAvailableError as exc:
        raise FhirNotFoundError(f"ImagingStudy '{study_uid}' not found") from exc

    return FHIRJSONResponse(content=serialize_fhir(fhir_study))
