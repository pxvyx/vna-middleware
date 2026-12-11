"""Read-only export of live HL7 FHIR R4 JSON samples from vna_dev via FastAPI TestClient,
plus OperationOutcome, synthetic edge cases, and negative validation cases.

Produces JSON artifacts under ``reports/fhir_samples/`` ready for HL7 FHIR Validator
verification in Week 12. Strictly read-only (HTTP GET only; performs zero DB mutations).
"""

from __future__ import annotations

import copy
import json
import re
import sys
import uuid
from datetime import date, time
from pathlib import Path
from typing import Any

# Ensure project root is importable when executed directly as a script
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.models.models import Instance, Patient, Series, Study
from app.services.fhir_mapper import FhirMappingService, serialize_fhir

OUTPUT_ROOT = PROJECT_ROOT / "reports" / "fhir_samples"
PATIENTS_DIR = OUTPUT_ROOT / "patients"
STUDIES_DIR = OUTPUT_ROOT / "imaging_studies"
SYNTHETIC_DIR = OUTPUT_ROOT / "synthetic_edge_cases"
NEGATIVE_DIR = OUTPUT_ROOT / "negative_cases"
BASE_URL = "http://localhost:8000"


def _safe_filename_component(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _fetch_json(
    client: TestClient,
    path: str,
    expected_status: int = 200,
) -> dict[str, Any]:
    resp = client.get(path)
    if resp.status_code != expected_status:
        raise RuntimeError(
            f"GET {path} returned HTTP {resp.status_code}, expected {expected_status}: "
            f"{resp.text[:300]}"
        )
    content_type = resp.headers.get("content-type", "")
    if "application/fhir+json" not in content_type:
        raise RuntimeError(
            f"GET {path} returned unexpected Content-Type: {content_type!r}"
        )
    return resp.json()


def _build_synthetic_edge_cases() -> dict[str, dict[str, Any]]:
    """Build in-memory synthetic FHIR R4 samples covering code branches outside TCIA."""
    mapper = FhirMappingService(default_timezone="+07:00")

    # 1. Vietnamese UTF-8 name + text issuer requiring percent-encoding
    patient_vn = Patient(
        id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        patient_id="VN-2026-0001",
        issuer="HOSP A",
        name_raw="Phạm^Xuân^Vỹ",
        family_name="Phạm",
        given_name="Xuân Vỹ",
        birth_date=date(1990, 5, 15),
        sex="M",
    )
    patient_vn_json = serialize_fhir(mapper.map_patient(patient_vn))

    # 2. OID issuer -> urn:oid:<issuer>
    patient_oid = Patient(
        id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        patient_id="OID-2026-0002",
        issuer="1.2.840.10008.1",
        name_raw="Nguyen^An",
        family_name="Nguyen",
        given_name="An",
        birth_date=date(1985, 8, 20),
        sex="F",
    )
    patient_oid_json = serialize_fhir(mapper.map_patient(patient_oid))

    # 3. Study with AccessionNumber (ACSN), CT + RTSTRUCT, started (+07:00), object-key
    study_uid = "1.2.826.0.1.3680043.8.498.20260411.100"
    series_ct_uid = "1.2.826.0.1.3680043.8.498.20260411.100.1"
    series_rt_uid = "1.2.826.0.1.3680043.8.498.20260411.100.2"
    sop_ct_uid = "1.2.826.0.1.3680043.8.498.20260411.100.1.1"
    sop_rt_uid = "1.2.826.0.1.3680043.8.498.20260411.100.2.1"

    ct_instance = Instance(
        sop_uid=sop_ct_uid,
        series_uid=series_ct_uid,
        sop_class_uid="1.2.840.10008.5.1.4.1.1.2",  # CT Image Storage
        instance_number=1,
        object_key=f"{study_uid}/{series_ct_uid}/{sop_ct_uid}.dcm",
        sha256="a" * 64,
        file_size=524288,
        status="stored",
    )
    rt_instance = Instance(
        sop_uid=sop_rt_uid,
        series_uid=series_rt_uid,
        sop_class_uid="1.2.840.10008.5.1.4.1.1.481.3",  # RT Structure Set Storage
        instance_number=1,
        object_key=f"{study_uid}/{series_rt_uid}/{sop_rt_uid}.dcm",
        sha256="b" * 64,
        file_size=131072,
        status="stored",
    )

    series_ct = Series(
        series_uid=series_ct_uid,
        study_uid=study_uid,
        modality="CT",
        series_number=1,
        description="Chest CT 2.5mm",
        instances=[ct_instance],
    )
    series_rt = Series(
        series_uid=series_rt_uid,
        study_uid=study_uid,
        modality="RTSTRUCT",
        series_number=2,
        description="Lung Tumor Contours",
        instances=[rt_instance],
    )

    study = Study(
        study_uid=study_uid,
        patient_fk=patient_vn.id,
        study_date=date(2026, 4, 11),
        study_time=time(14, 30, 0),
        accession_number="ACC-2026-001",
        description="CT Chest with RTSTRUCT",
        series=[series_ct, series_rt],
    )
    study_json = serialize_fhir(mapper.map_imaging_study(study))

    return {
        "patient_vietnamese_issuer_text.json": patient_vn_json,
        "patient_issuer_oid.json": patient_oid_json,
        "study_with_accession_and_multimodality.json": study_json,
    }


def _build_negative_cases(
    base_patient: dict[str, Any],
    base_study: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Build 3 intentionally invalid FHIR R4 resources to prove validator sensitivity."""
    # 1. ImagingStudy missing mandatory 'status' field
    missing_status = copy.deepcopy(base_study)
    missing_status.pop("status", None)

    # 2. ImagingStudy using R5 CodeableConcept for series[0].modality instead of R4 Coding
    r5_modality = copy.deepcopy(base_study)
    orig_modality = r5_modality["series"][0]["modality"]
    r5_modality["series"][0]["modality"] = {"coding": [orig_modality]}

    # 3. Patient with raw non-URI identifier.system
    non_uri_issuer = copy.deepcopy(base_patient)
    non_uri_issuer["identifier"][0]["system"] = "HOSP_A"

    return {
        "invalid_missing_status_study.json": missing_status,
        "invalid_r5_modality_coding_study.json": r5_modality,
        "invalid_non_uri_issuer_patient.json": non_uri_issuer,
    }


def export_fhir_samples() -> None:
    PATIENTS_DIR.mkdir(parents=True, exist_ok=True)
    STUDIES_DIR.mkdir(parents=True, exist_ok=True)
    SYNTHETIC_DIR.mkdir(parents=True, exist_ok=True)
    NEGATIVE_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Exporting read-only FHIR R4 samples from database '{config.DB_NAME}'...")

    with TestClient(app, base_url=BASE_URL) as client:
        # 1. CapabilityStatement (/fhir/metadata)
        capability = _fetch_json(client, "/fhir/metadata")
        _write_json(OUTPUT_ROOT / "capability_statement.json", capability)

        # 2. Patient Bundle + individual Read GET /fhir/Patient/{id}
        patients_bundle = _fetch_json(client, "/fhir/Patient")
        _write_json(OUTPUT_ROOT / "patients_bundle.json", patients_bundle)

        patient_entries = patients_bundle.get("entry", [])
        patient_id_by_uuid: dict[str, str] = {}
        exported_patients: list[dict[str, Any]] = []

        for entry in patient_entries:
            res = entry["resource"]
            p_uuid = res["id"]
            patient_detail = _fetch_json(client, f"/fhir/Patient/{p_uuid}")
            mrn = patient_detail["identifier"][0]["value"]
            patient_id_by_uuid[p_uuid] = mrn
            exported_patients.append(patient_detail)

            fname = f"patient_{_safe_filename_component(mrn)}.json"
            _write_json(PATIENTS_DIR / fname, patient_detail)

        # 3. ImagingStudy Bundle + individual Read GET /fhir/ImagingStudy/{study_uid}
        studies_bundle = _fetch_json(client, "/fhir/ImagingStudy")
        _write_json(OUTPUT_ROOT / "imaging_studies_bundle.json", studies_bundle)

        study_entries = studies_bundle.get("entry", [])
        exported_studies: list[dict[str, Any]] = []
        total_series = 0
        total_instances = 0
        modalities_by_mrn: dict[str, set[str]] = {}

        for entry in study_entries:
            res = entry["resource"]
            study_uid = res["id"]
            study_detail = _fetch_json(client, f"/fhir/ImagingStudy/{study_uid}")
            exported_studies.append(study_detail)

            fname = f"study_{_safe_filename_component(study_uid)}.json"
            _write_json(STUDIES_DIR / fname, study_detail)

            total_series += study_detail.get("numberOfSeries", 0)
            total_instances += study_detail.get("numberOfInstances", 0)

            subject_ref = study_detail["subject"]["reference"]
            p_uuid = subject_ref.removeprefix("Patient/")
            mrn = patient_id_by_uuid.get(p_uuid, p_uuid)
            study_mods = {m["code"] for m in study_detail.get("modality", [])}
            modalities_by_mrn.setdefault(mrn, set()).update(study_mods)

        # 4. RTSTRUCT filtered ImagingStudy Bundle
        rtstruct_bundle = _fetch_json(client, "/fhir/ImagingStudy?modality=RTSTRUCT")
        _write_json(
            OUTPUT_ROOT / "imaging_studies_rtstruct_bundle.json",
            rtstruct_bundle,
        )

        # 5. OperationOutcome samples (404 and 400)
        outcome_404 = _fetch_json(
            client,
            "/fhir/Patient/00000000-0000-0000-0000-000000000000",
            expected_status=404,
        )
        _write_json(OUTPUT_ROOT / "operation_outcome_404.json", outcome_404)

        outcome_400 = _fetch_json(
            client,
            "/fhir/Patient?_count=-1",
            expected_status=400,
        )
        _write_json(OUTPUT_ROOT / "operation_outcome_400.json", outcome_400)

    # 6. Synthetic edge cases (in-memory only, zero DB interaction)
    synthetic_cases = _build_synthetic_edge_cases()
    for fname, payload in synthetic_cases.items():
        _write_json(SYNTHETIC_DIR / fname, payload)

    # 7. Negative cases (intentionally invalid FHIR R4)
    negative_cases = _build_negative_cases(
        base_patient=synthetic_cases["patient_vietnamese_issuer_text.json"],
        base_study=synthetic_cases["study_with_accession_and_multimodality.json"],
    )
    for fname, payload in negative_cases.items():
        _write_json(NEGATIVE_DIR / fname, payload)

    # Print verification summary
    print("\n=== FHIR R4 SAMPLE EXPORT SUMMARY ===")
    print(f"Output directory          : {OUTPUT_ROOT}")
    print(f"CapabilityStatement       : fhirVersion={capability.get('fhirVersion')}")
    print(
        f"Patients exported         : {len(exported_patients)} "
        f"(Bundle.total={patients_bundle.get('total')})"
    )
    print(
        f"ImagingStudies exported   : {len(exported_studies)} "
        f"(Bundle.total={studies_bundle.get('total')})"
    )
    print(f"Total Series across files : {total_series}")
    print(f"Total Instances exported  : {total_instances}")
    print(
        f"RTSTRUCT Bundle matches   : {rtstruct_bundle.get('total')} study(ies)"
    )
    print(
        f"OperationOutcome samples  : 2 (404={outcome_404.get('resourceType')}, "
        f"400={outcome_400.get('resourceType')})"
    )
    print(f"Synthetic edge cases      : {len(synthetic_cases)}")
    print(f"Negative test cases       : {len(negative_cases)}")

    print("\n--- Per-Patient Modality Coverage ---")
    for mrn in sorted(modalities_by_mrn):
        mods = ", ".join(sorted(modalities_by_mrn[mrn]))
        print(f"  {mrn:<20s} -> [{mods}]")

    hm_mods = modalities_by_mrn.get("100_HM10395", set())
    has_ct_and_rt = {"CT", "RTSTRUCT"}.issubset(hm_mods)
    print(
        f"\nMulti-modality check (100_HM10395 has CT + RTSTRUCT): "
        f"{'PASS' if has_ct_and_rt else 'FAIL'} ({sorted(hm_mods)})"
    )
    if not has_ct_and_rt:
        raise RuntimeError(
            f"Expected patient 100_HM10395 to contain CT and RTSTRUCT, found {sorted(hm_mods)}"
        )


if __name__ == "__main__":
    export_fhir_samples()
