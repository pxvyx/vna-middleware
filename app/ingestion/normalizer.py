import re
from dataclasses import dataclass
from datetime import date, time
from typing import Any
from pydicom.multival import MultiValue
from pydicom.valuerep import PersonName

PG_INT32_MIN = -2_147_483_648
PG_INT32_MAX = 2_147_483_647

_TM_REGEX = re.compile(
    r"^(?P<hh>\d{2})(?:(?P<mm>\d{2})(?:(?P<ss>\d{2})(?:\.(?P<frac>\d{1,6}))?)?)?$"
)


@dataclass(frozen=True)
class ValidationIssue:
    category: str  # CHARSET_UNDECLARED | MISSING_KEYS | INVALID_UID | INVALID_VALUE | VALUE_TOO_LONG
    tag_name: str
    detail: str


@dataclass(frozen=True)
class NormalizedDicomData:
    patient_id: str | None
    issuer: str
    name_raw: str | None
    family_name: str | None
    given_name: str | None
    birth_date: date | None
    sex: str | None
    study_uid: str | None
    study_date: date | None
    study_time: time | None
    accession_number: str | None
    study_description: str | None
    series_uid: str | None
    modality: str | None
    series_number: int | None
    series_description: str | None
    sop_uid: str | None
    sop_class_uid: str | None
    instance_number: int | None


def strip_and_nullify(value: str | None, *, empty_as_blank: bool = False) -> str | None:
    """Strip whitespace and NUL padding. Return None (or '' if empty_as_blank) when empty."""
    if value is None:
        return "" if empty_as_blank else None
    cleaned = value.strip(" \t\r\n\x00")
    if cleaned == "":
        return "" if empty_as_blank else None
    return cleaned


def _ensure_single_value(raw_val: Any, tag_label: str, issues: list[ValidationIssue]) -> Any:
    """Reject MultiValue or list/tuple on single-valued tags (VM=1)."""
    if raw_val is None:
        return None
    if isinstance(raw_val, MultiValue | list | tuple):
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: multi-valued {list(raw_val)!r} not allowed",
            )
        )
        return None
    return raw_val


def normalize_string(
    raw_val: Any,
    tag_label: str,
    issues: list[ValidationIssue],
    *,
    empty_as_blank: bool = False,
    forbid_backslash: bool = True,
) -> str | None:
    val = _ensure_single_value(raw_val, tag_label, issues)
    if val is None:
        return "" if empty_as_blank else None
    text_val = str(val)
    if forbid_backslash and "\\" in text_val:
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: contains multiple values separated by backslash ({text_val!r})",
            )
        )
        return "" if empty_as_blank else None
    return strip_and_nullify(text_val, empty_as_blank=empty_as_blank)


def normalize_person_name(
    raw_val: Any,
    tag_label: str,
    issues: list[ValidationIssue],
) -> tuple[str | None, str | None, str | None]:
    """Return (name_raw, family_name, given_name) from DICOM PN."""
    val = _ensure_single_value(raw_val, tag_label, issues)
    if val is None:
        return None, None, None

    pn = val if isinstance(val, PersonName) else PersonName(str(val))
    full_str = str(pn)
    if "\\" in full_str:
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: multiple person names not allowed ({full_str!r})",
            )
        )
        return None, None, None

    name_raw = strip_and_nullify(full_str)
    if name_raw is None:
        return None, None, None

    # Chỉ lấy nhóm ký tự đầu tiên (alphabetic component group) trước dấu '=' nếu có
    first_group = name_raw.split("=")[0]
    parts = first_group.split("^")
    family_raw = parts[0] if len(parts) >= 1 else None
    given_raw = parts[1] if len(parts) >= 2 else None
    middle_raw = parts[2] if len(parts) >= 3 else None

    family_name = strip_and_nullify(family_raw)
    given = strip_and_nullify(given_raw)
    middle = strip_and_nullify(middle_raw)

    if given and middle:
        given_name = f"{given} {middle}"
    elif given:
        given_name = given
    elif middle:
        given_name = middle
    else:
        given_name = None

    return name_raw, family_name, given_name


def normalize_da(raw_val: Any, tag_label: str, issues: list[ValidationIssue]) -> date | None:
    """Normalize DICOM DA (YYYYMMDD) into datetime.date."""
    cleaned = normalize_string(raw_val, tag_label, issues)
    if cleaned is None:
        return None

    if len(cleaned) != 8 or not cleaned.isdigit():
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: invalid DA format {cleaned!r}",
            )
        )
        return None

    year = int(cleaned[0:4])
    month = int(cleaned[4:6])
    day = int(cleaned[6:8])
    try:
        return date(year, month, day)
    except ValueError as exc:
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: non-existent calendar date {cleaned!r} ({exc})",
            )
        )
        return None


def normalize_tm(raw_val: Any, tag_label: str, issues: list[ValidationIssue]) -> time | None:
    """Normalize DICOM TM (HH, HHMM, HHMMSS, HHMMSS.FFFFFF) into datetime.time."""
    cleaned = normalize_string(raw_val, tag_label, issues)
    if cleaned is None:
        return None

    match = _TM_REGEX.match(cleaned)
    if not match:
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: invalid TM format {cleaned!r}",
            )
        )
        return None

    hh = int(match.group("hh"))
    mm = int(match.group("mm") or "0")
    ss = int(match.group("ss") or "0")
    frac = match.group("frac")
    microsecond = int(frac.ljust(6, "0")) if frac else 0

    try:
        return time(hour=hh, minute=mm, second=ss, microsecond=microsecond)
    except ValueError as exc:
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: out-of-range time {cleaned!r} ({exc})",
            )
        )
        return None


def normalize_sex(raw_val: Any, tag_label: str, issues: list[ValidationIssue]) -> str | None:
    cleaned = normalize_string(raw_val, tag_label, issues)
    if cleaned is None:
        return None
    if cleaned not in ("M", "F", "O"):
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: invalid sex value {cleaned!r} (expected M, F, or O)",
            )
        )
        return None
    return cleaned


def normalize_is(raw_val: Any, tag_label: str, issues: list[ValidationIssue]) -> int | None:
    """Normalize DICOM IS into 32-bit signed integer."""
    cleaned = normalize_string(raw_val, tag_label, issues)
    if cleaned is None:
        return None

    if not re.match(r"^[+-]?\d+$", cleaned):
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: invalid integer string {cleaned!r}",
            )
        )
        return None

    val = int(cleaned)
    if not (PG_INT32_MIN <= val <= PG_INT32_MAX):
        issues.append(
            ValidationIssue(
                category="INVALID_VALUE",
                tag_name=tag_label,
                detail=f"{tag_label}: integer {val} out of 32-bit range",
            )
        )
        return None
    return val