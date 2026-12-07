"""FHIR R4 CapabilityStatement endpoint (/fhir/metadata)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.dependencies import get_fhir_mapper
from app.api.responses import FHIRJSONResponse
from app.services.fhir_mapper import FhirMappingService, serialize_fhir

router = APIRouter(prefix="/fhir", tags=["FHIR Metadata"])


@router.get("/metadata", response_class=FHIRJSONResponse)
def get_capability_statement(
    mapper: FhirMappingService = Depends(get_fhir_mapper),
) -> FHIRJSONResponse:
    """Return the HL7 FHIR R4 CapabilityStatement for this VNA server."""
    capability = mapper.build_capability_statement()
    return FHIRJSONResponse(content=serialize_fhir(capability))
