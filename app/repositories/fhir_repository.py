"""SQLAlchemy 2.0 read-only repository for HL7 FHIR R4 queries.

Enforces N+1 prevention via ``selectinload`` + ``with_loader_criteria`` and
ensures ``Bundle.total`` and ``Bundle.entry`` consistency by filtering studies
through an ``EXISTS`` predicate requiring at least one ``stored`` instance.
"""

from __future__ import annotations

import re
import urllib.parse
import uuid
from datetime import date

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, selectinload, with_loader_criteria

from app.models.models import Instance, Patient, Series, Study
from app.services.fhir_mapper import DCM_MODALITY_SYSTEM, INTERNAL_ISSUER_PREFIX

_STRICT_DATE_REGEX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OID_PREFIX = "urn:oid:"


class FhirBadRequestError(ValueError):
    """Raised when a FHIR query parameter is syntactically or semantically invalid."""


def resolve_issuer_candidates(system: str) -> list[str]:
    """Resolve a FHIR Identifier.system URI back to candidate DB ``patient.issuer`` values."""
    if system == "":
        return [""]

    candidates: list[str] = []
    if system.startswith(INTERNAL_ISSUER_PREFIX):
        suffix = system[len(INTERNAL_ISSUER_PREFIX) :]
        if suffix:
            unquoted = urllib.parse.unquote(suffix)
            if unquoted:
                candidates.append(unquoted)
        if system not in candidates:
            candidates.append(system)
        return candidates

    if system.startswith(_OID_PREFIX):
        suffix = system[len(_OID_PREFIX) :]
        if suffix:
            candidates.append(suffix)
        if system not in candidates:
            candidates.append(system)
        return candidates

    return [system]


def parse_identifier_token(token: str) -> tuple[str | None, str | None, bool]:
    """Parse a FHIR token parameter for ``Patient.identifier``.

    Returns ``(system, value, has_pipe)``:
    - ``"value"`` -> ``(None, "value", False)``
    - ``"|value"`` -> ``("", "value", True)``
    - ``"system|value"`` -> ``("system", "value", True)``
    - ``"system|"`` -> ``("system", None, True)``
    """
    if token is None or token.strip() == "":
        raise FhirBadRequestError("Parameter 'identifier' must not be empty")

    if "|" not in token:
        return None, token.strip(), False

    if token.count("|") > 1:
        raise FhirBadRequestError(
            f"Invalid 'identifier' token {token!r}: multiple '|' separators are not allowed"
        )

    raw_system, raw_value = token.split("|", 1)
    system = raw_system.strip()
    value = raw_value.strip()

    if not system and not value:
        raise FhirBadRequestError(
            "Invalid 'identifier' token '|': must specify system, value, or both"
        )

    if not system:
        return "", value, True

    if not value:
        return system, None, True

    return system, value, True


def parse_patient_reference(ref: str) -> uuid.UUID:
    """Parse a FHIR patient reference accepting ``{uuid}`` or ``Patient/{uuid}``."""
    if ref is None or ref.strip() == "":
        raise FhirBadRequestError("Patient reference parameter must not be empty")

    cleaned = ref.strip()
    raw_uuid = (
        cleaned[len("Patient/") :] if cleaned.startswith("Patient/") else cleaned
    )
    if not raw_uuid:
        raise FhirBadRequestError(f"Invalid patient reference {ref!r}")

    try:
        return uuid.UUID(raw_uuid)
    except ValueError as exc:
        raise FhirBadRequestError(
            f"Invalid patient reference {ref!r}: expected UUID or 'Patient/{{uuid}}'"
        ) from exc


def parse_modality_token(token: str) -> str:
    """Parse a FHIR token parameter for ``ImagingStudy.modality``.

    Accepts ``"CT"`` or ``"http://dicom.nema.org/resources/ontology/DCM|CT"``.
    """
    if token is None or token.strip() == "":
        raise FhirBadRequestError("Parameter 'modality' must not be empty")

    cleaned = token.strip()
    if "|" not in cleaned:
        return cleaned

    if cleaned.count("|") > 1:
        raise FhirBadRequestError(
            f"Invalid 'modality' token {token!r}: multiple '|' separators are not allowed"
        )

    raw_system, raw_code = cleaned.split("|", 1)
    system = raw_system.strip()
    code = raw_code.strip()

    if system != DCM_MODALITY_SYSTEM:
        raise FhirBadRequestError(
            f"Unsupported 'modality' system {system!r}; expected '{DCM_MODALITY_SYSTEM}'"
        )
    if not code:
        raise FhirBadRequestError(
            f"Invalid 'modality' token {token!r}: modality code must not be empty"
        )
    return code


def parse_started_date(value: str) -> date:
    """Strictly parse a FHIR ``started`` date parameter in ``YYYY-MM-DD`` format."""
    if value is None or value.strip() == "":
        raise FhirBadRequestError("Parameter 'started' must not be empty")

    cleaned = value.strip()
    if len(cleaned) != 10 or not _STRICT_DATE_REGEX.match(cleaned):
        raise FhirBadRequestError(
            f"Invalid 'started' date {value!r}: expected strict YYYY-MM-DD format"
        )

    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise FhirBadRequestError(
            f"Invalid 'started' calendar date {value!r}: expected YYYY-MM-DD"
        ) from exc


def _has_stored_instance_predicate():
    """Return an EXISTS predicate verifying Study has at least one stored Instance."""
    return exists(
        select(1)
        .select_from(Series)
        .join(Instance, Instance.series_uid == Series.series_uid)
        .where(
            Series.study_uid == Study.study_uid,
            Instance.status == "stored",
        )
    )


class FhirRepository:
    """Read-only SQLAlchemy 2.0 repository for FHIR Patient and ImagingStudy."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_patient_by_id(self, patient_id: uuid.UUID) -> Patient | None:
        stmt = select(Patient).where(Patient.id == patient_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def search_patients(
        self,
        identifier: str | None = None,
        count: int = 50,
        offset: int = 0,
    ) -> tuple[list[Patient], int]:
        conditions = []
        if identifier is not None:
            system, value, has_pipe = parse_identifier_token(identifier)
            if not has_pipe:
                conditions.append(Patient.patient_id == value)
            else:
                if system == "":
                    conditions.append(Patient.issuer == "")
                elif system is not None:
                    candidates = resolve_issuer_candidates(system)
                    conditions.append(Patient.issuer.in_(candidates))

                if value is not None:
                    conditions.append(Patient.patient_id == value)

        count_stmt = select(func.count(Patient.id)).where(*conditions)
        total = int(self.session.execute(count_stmt).scalar_one())

        if count == 0 or total == 0:
            return [], total

        data_stmt = (
            select(Patient)
            .where(*conditions)
            .order_by(Patient.created_at.asc(), Patient.id.asc())
            .limit(count)
            .offset(offset)
        )
        patients = list(self.session.execute(data_stmt).scalars().all())
        return patients, total

    def get_available_study_by_uid(self, study_uid: str) -> Study | None:
        stmt = (
            select(Study)
            .where(
                Study.study_uid == study_uid,
                _has_stored_instance_predicate(),
            )
            .options(
                selectinload(Study.series).selectinload(Series.instances),
                with_loader_criteria(Instance, Instance.status == "stored"),
            )
            .execution_options(populate_existing=True)
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def search_available_studies(
        self,
        patient_uuid: uuid.UUID | None = None,
        modality: str | None = None,
        started_date: date | None = None,
        count: int = 50,
        offset: int = 0,
    ) -> tuple[list[Study], int]:
        conditions = [_has_stored_instance_predicate()]

        if patient_uuid is not None:
            conditions.append(Study.patient_fk == patient_uuid)

        if modality is not None:
            conditions.append(
                exists(
                    select(1)
                    .select_from(Series)
                    .join(Instance, Instance.series_uid == Series.series_uid)
                    .where(
                        Series.study_uid == Study.study_uid,
                        Series.modality == modality,
                        Instance.status == "stored",
                    )
                )
            )

        if started_date is not None:
            conditions.append(Study.study_date == started_date)

        count_stmt = select(func.count(Study.study_uid)).where(*conditions)
        total = int(self.session.execute(count_stmt).scalar_one())

        if count == 0 or total == 0:
            return [], total

        data_stmt = (
            select(Study)
            .where(*conditions)
            .order_by(Study.study_date.desc().nulls_last(), Study.study_uid.asc())
            .limit(count)
            .offset(offset)
            .options(
                selectinload(Study.series).selectinload(Series.instances),
                with_loader_criteria(Instance, Instance.status == "stored"),
            )
            .execution_options(populate_existing=True)
        )
        studies = list(self.session.execute(data_stmt).scalars().all())
        return studies, total
