import re
from dataclasses import dataclass
from app.ingestion.extractor import RawDicomData
from app.ingestion.normalizer import (
    NormalizedDicomData,
    ValidationIssue,
    normalize_da,
    normalize_is,
    normalize_person_name,
    normalize_sex,
    normalize_string,
    normalize_tm,
)

# Thứ tự ưu tiên xác định theo Mục 4.1
REASON_PRIORITY: list[str] = [
    "CHARSET_UNDECLARED",
    "MISSING_KEYS",
    "INVALID_UID",
    "INVALID_VALUE",
    "VALUE_TOO_LONG",
]

# UID chỉ gồm chữ số và dấu chấm, không bắt đầu/kết thúc bằng dấu chấm, tối đa 64 ký tự
_UID_CHARS_REGEX = re.compile(r"^[0-9.]+$")

LENGTH_LIMITS: list[tuple[str, str, int]] = [
    ("patient_id", "PatientID (0010,0020)", 64),
    ("issuer", "IssuerOfPatientID (0010,0021)", 64),
    ("name_raw", "PatientName (0010,0010) [name_raw]", 200),
    ("family_name", "PatientName (0010,0010) [family_name]", 64),
    ("given_name", "PatientName (0010,0010) [given_name]", 64),
    ("accession_number", "AccessionNumber (0008,0050)", 16),
    ("study_description", "StudyDescription (0008,1030)", 64),
    ("series_description", "SeriesDescription (0008,103E)", 64),
    ("modality", "Modality (0008,0060)", 16),
]

UID_FIELDS: list[tuple[str, str]] = [
    ("study_uid", "StudyInstanceUID (0020,000D)"),
    ("series_uid", "SeriesInstanceUID (0020,000E)"),
    ("sop_uid", "SOPInstanceUID (0008,0018)"),
    ("sop_class_uid", "SOPClassUID (0008,0016)"),
]

REQUIRED_KEYS: list[tuple[str, str]] = [
    ("patient_id", "PatientID (0010,0020)"),
    ("study_uid", "StudyInstanceUID (0020,000D)"),
    ("series_uid", "SeriesInstanceUID (0020,000E)"),
    ("sop_uid", "SOPInstanceUID (0008,0018)"),
    ("sop_class_uid", "SOPClassUID (0008,0016)"),
    ("modality", "Modality (0008,0060)"),
]


@dataclass(frozen=True)
class ValidationOutcome:
    is_valid: bool
    normalized: NormalizedDicomData
    reason_code: str | None
    issues: list[ValidationIssue]

    def to_audit_details(self) -> dict:
        return {
            "reason_code": self.reason_code,
            "issues": [
                {
                    "category": issue.category,
                    "tag": issue.tag_name,
                    "detail": issue.detail,
                }
                for issue in self.issues
            ],
        }


def _validate_uid(value: str | None, tag_label: str, issues: list[ValidationIssue]) -> None:
    if value is None:
        return
    if (
        len(value) > 64
        or not _UID_CHARS_REGEX.match(value)
        or value.startswith(".")
        or value.endswith(".")
        or ".." in value
        or any(len(comp) > 1 and comp.startswith("0") for comp in value.split("."))
    ):
        issues.append(
            ValidationIssue(
                category="INVALID_UID",
                tag_name=tag_label,
                detail=f"{tag_label}: invalid UID {value!r} (len={len(value)})",
            )
        )


def normalize_and_validate(raw: RawDicomData) -> ValidationOutcome:
    issues: list[ValidationIssue] = []

    # 1. Kiểm tra CHARSET_UNDECLARED từ bước trích xuất
    for tag_label in raw.undeclared_non_ascii_tags:
        issues.append(
            ValidationIssue(
                category="CHARSET_UNDECLARED",
                tag_name=tag_label,
                detail=f"{tag_label}: contains non-ASCII characters without SpecificCharacterSet (0008,0005)",
            )
        )

    # 2. Chuẩn hóa từng trường và thu thập lỗi INVALID_VALUE
    patient_id = normalize_string(raw.patient_id, "PatientID (0010,0020)", issues)
    issuer_opt = normalize_string(
        raw.issuer, "IssuerOfPatientID (0010,0021)", issues, empty_as_blank=True
    )
    issuer = issuer_opt if issuer_opt is not None else ""

    name_raw, family_name, given_name = normalize_person_name(
        raw.patient_name, "PatientName (0010,0010)", issues
    )
    birth_date = normalize_da(raw.birth_date, "PatientBirthDate (0010,0030)", issues)
    sex = normalize_sex(raw.sex, "PatientSex (0010,0040)", issues)

    study_uid = normalize_string(raw.study_uid, "StudyInstanceUID (0020,000D)", issues)
    study_date = normalize_da(raw.study_date, "StudyDate (0008,0020)", issues)
    study_time = normalize_tm(raw.study_time, "StudyTime (0008,0030)", issues)
    accession_number = normalize_string(raw.accession_number, "AccessionNumber (0008,0050)", issues)
    study_description = normalize_string(
        raw.study_description, "StudyDescription (0008,1030)", issues, forbid_backslash=False
    )

    series_uid = normalize_string(raw.series_uid, "SeriesInstanceUID (0020,000E)", issues)
    modality = normalize_string(raw.modality, "Modality (0008,0060)", issues)
    series_number = normalize_is(raw.series_number, "SeriesNumber (0020,0011)", issues)
    series_description = normalize_string(
        raw.series_description, "SeriesDescription (0008,103E)", issues, forbid_backslash=False
    )

    sop_uid = normalize_string(raw.sop_uid, "SOPInstanceUID (0008,0018)", issues)
    sop_class_uid = normalize_string(raw.sop_class_uid, "SOPClassUID (0008,0016)", issues)
    instance_number = normalize_is(raw.instance_number, "InstanceNumber (0020,0013)", issues)

    normalized = NormalizedDicomData(
        patient_id=patient_id,
        issuer=issuer,
        name_raw=name_raw,
        family_name=family_name,
        given_name=given_name,
        birth_date=birth_date,
        sex=sex,
        study_uid=study_uid,
        study_date=study_date,
        study_time=study_time,
        accession_number=accession_number,
        study_description=study_description,
        series_uid=series_uid,
        modality=modality,
        series_number=series_number,
        series_description=series_description,
        sop_uid=sop_uid,
        sop_class_uid=sop_class_uid,
        instance_number=instance_number,
    )

    # 3. Kiểm tra MISSING_KEYS (6 khóa bắt buộc sau khi chuẩn hóa)
    # không báo MISSING_KEYS nếu khóa có giá trị nhưng bị lỗi INVALID_VALUE do đa trị)
    invalid_value_tags = {
        issue.tag_name for issue in issues if issue.category == "INVALID_VALUE"
    }
    missing_labels: list[str] = []
    for attr_name, tag_label in REQUIRED_KEYS:
        val = getattr(normalized, attr_name)
        if (val is None or val == "") and tag_label not in invalid_value_tags:
            missing_labels.append(tag_label)

    if missing_labels:
        issues.append(
            ValidationIssue(
                category="MISSING_KEYS",
                tag_name=", ".join(missing_labels),
                detail=f"Missing required keys: {', '.join(missing_labels)}",
            )
        )

    # 4. Kiểm tra INVALID_UID (chỉ gồm chữ số và dấu chấm, <= 64 ký tự)
    for attr_name, tag_label in UID_FIELDS:
        _validate_uid(getattr(normalized, attr_name), tag_label, issues)

    # 5. Kiểm tra VALUE_TOO_LONG cho các cột chuỗi (ngoài UID đã kiểm ở bước 4)
    for attr_name, tag_label, max_len in LENGTH_LIMITS:
        val = getattr(normalized, attr_name)
        if val is not None and len(val) > max_len:
            issues.append(
                ValidationIssue(
                    category="VALUE_TOO_LONG",
                    tag_name=tag_label,
                    detail=f"{tag_label}: length {len(val)} exceeds limit {max_len}",
                )
            )

    if not issues:
        return ValidationOutcome(
            is_valid=True,
            normalized=normalized,
            reason_code=None,
            issues=[],
        )

    # Xác định reason_code theo thứ tự ưu tiên cố định
    present_categories = {issue.category for issue in issues}
    primary_reason = next(
        code for code in REASON_PRIORITY if code in present_categories
    )

    # Sắp xếp danh sách issues theo thứ tự ưu tiên để output luôn tất định
    priority_rank = {code: idx for idx, code in enumerate(REASON_PRIORITY)}
    sorted_issues = sorted(issues, key=lambda x: priority_rank[x.category])

    return ValidationOutcome(
        is_valid=False,
        normalized=normalized,
        reason_code=primary_reason,
        issues=sorted_issues,
    )