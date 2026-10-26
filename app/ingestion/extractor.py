from dataclasses import dataclass, field
from typing import Any
from pydicom.dataset import Dataset
from pydicom.multival import MultiValue
from pydicom.tag import Tag
from app.ingestion.reader import DicomReadError

TAG_MAP: dict[str, tuple[Tag, str]] = {
    "specific_character_set": (Tag(0x0008, 0x0005), "SpecificCharacterSet"),
    "sop_class_uid": (Tag(0x0008, 0x0016), "SOPClassUID"),
    "sop_uid": (Tag(0x0008, 0x0018), "SOPInstanceUID"),
    "study_date": (Tag(0x0008, 0x0020), "StudyDate"),
    "study_time": (Tag(0x0008, 0x0030), "StudyTime"),
    "accession_number": (Tag(0x0008, 0x0050), "AccessionNumber"),
    "modality": (Tag(0x0008, 0x0060), "Modality"),
    "study_description": (Tag(0x0008, 0x1030), "StudyDescription"),
    "series_description": (Tag(0x0008, 0x103E), "SeriesDescription"),
    "patient_name": (Tag(0x0010, 0x0010), "PatientName"),
    "patient_id": (Tag(0x0010, 0x0020), "PatientID"),
    "issuer": (Tag(0x0010, 0x0021), "IssuerOfPatientID"),
    "birth_date": (Tag(0x0010, 0x0030), "PatientBirthDate"),
    "sex": (Tag(0x0010, 0x0040), "PatientSex"),
    "study_uid": (Tag(0x0020, 0x000D), "StudyInstanceUID"),
    "series_uid": (Tag(0x0020, 0x000E), "SeriesInstanceUID"),
    "series_number": (Tag(0x0020, 0x0011), "SeriesNumber"),
    "instance_number": (Tag(0x0020, 0x0013), "InstanceNumber"),
}


@dataclass(frozen=True)
class RawDicomData:
    specific_character_set: Any = None
    sop_class_uid: Any = None
    sop_uid: Any = None
    study_date: Any = None
    study_time: Any = None
    accession_number: Any = None
    modality: Any = None
    study_description: Any = None
    series_description: Any = None
    patient_name: Any = None
    patient_id: Any = None
    issuer: Any = None
    birth_date: Any = None
    sex: Any = None
    study_uid: Any = None
    series_uid: Any = None
    series_number: Any = None
    instance_number: Any = None
    # Các tag chứa ký tự ngoài ASCII khi vắng (0008,0005)
    undeclared_non_ascii_tags: list[str] = field(default_factory=list)


def _has_charset_declared(raw_cs: Any) -> bool:
    if raw_cs is None:
        return False
    if isinstance(raw_cs, MultiValue | list | tuple):
        return any(str(item).strip() != "" for item in raw_cs)
    return str(raw_cs).strip() != ""


def _contains_non_ascii(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, MultiValue | list | tuple):
        return any(_contains_non_ascii(v) for v in val)
    text_val = str(val)
    return not text_val.isascii()


def extract_raw_data(ds: Dataset) -> RawDicomData:
    """Extract only the 18 allowed tags from Dataset into RawDicomData."""
    extracted: dict[str, Any] = {}
    undeclared_non_ascii_tags: list[str] = []

    # Giải mã và kiểm tra SpecificCharacterSet trước
    cs_tag, _ = TAG_MAP["specific_character_set"]
    try:
        cs_elem = ds.get(cs_tag)
        cs_val = cs_elem.value if cs_elem is not None else None
        # Ép pydicom kiểm tra tính hợp lệ của charset ngay lập tức
        _ = ds._character_set
    except (LookupError, UnicodeError, ValueError) as exc:
        raise DicomReadError(
            f"Unrecognized or invalid Specific Character Set: {exc}",
            detail=str(exc),
        ) from exc

    extracted["specific_character_set"] = cs_val
    charset_declared = _has_charset_declared(cs_val)

    for field_name, (tag, keyword) in TAG_MAP.items():
        if field_name == "specific_character_set":
            continue

        elem = ds.get(tag)
        if elem is None:
            extracted[field_name] = None
            continue

        try:
            val = elem.value
            # Với PersonName, truy cập str(val) để kích hoạt giải mã byte thành chuỗi
            if val is not None:
                _ = str(val)
        except UnicodeDecodeError as exc:
            if not charset_declared:
                undeclared_non_ascii_tags.append(f"{keyword} ({tag})")
                extracted[field_name] = None
                continue
            raise DicomReadError(
                f"Charset decode error in {keyword} ({tag}): {exc}",
                detail=str(exc),
            ) from exc
        except (LookupError, ValueError, TypeError) as exc:
            # Lưu ý: nếu IS chứa chữ cái (VD: "ABC"), pydicom có thể ném ValueError khi đọc elem.value
            # Nếu lỗi do IS/DS sai định dạng số, giữ chuỗi thô để Normalizer bắt thành INVALID_VALUE
            if elem.VR in ("IS", "DS"):
                raw_bytes = getattr(elem, "_value", None)
                val = raw_bytes.decode("latin1", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)
            else:
                raise DicomReadError(
                    f"Error decoding tag {keyword} ({tag}): {exc}",
                    detail=str(exc),
                ) from exc

        extracted[field_name] = val

        if not charset_declared and _contains_non_ascii(val):
            undeclared_non_ascii_tags.append(f"{keyword} ({tag})")

    return RawDicomData(
        **extracted,
        undeclared_non_ascii_tags=undeclared_non_ascii_tags,
    )