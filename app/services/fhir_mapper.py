"""Pure mapping service from SQLAlchemy ORM models to HL7 FHIR R4 (R4B) models.

This module performs no database queries and has no HTTP/FastAPI dependency.
All FHIR models are strictly imported from ``fhir.resources.R4B.*`` to preserve
HL7 FHIR R4 (v4.0.1) structural compatibility on Pydantic v2.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from fhir.resources.R4B.bundle import (
    Bundle as R4BBundle,
    BundleEntry,
    BundleEntrySearch,
    BundleLink,
)
from fhir.resources.R4B.capabilitystatement import (
    CapabilityStatement as R4BCapabilityStatement,
    CapabilityStatementImplementation,
    CapabilityStatementRest,
    CapabilityStatementRestResource,
    CapabilityStatementRestResourceInteraction,
    CapabilityStatementRestResourceSearchParam,
    CapabilityStatementSoftware,
)
from fhir.resources.R4B.codeableconcept import CodeableConcept
from fhir.resources.R4B.coding import Coding
from fhir.resources.R4B.extension import Extension
from fhir.resources.R4B.humanname import HumanName
from fhir.resources.R4B.identifier import Identifier
from fhir.resources.R4B.imagingstudy import (
    ImagingStudy as R4BImagingStudy,
    ImagingStudySeries,
    ImagingStudySeriesInstance,
)
from fhir.resources.R4B.operationoutcome import (
    OperationOutcome as R4BOperationOutcome,
    OperationOutcomeIssue,
)
from fhir.resources.R4B.patient import Patient as R4BPatient
from fhir.resources.R4B.reference import Reference

from app import config
from app.models.models import Instance, Patient, Series, Study

# Standard FHIR / DICOM terminology URI constants
DICOM_UID_SYSTEM = "urn:dicom:uid"
DCM_MODALITY_SYSTEM = "http://dicom.nema.org/resources/ontology/DCM"
RFC3986_SYSTEM = "urn:ietf:rfc:3986"
V2_0203_SYSTEM = "http://terminology.hl7.org/CodeSystem/v2-0203"
OBJECT_KEY_EXTENSION_URL = "http://vna.local/fhir/StructureDefinition/object-key"
INTERNAL_ISSUER_PREFIX = "urn:vna:issuer:"

_URI_REGEX = re.compile(r"^(?:https?://\S+|urn:\S+)$")
_OID_REGEX = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+$")

_DICOM_SEX_TO_FHIR_GENDER: dict[str, str] = {
    "M": "male",
    "F": "female",
    "O": "other",
}


class StudyNotAvailableError(Exception):
    """Raised when a Study has no stored instances available for FHIR exposure."""

    def __init__(self, study_uid: str) -> None:
        self.study_uid = study_uid
        super().__init__(f"Study '{study_uid}' has no stored instances available")


def normalize_issuer_system(issuer: str | None) -> str | None:
    """Normalize a DICOM Issuer of Patient ID into a valid FHIR Identifier.system URI."""
    if issuer is None:
        return None
    cleaned = issuer.strip()
    if not cleaned:
        return None
    if _URI_REGEX.match(cleaned):
        return cleaned
    if _OID_REGEX.match(cleaned):
        return f"urn:oid:{cleaned}"
    return f"{INTERNAL_ISSUER_PREFIX}{urllib.parse.quote(cleaned, safe='')}"


def serialize_fhir(resource: Any) -> dict[str, Any]:
    """Serialize a FHIR R4B Pydantic model to a clean JSON-compatible dict.

    Enforces FHIR ``resourceType`` aliases and omits ``None`` values to uphold
    the HL7 FHIR ``ele-1`` invariant.
    """
    return resource.model_dump(mode="json", by_alias=True, exclude_none=True)


def build_operation_outcome(
    severity: str,
    code: str,
    diagnostics: str,
) -> R4BOperationOutcome:
    """Build an HL7 FHIR R4 OperationOutcome with a single issue entry."""
    return R4BOperationOutcome(
        issue=[
            OperationOutcomeIssue(
                severity=severity,
                code=code,
                diagnostics=diagnostics,
            )
        ]
    )


def build_searchset_bundle(
    resources: Sequence[R4BPatient | R4BImagingStudy],
    total: int,
    self_url: str,
    base_resource_url: str,
    next_url: str | None = None,
    prev_url: str | None = None,
) -> R4BBundle:
    """Build an HL7 FHIR R4 searchset Bundle without empty entry lists."""
    links = [BundleLink(relation="self", url=self_url)]
    if next_url is not None:
        links.append(BundleLink(relation="next", url=next_url))
    if prev_url is not None:
        links.append(BundleLink(relation="previous", url=prev_url))

    base = base_resource_url.rstrip("/")
    entries: list[BundleEntry] | None = None
    if len(resources) > 0:
        entries = [
            BundleEntry(
                fullUrl=f"{base}/{res.id}",
                resource=res,
                search=BundleEntrySearch(mode="match"),
            )
            for res in resources
        ]

    return R4BBundle(
        type="searchset",
        total=total,
        link=links,
        entry=entries,
    )


def build_capability_statement(
    software_version: str = "1.0.0",
    implementation_url: str = "http://localhost:8000/fhir",
) -> R4BCapabilityStatement:
    """Build an HL7 FHIR R4 (v4.0.1) CapabilityStatement for the VNA middleware."""
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    patient_resource = CapabilityStatementRestResource(
        type="Patient",
        interaction=[
            CapabilityStatementRestResourceInteraction(code="read"),
            CapabilityStatementRestResourceInteraction(code="search-type"),
        ],
        searchParam=[
            CapabilityStatementRestResourceSearchParam(
                name="identifier",
                type="token",
            ),
        ],
    )

    imaging_study_resource = CapabilityStatementRestResource(
        type="ImagingStudy",
        interaction=[
            CapabilityStatementRestResourceInteraction(code="read"),
            CapabilityStatementRestResourceInteraction(code="search-type"),
        ],
        searchParam=[
            CapabilityStatementRestResourceSearchParam(
                name="subject",
                type="reference",
            ),
            CapabilityStatementRestResourceSearchParam(
                name="patient",
                type="reference",
            ),
            CapabilityStatementRestResourceSearchParam(
                name="modality",
                type="token",
            ),
            CapabilityStatementRestResourceSearchParam(
                name="started",
                type="date",
            ),
        ],
    )

    return R4BCapabilityStatement(
        status="active",
        date=now_iso,
        kind="instance",
        software=CapabilityStatementSoftware(
            name="VNA Middleware FHIR R4 Server",
            version=software_version,
        ),
        implementation=CapabilityStatementImplementation(
            description="VNA Middleware FHIR R4 Server",
            url=implementation_url,
        ),
        fhirVersion="4.0.1",
        format=["application/fhir+json", "json"],
        rest=[
            CapabilityStatementRest(
                mode="server",
                resource=[patient_resource, imaging_study_resource],
            )
        ],
    )


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _safe_unsigned_int(value: int | None) -> int | None:
    """Return value only if it is a valid FHIR unsignedInt (>= 0)."""
    if value is None or value < 0:
        return None
    return value


class FhirMappingService:
    """Stateless mapper converting VNA ORM entities into FHIR R4B resources."""

    def __init__(self, default_timezone: str = config.DEFAULT_TIMEZONE) -> None:
        self.default_timezone = default_timezone

    def map_patient(self, patient: Patient) -> R4BPatient:
        """Map a SQLAlchemy ``Patient`` entity to an HL7 FHIR R4 ``Patient``."""
        identifier_system = normalize_issuer_system(patient.issuer)
        identifiers = [
            Identifier(
                system=identifier_system,
                value=patient.patient_id,
            )
        ]

        family = _clean_optional_str(patient.family_name)
        given_str = _clean_optional_str(patient.given_name)
        name_raw = _clean_optional_str(patient.name_raw)

        names: list[HumanName] | None = None
        if family or given_str or name_raw:
            text_parts = [part for part in (family, given_str) if part]
            if text_parts:
                display_text: str | None = " ".join(text_parts)
            elif name_raw:
                raw_parts = [
                    p.strip()
                    for p in name_raw.split("=")[0].split("^")
                    if p.strip()
                ]
                display_text = " ".join(raw_parts) if raw_parts else None
            else:
                display_text = None

            given_list = [given_str] if given_str else None
            if family or given_list or display_text:
                names = [
                    HumanName(
                        family=family,
                        given=given_list,
                        text=display_text,
                    )
                ]

        gender = _DICOM_SEX_TO_FHIR_GENDER.get(patient.sex or "", "unknown")
        birth_date = (
            patient.birth_date.isoformat()
            if patient.birth_date is not None
            else None
        )

        return R4BPatient(
            id=str(patient.id),
            identifier=identifiers,
            name=names,
            gender=gender,
            birthDate=birth_date,
        )

    def map_imaging_study(self, study: Study) -> R4BImagingStudy:
        """Map a SQLAlchemy ``Study`` (with preloaded series/instances) to FHIR R4 ``ImagingStudy``."""
        filtered_series: list[tuple[Series, list[Instance]]] = []
        for s in study.series:
            stored_instances = [
                inst for inst in s.instances if inst.status == "stored"
            ]
            if stored_instances:
                stored_instances.sort(
                    key=lambda i: (
                        i.instance_number is None,
                        i.instance_number or 0,
                        i.sop_uid,
                    )
                )
                filtered_series.append((s, stored_instances))

        if not filtered_series:
            raise StudyNotAvailableError(study.study_uid)

        filtered_series.sort(
            key=lambda pair: (
                pair[0].series_number is None,
                pair[0].series_number or 0,
                pair[0].series_uid,
            )
        )

        identifiers: list[Identifier] = [
            Identifier(
                system=DICOM_UID_SYSTEM,
                value=f"urn:oid:{study.study_uid}",
            )
        ]
        accession_number = _clean_optional_str(study.accession_number)
        if accession_number is not None:
            identifiers.append(
                Identifier(
                    type=CodeableConcept(
                        coding=[
                            Coding(
                                system=V2_0203_SYSTEM,
                                code="ACSN",
                            )
                        ]
                    ),
                    value=accession_number,
                )
            )

        unique_modalities = sorted({s.modality for s, _ in filtered_series})
        study_modalities = [
            Coding(system=DCM_MODALITY_SYSTEM, code=mod)
            for mod in unique_modalities
        ]

        started: str | None = None
        if study.study_date is not None:
            if study.study_time is None:
                started = study.study_date.isoformat()
            else:
                started = (
                    f"{study.study_date.isoformat()}"
                    f"T{study.study_time.strftime('%H:%M:%S')}"
                    f"{self.default_timezone}"
                )

        fhir_series_list: list[ImagingStudySeries] = []
        total_instances = 0
        for s, insts in filtered_series:
            total_instances += len(insts)
            fhir_instances = [
                ImagingStudySeriesInstance(
                    uid=inst.sop_uid,
                    sopClass=Coding(
                        system=RFC3986_SYSTEM,
                        code=f"urn:oid:{inst.sop_class_uid}",
                    ),
                    number=_safe_unsigned_int(inst.instance_number),
                    extension=[
                        Extension(
                            url=OBJECT_KEY_EXTENSION_URL,
                            valueString=inst.object_key,
                        )
                    ],
                )
                for inst in insts
            ]
            fhir_series_list.append(
                ImagingStudySeries(
                    uid=s.series_uid,
                    number=_safe_unsigned_int(s.series_number),
                    modality=Coding(
                        system=DCM_MODALITY_SYSTEM,
                        code=s.modality,
                    ),
                    description=_clean_optional_str(s.description),
                    numberOfInstances=len(insts),
                    instance=fhir_instances,
                )
            )

        return R4BImagingStudy(
            id=study.study_uid,
            identifier=identifiers,
            status="available",
            modality=study_modalities,
            subject=Reference(reference=f"Patient/{study.patient_fk}"),
            started=started,
            numberOfSeries=len(fhir_series_list),
            numberOfInstances=total_instances,
            description=_clean_optional_str(study.description),
            series=fhir_series_list,
        )

    serialize_fhir = staticmethod(serialize_fhir)
    build_operation_outcome = staticmethod(build_operation_outcome)
    build_searchset_bundle = staticmethod(build_searchset_bundle)
    build_capability_statement = staticmethod(build_capability_statement)
