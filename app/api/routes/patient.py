"""HL7 FHIR R4 read-only Patient endpoints (/fhir/Patient)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.api.dependencies import get_db, get_fhir_mapper
from app.api.responses import (
    FHIRJSONResponse,
    FhirNotFoundError,
    build_pagination_links,
)
from app.repositories.fhir_repository import FhirRepository
from app.services.fhir_mapper import FhirMappingService, serialize_fhir

router = APIRouter(prefix="/fhir", tags=["FHIR Patient"])


@router.get("/Patient", response_class=FHIRJSONResponse)
def search_patients(
    request: Request,
    identifier: str | None = Query(default=None),
    count: int = Query(default=50, ge=0, le=100, alias="_count"),
    offset: int = Query(default=0, ge=0, alias="_offset"),
    db: Session = Depends(get_db),
    mapper: FhirMappingService = Depends(get_fhir_mapper),
) -> FHIRJSONResponse:
    """Search Patient resources by optional FHIR identifier token with pagination."""
    repo = FhirRepository(db)
    patients, total = repo.search_patients(
        identifier=identifier,
        count=count,
        offset=offset,
    )
    fhir_patients = [mapper.map_patient(p) for p in patients]

    self_url, next_url, prev_url = build_pagination_links(
        request=request,
        total=total,
        count=count,
        offset=offset,
    )
    base_resource_url = str(request.url.replace(query=""))
    bundle = mapper.build_searchset_bundle(
        resources=fhir_patients,
        total=total,
        self_url=self_url,
        base_resource_url=base_resource_url,
        next_url=next_url,
        prev_url=prev_url,
    )
    return FHIRJSONResponse(content=serialize_fhir(bundle))


@router.get("/Patient/{patient_id}", response_class=FHIRJSONResponse)
def read_patient(
    patient_id: str,
    db: Session = Depends(get_db),
    mapper: FhirMappingService = Depends(get_fhir_mapper),
) -> FHIRJSONResponse:
    """Read a single FHIR Patient resource by its UUID."""
    try:
        patient_uuid = uuid.UUID(patient_id)
    except ValueError as exc:
        raise FhirNotFoundError(f"Patient '{patient_id}' not found") from exc

    repo = FhirRepository(db)
    patient = repo.get_patient_by_id(patient_uuid)
    if patient is None:
        raise FhirNotFoundError(f"Patient '{patient_id}' not found")

    return FHIRJSONResponse(content=serialize_fhir(mapper.map_patient(patient)))
