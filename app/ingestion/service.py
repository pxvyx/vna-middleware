import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app import config
from app.ingestion.audit import (
    record_conflict_audit,
    record_duplicate_audit,
    record_failed_audit,
    record_metadata_updated_audit,
    record_rejected_audit,
    record_stored_audit,
)
from app.ingestion.extractor import extract_raw_data
from app.ingestion.hashing import compute_file_sha256
from app.ingestion.normalizer import NormalizedDicomData
from app.ingestion.reader import DicomReader, ReaderError
from app.ingestion.validator import normalize_and_validate
from app.models.models import Instance, Patient, Series, Study
from app.services.storage import MinioService, generate_object_key


class MetadataUpdatePolicy(str, Enum):
    PRESERVE = "preserve"      # Giữ nguyên 100% dữ liệu cũ (First-wins)
    SUPPLEMENT = "supplement"  # MẶC ĐỊNH: Chỉ điền bổ sung vào các cột đang là NULL
    MERGE = "merge"            # Ghi đè có bảo vệ: Cập nhật nếu giá trị mới khác NULL và khác giá trị cũ


ResultStatus = Literal["STORED", "DUPLICATE", "CONFLICT", "FAILED", "REJECTED"]

_default_engine = None
_default_session_factory: sessionmaker[Session] | None = None


def get_default_session_factory() -> sessionmaker[Session]:
    global _default_engine, _default_session_factory
    if _default_session_factory is None:
        _default_engine = create_engine(config.SQLALCHEMY_DATABASE_URI, future=True)
        _default_session_factory = sessionmaker(
            bind=_default_engine, expire_on_commit=False
        )
    return _default_session_factory


@dataclass(frozen=True)
class IngestResult:
    """
    Kết quả nạp của một tệp DICOM đơn lẻ qua luồng xử lý 2 pha (ingest_file).

    Thuộc tính:
        status: Kết cục của tệp (STORED, DUPLICATE, CONFLICT, FAILED, REJECTED).
        reason_code: Mã nguyên nhân chi tiết nếu bị từ chối hoặc xung đột (vd: MISSING_KEYS, SHA256_MISMATCH).
        message: Thông báo tóm tắt trạng thái kết quả.
        details: Dữ liệu chi tiết bổ trợ (phục vụ ghi nhật ký kiểm toán ingestion_audit).
        sha256: Mã băm SHA-256 nội dung nhị phân của tệp.
        file_size: Dung lượng tệp tính bằng byte.
        sop_uid: SOP Instance UID trích xuất từ tệp DICOM.
        study_uid: Study Instance UID của nghiên cứu chứa tệp.
        object_key: Khóa định danh vật lý trên MinIO ({study_uid}/{series_uid}/{sop_uid}.dcm).
        metadata_updated: Cờ đánh dấu có thực thể cha (Patient/Study/Series) nào được cập nhật
                          siêu dữ liệu theo MetadataUpdatePolicy trong lần nạp này hay không.
    """
    status: ResultStatus
    reason_code: str | None = None
    message: str = ""
    details: dict[str, Any] | None = None
    sha256: str | None = None
    file_size: int | None = None
    sop_uid: str | None = None
    study_uid: str | None = None
    object_key: str | None = None
    metadata_updated: bool = False


class ParentMismatchError(Exception):
    def __init__(self, level: str, uid: str, existing_parent: str, incoming_parent: str):
        self.level = level
        self.uid = uid
        self.existing_parent = existing_parent
        self.incoming_parent = incoming_parent
        super().__init__(
            f"{level} {uid} belongs to {existing_parent}, not {incoming_parent}"
        )


class SeriesModalityMismatchError(Exception):
    def __init__(self, series_uid: str, existing_modality: str, incoming_modality: str):
        self.series_uid = series_uid
        self.existing_modality = existing_modality
        self.incoming_modality = incoming_modality
        super().__init__(
            f"Series {series_uid} modality mismatch: existing '{existing_modality}' != incoming '{incoming_modality}'"
        )


def _safe_audit_uid(uid_val: str | None) -> str | None:
    """Return UID only if it fits String(64) for ingestion_audit column."""
    if uid_val is None or len(uid_val) > 64:
        return None
    return uid_val


def _format_diff_val(val: Any) -> Any:
    """Convert date/time/datetime objects to ISO string for audit JSON serialization."""
    if isinstance(val, (date, time, datetime)):
        return val.isoformat()
    return val


def _apply_patient_metadata_update(
    patient: Patient,
    norm: NormalizedDicomData,
    policy: MetadataUpdatePolicy,
    patient_changes: dict[str, Any],
    *,
    apply: bool = True,
) -> None:
    if policy == MetadataUpdatePolicy.PRESERVE:
        return

    # 1. Cụm tên nguyên tử: (name_raw, family_name, given_name)
    if policy == MetadataUpdatePolicy.SUPPLEMENT:
        # Trường hợp 1: Nếu bản ghi patient hiện tại trong DB đang có patient.name_raw is None
        # (và cả family_name, given_name đều None), còn tệp mới có norm.name_raw is not None
        if (
            patient.name_raw is None
            and patient.family_name is None
            and patient.given_name is None
            and norm.name_raw is not None
        ):
            if patient.name_raw != norm.name_raw:
                patient_changes["name_raw"] = {"old": None, "new": norm.name_raw}
            if norm.family_name is not None:
                patient_changes["family_name"] = {"old": None, "new": norm.family_name}
            if norm.given_name is not None:
                patient_changes["given_name"] = {"old": None, "new": norm.given_name}
            if apply:
                patient.name_raw = norm.name_raw
                patient.family_name = norm.family_name
                patient.given_name = norm.given_name

        # Trường hợp 2 (Làm giàu từng phần tên khi không xung đột):
        # Nếu bản ghi patient hiện tại đã có một phần tên và tệp mới cung cấp phần còn khuyết
        elif norm.name_raw is not None:
            # Quy tắc chống xung đột (Bắt buộc): Kiểm tra mọi thành phần tên (family_name, given_name)
            # mà cả DB hiện tại (current) VÀ tệp mới (incoming) đều khác None.
            # Nếu có bất kỳ thành phần nào đều khác None nhưng khác giá trị nhau -> TỪ CHỐI cập nhật cụm tên.
            conflict = False
            for curr_val, incom_val in [
                (patient.family_name, norm.family_name),
                (patient.given_name, norm.given_name),
            ]:
                if curr_val is not None and incom_val is not None and curr_val != incom_val:
                    conflict = True
                    break

            if not conflict:
                # Quy tắc điền khuyết & đồng bộ name_raw: Kiểm tra xem family_name hoặc given_name có được bổ sung hay không
                supp_family = patient.family_name is None and norm.family_name is not None
                supp_given = patient.given_name is None and norm.given_name is not None

                if supp_family or supp_given:
                    final_family = norm.family_name if supp_family else patient.family_name
                    final_given = norm.given_name if supp_given else patient.given_name

                    if supp_family:
                        patient_changes["family_name"] = {"old": None, "new": norm.family_name}
                        if apply:
                            patient.family_name = norm.family_name
                    if supp_given:
                        patient_changes["given_name"] = {"old": None, "new": norm.given_name}
                        if apply:
                            patient.given_name = norm.given_name

                    # Đồng bộ lại patient.name_raw:
                    # Nếu tệp mới đã chứa đầy đủ cả họ và tên khớp hoàn toàn với kết quả sau hợp nhất thì dùng norm.name_raw;
                    # nếu hợp nhất từ hai phía thì tái tạo name_raw = f"{final_family or ''}^{final_given or ''}".rstrip("^")
                    if norm.family_name == final_family and norm.given_name == final_given:
                        final_name_raw = norm.name_raw
                    else:
                        final_name_raw = f"{final_family or ''}^{final_given or ''}".rstrip("^")

                    if patient.name_raw != final_name_raw:
                        patient_changes["name_raw"] = {"old": patient.name_raw, "new": final_name_raw}
                        if apply:
                            patient.name_raw = final_name_raw

    elif policy == MetadataUpdatePolicy.MERGE:
        if norm.name_raw is not None and (
            patient.name_raw != norm.name_raw
            or (norm.family_name is not None and patient.family_name != norm.family_name)
            or (norm.given_name is not None and patient.given_name != norm.given_name)
        ):
            if patient.name_raw != norm.name_raw:
                patient_changes["name_raw"] = {"old": patient.name_raw, "new": norm.name_raw}
            if norm.family_name is not None and patient.family_name != norm.family_name:
                patient_changes["family_name"] = {"old": patient.family_name, "new": norm.family_name}
            if norm.given_name is not None and patient.given_name != norm.given_name:
                patient_changes["given_name"] = {"old": patient.given_name, "new": norm.given_name}
            if apply:
                patient.name_raw = norm.name_raw
                if norm.family_name is not None:
                    patient.family_name = norm.family_name
                if norm.given_name is not None:
                    patient.given_name = norm.given_name

    # 2. birth_date: xét độc lập
    if policy == MetadataUpdatePolicy.SUPPLEMENT:
        if patient.birth_date is None and norm.birth_date is not None:
            patient_changes["birth_date"] = {
                "old": None,
                "new": _format_diff_val(norm.birth_date),
            }
            if apply:
                patient.birth_date = norm.birth_date
    elif policy == MetadataUpdatePolicy.MERGE:
        if norm.birth_date is not None and patient.birth_date != norm.birth_date:
            patient_changes["birth_date"] = {
                "old": _format_diff_val(patient.birth_date),
                "new": _format_diff_val(norm.birth_date),
            }
            if apply:
                patient.birth_date = norm.birth_date

    # 3. sex: xét độc lập
    if policy == MetadataUpdatePolicy.SUPPLEMENT:
        if patient.sex is None and norm.sex is not None:
            patient_changes["sex"] = {"old": None, "new": norm.sex}
            if apply:
                patient.sex = norm.sex
    elif policy == MetadataUpdatePolicy.MERGE:
        if norm.sex is not None and patient.sex != norm.sex:
            patient_changes["sex"] = {"old": patient.sex, "new": norm.sex}
            if apply:
                patient.sex = norm.sex

    # Quy tắc cập nhật patient.updated_at: Chỉ khi có ít nhất 1 cột thực sự thay đổi
    if patient_changes and apply:
        patient.updated_at = datetime.now(timezone.utc)


def _apply_study_metadata_update(
    study: Study,
    norm: NormalizedDicomData,
    policy: MetadataUpdatePolicy,
    study_changes: dict[str, Any],
    *,
    apply: bool = True,
) -> None:
    if policy == MetadataUpdatePolicy.PRESERVE:
        return

    fields = [
        ("study_date", norm.study_date),
        ("study_time", norm.study_time),
        ("accession_number", norm.accession_number),
        ("description", norm.study_description),
    ]

    for col_name, incoming_val in fields:
        current_val = getattr(study, col_name)
        if policy == MetadataUpdatePolicy.SUPPLEMENT:
            if current_val is None and incoming_val is not None:
                study_changes[col_name] = {
                    "old": None,
                    "new": _format_diff_val(incoming_val),
                }
                if apply:
                    setattr(study, col_name, incoming_val)
        elif policy == MetadataUpdatePolicy.MERGE:
            if incoming_val is not None and current_val != incoming_val:
                study_changes[col_name] = {
                    "old": _format_diff_val(current_val),
                    "new": _format_diff_val(incoming_val),
                }
                if apply:
                    setattr(study, col_name, incoming_val)


def _apply_series_metadata_update(
    series: Series,
    norm: NormalizedDicomData,
    policy: MetadataUpdatePolicy,
    series_changes: dict[str, Any],
    *,
    apply: bool = True,
) -> None:
    if policy == MetadataUpdatePolicy.PRESERVE:
        return

    fields = [
        ("series_number", norm.series_number),
        ("description", norm.series_description),
    ]

    for col_name, incoming_val in fields:
        current_val = getattr(series, col_name)
        if policy == MetadataUpdatePolicy.SUPPLEMENT:
            if current_val is None and incoming_val is not None:
                series_changes[col_name] = {
                    "old": None,
                    "new": _format_diff_val(incoming_val),
                }
                if apply:
                    setattr(series, col_name, incoming_val)
        elif policy == MetadataUpdatePolicy.MERGE:
            if incoming_val is not None and current_val != incoming_val:
                series_changes[col_name] = {
                    "old": _format_diff_val(current_val),
                    "new": _format_diff_val(incoming_val),
                }
                if apply:
                    setattr(series, col_name, incoming_val)


def _persist_hierarchy(
    session: Session,
    norm: NormalizedDicomData,
    object_key: str,
    sha256: str,
    file_size: int,
    policy: MetadataUpdatePolicy,
) -> tuple[str, str | None, str | None, dict[str, Any]]:
    """
    Execute Phase 1 in data_session:
    1. Patient (find or insert, apply update policy)
    2. Study (find or insert, verify parent, apply update policy)
    3. Series (find or insert, verify parent & modality, apply update policy)
    4. Instance (check existence, conflict, duplicate, retry, or new)
    Returns: (action, existing_sha256, existing_status, changes)
      action in ("NEW", "RETRY", "DUPLICATE", "CONFLICT")
    """
    assert norm.patient_id is not None
    assert norm.study_uid is not None
    assert norm.series_uid is not None
    assert norm.sop_uid is not None
    assert norm.sop_class_uid is not None
    assert norm.modality is not None

    changes: dict[str, Any] = {}
    patient_changes: dict[str, Any] = {}
    study_changes: dict[str, Any] = {}
    series_changes: dict[str, Any] = {}

    # 1. Patient
    patient = session.execute(
        select(Patient).where(
            Patient.patient_id == norm.patient_id,
            Patient.issuer == norm.issuer,
        )
    ).scalar_one_or_none()

    if patient is None:
        patient = Patient(
            patient_id=norm.patient_id,
            issuer=norm.issuer,
            name_raw=norm.name_raw,
            family_name=norm.family_name,
            given_name=norm.given_name,
            birth_date=norm.birth_date,
            sex=norm.sex,
        )
        session.add(patient)
        session.flush()
    else:
        # AUD-03: Tính toán thay đổi ở Pha 1 nhưng chưa áp dụng cho NEW/RETRY
        _apply_patient_metadata_update(patient, norm, policy, patient_changes, apply=False)
        if patient_changes:
            changes["patient"] = patient_changes

    # 2. Study
    study = session.execute(
        select(Study).where(Study.study_uid == norm.study_uid)
    ).scalar_one_or_none()

    if study is None:
        study = Study(
            study_uid=norm.study_uid,
            patient_fk=patient.id,
            study_date=norm.study_date,
            study_time=norm.study_time,
            accession_number=norm.accession_number,
            description=norm.study_description,
        )
        session.add(study)
        session.flush()
    else:
        if study.patient_fk != patient.id:
            raise ParentMismatchError(
                level="Study",
                uid=norm.study_uid,
                existing_parent=str(study.patient_fk),
                incoming_parent=str(patient.id),
            )
        # AUD-03: Tính toán thay đổi ở Pha 1 nhưng chưa áp dụng cho NEW/RETRY
        _apply_study_metadata_update(study, norm, policy, study_changes, apply=False)
        if study_changes:
            changes["study"] = study_changes

    # 3. Series
    series = session.execute(
        select(Series).where(Series.series_uid == norm.series_uid)
    ).scalar_one_or_none()

    if series is None:
        series = Series(
            series_uid=norm.series_uid,
            study_uid=norm.study_uid,
            modality=norm.modality,
            series_number=norm.series_number,
            description=norm.series_description,
        )
        session.add(series)
        session.flush()
    else:
        if series.study_uid != norm.study_uid:
            raise ParentMismatchError(
                level="Series",
                uid=norm.series_uid,
                existing_parent=series.study_uid,
                incoming_parent=norm.study_uid,
            )
        if series.modality != norm.modality:
            raise SeriesModalityMismatchError(
                series_uid=norm.series_uid,
                existing_modality=series.modality,
                incoming_modality=norm.modality,
            )
        # AUD-03: Tính toán thay đổi ở Pha 1 nhưng chưa áp dụng cho NEW/RETRY
        _apply_series_metadata_update(series, norm, policy, series_changes, apply=False)
        if series_changes:
            changes["series"] = series_changes

    # 4. Instance
    instance = session.execute(
        select(Instance).where(Instance.sop_uid == norm.sop_uid)
    ).scalar_one_or_none()

    if instance is not None:
        if instance.series_uid != norm.series_uid:
            raise ParentMismatchError(
                level="Instance",
                uid=norm.sop_uid,
                existing_parent=instance.series_uid,
                incoming_parent=norm.series_uid,
            )

        existing_sha256 = instance.sha256
        existing_status = instance.status

        # Nhánh 1: CONFLICT (sha256 mismatch)
        if sha256 != existing_sha256:
            return ("CONFLICT", existing_sha256, existing_status, changes)

        # Nhánh 2: DUPLICATE (sha256 match AND status == 'stored')
        if existing_status == "stored":
            if changes:
                if "patient" in changes:
                    _apply_patient_metadata_update(patient, norm, policy, {}, apply=True)
                if "study" in changes:
                    _apply_study_metadata_update(study, norm, policy, {}, apply=True)
                if "series" in changes:
                    _apply_series_metadata_update(series, norm, policy, {}, apply=True)
            return ("DUPLICATE", existing_sha256, existing_status, changes)

        # Nhánh 3: RETRY (sha256 match AND status in ('pending', 'failed'))
        if existing_status == "failed":
            instance.status = "pending"
            instance.error_message = None
            instance.ingested_at = None

        return ("RETRY", existing_sha256, existing_status, changes)

    # Brand new instance: Insert with status = 'pending'
    new_instance = Instance(
        sop_uid=norm.sop_uid,
        series_uid=norm.series_uid,
        sop_class_uid=norm.sop_class_uid,
        instance_number=norm.instance_number,
        object_key=object_key,
        sha256=sha256,
        file_size=file_size,
        status="pending",
        error_message=None,
        ingested_at=None,
    )
    session.add(new_instance)
    return ("NEW", None, None, changes)


def ingest_file(
    path: str | Path,
    batch_id: uuid.UUID,
    *,
    session_factory: sessionmaker[Session] | None = None,
    storage_service: MinioService | None = None,
    update_policy: MetadataUpdatePolicy | str = MetadataUpdatePolicy.SUPPLEMENT,
) -> IngestResult:
    """
    Ingest a single DICOM file into VNA PostgreSQL metadata store and MinIO.
    Implements 2-Phase transaction with DUPLICATE/CONFLICT/FAILED/METADATA_UPDATED handling.
    """
    factory = session_factory or get_default_session_factory()
    file_path = Path(path)
    source_path_str = str(file_path)

    if isinstance(update_policy, str):
        update_policy = MetadataUpdatePolicy(update_policy)

    # Bước 1: Kiểm tra đường dẫn tồn tại và là file thường
    if not file_path.exists() or not file_path.is_file():
        details = {"reason_code": "FILE_NOT_FOUND", "path": source_path_str}
        msg = f"File not found or not a regular file: {source_path_str}"
        record_rejected_audit(
            factory,
            batch_id=batch_id,
            source_path=source_path_str,
            reason_code="FILE_NOT_FOUND",
            message=msg,
            details=details,
        )
        return IngestResult(
            status="REJECTED",
            reason_code="FILE_NOT_FOUND",
            message=msg,
            details=details,
        )

    # Bước 2: Băm streaming 1 MiB trước khi dcmread
    try:
        hash_res = compute_file_sha256(file_path)
    except OSError as exc:
        details = {"reason_code": "READ_ERROR", "error": str(exc)}
        msg = f"I/O error while hashing file: {exc}"
        record_rejected_audit(
            factory,
            batch_id=batch_id,
            source_path=source_path_str,
            reason_code="READ_ERROR",
            message=msg,
            details=details,
        )
        return IngestResult(
            status="REJECTED",
            reason_code="READ_ERROR",
            message=msg,
            details=details,
        )

    sha256 = hash_res.sha256
    file_size = hash_res.file_size

    # Bước 3 & 4: Đọc hai bước và trích xuất tag
    reader = DicomReader()
    try:
        ds = reader.read(file_path)
        raw_data = extract_raw_data(ds)
    except ReaderError as exc:
        details = {"reason_code": exc.reason_code, "error": exc.detail}
        msg = str(exc)
        record_rejected_audit(
            factory,
            batch_id=batch_id,
            source_path=source_path_str,
            reason_code=exc.reason_code,
            message=msg,
            details=details,
            sha256_incoming=sha256,
        )
        return IngestResult(
            status="REJECTED",
            reason_code=exc.reason_code,
            message=msg,
            details=details,
            sha256=sha256,
            file_size=file_size,
        )

    # Bước 5: Chuẩn hóa và kiểm tra
    outcome = normalize_and_validate(raw_data)
    norm = outcome.normalized
    if not outcome.is_valid:
        assert outcome.reason_code is not None
        details = outcome.to_audit_details()
        summary_detail = "; ".join(i.detail for i in outcome.issues)
        msg = f"{outcome.reason_code}: {summary_detail}"
        record_rejected_audit(
            factory,
            batch_id=batch_id,
            source_path=source_path_str,
            reason_code=outcome.reason_code,
            message=msg,
            details=details,
            sha256_incoming=sha256,
            sop_uid=_safe_audit_uid(norm.sop_uid),
            study_uid=_safe_audit_uid(norm.study_uid),
        )
        return IngestResult(
            status="REJECTED",
            reason_code=outcome.reason_code,
            message=msg,
            details=details,
            sha256=sha256,
            file_size=file_size,
            sop_uid=_safe_audit_uid(norm.sop_uid),
            study_uid=_safe_audit_uid(norm.study_uid),
        )

    # Bước 6: Sinh object_key
    assert norm.study_uid and norm.series_uid and norm.sop_uid
    object_key = generate_object_key(norm.study_uid, norm.series_uid, norm.sop_uid)

    # Bước 7: Pha 1 - Giao dịch dữ liệu PostgreSQL
    changes: dict[str, Any] = {}
    with factory() as data_session:
        try:
            action, existing_sha256, existing_status, changes = _persist_hierarchy(
                data_session,
                norm=norm,
                object_key=object_key,
                sha256=sha256,
                file_size=file_size,
                policy=update_policy,
            )

            if action == "CONFLICT":
                # Rollback ngay để không làm bẩn dữ liệu cha
                data_session.rollback()
                assert existing_sha256 is not None
                assert existing_status is not None
                record_conflict_audit(
                    factory,
                    batch_id=batch_id,
                    sop_uid=norm.sop_uid,
                    study_uid=norm.study_uid,
                    sha256_incoming=sha256,
                    sha256_existing=existing_sha256,
                    existing_status=existing_status,
                    source_path=source_path_str,
                )
                return IngestResult(
                    status="CONFLICT",
                    reason_code="SHA256_MISMATCH",
                    message=f"CONFLICT sop_uid={norm.sop_uid} sha256_incoming={sha256} sha256_existing={existing_sha256}",
                    details={
                        "reason_code": "SHA256_MISMATCH",
                        "existing_status": existing_status,
                        "sha256_existing": existing_sha256,
                    },
                    sha256=sha256,
                    file_size=file_size,
                    sop_uid=norm.sop_uid,
                    study_uid=norm.study_uid,
                    object_key=object_key,
                )

            elif action == "DUPLICATE":
                assert existing_sha256 is not None
                if changes:
                    data_session.commit()
                    record_metadata_updated_audit(
                        factory,
                        batch_id=batch_id,
                        sop_uid=norm.sop_uid,
                        study_uid=norm.study_uid,
                        sha256_incoming=sha256,
                        policy=update_policy.value,
                        changes=changes,
                        source_path=source_path_str,
                    )
                else:
                    data_session.rollback()

                record_duplicate_audit(
                    factory,
                    batch_id=batch_id,
                    sop_uid=norm.sop_uid,
                    study_uid=norm.study_uid,
                    sha256_incoming=sha256,
                    sha256_existing=existing_sha256,
                    source_path=source_path_str,
                )
                return IngestResult(
                    status="DUPLICATE",
                    reason_code=None,
                    message=f"DUPLICATE sop_uid={norm.sop_uid} sha256={sha256}",
                    sha256=sha256,
                    file_size=file_size,
                    sop_uid=norm.sop_uid,
                    study_uid=norm.study_uid,
                    object_key=object_key,
                    metadata_updated=bool(changes),
                )

            # NEW hoặc RETRY: Commit Pha 1 (instance ở trạng thái 'pending') trước khi gọi MinIO
            # AUD-03: Hoãn áp dụng thay đổi siêu dữ liệu cha đã tồn tại và METADATA_UPDATED sang Pha 2
            data_session.commit()

        except ParentMismatchError as mismatch:
            data_session.rollback()
            details = {
                "reason_code": "PARENT_MISMATCH",
                "level": mismatch.level,
                "uid": mismatch.uid,
                "existing_parent": mismatch.existing_parent,
                "incoming_parent": mismatch.incoming_parent,
            }
            msg = str(mismatch)
            record_rejected_audit(
                factory,
                batch_id=batch_id,
                source_path=source_path_str,
                reason_code="PARENT_MISMATCH",
                message=msg,
                details=details,
                sha256_incoming=sha256,
                sop_uid=norm.sop_uid,
                study_uid=norm.study_uid,
            )
            return IngestResult(
                status="REJECTED",
                reason_code="PARENT_MISMATCH",
                message=msg,
                details=details,
                sha256=sha256,
                file_size=file_size,
                sop_uid=norm.sop_uid,
                study_uid=norm.study_uid,
            )
        except SeriesModalityMismatchError as mismatch:
            data_session.rollback()
            details = {
                "reason_code": "SERIES_METADATA_MISMATCH",
                "series_uid": mismatch.series_uid,
                "existing_modality": mismatch.existing_modality,
                "incoming_modality": mismatch.incoming_modality,
            }
            msg = str(mismatch)
            record_rejected_audit(
                factory,
                batch_id=batch_id,
                source_path=source_path_str,
                reason_code="SERIES_METADATA_MISMATCH",
                message=msg,
                details=details,
                sha256_incoming=sha256,
                sop_uid=norm.sop_uid,
                study_uid=norm.study_uid,
            )
            return IngestResult(
                status="REJECTED",
                reason_code="SERIES_METADATA_MISMATCH",
                message=msg,
                details=details,
                sha256=sha256,
                file_size=file_size,
                sop_uid=norm.sop_uid,
                study_uid=norm.study_uid,
            )

    # Bước 8: Pha 2 - Đẩy tệp lên MinIO & Cập nhật trạng thái
    storage = storage_service or MinioService()
    try:
        storage.upload_file(object_key, file_path)
        upload_success = True
        upload_error = None
    except Exception as exc:
        upload_success = False
        upload_error = exc

    if upload_success:
        with factory() as status_session:
            with status_session.begin():
                inst = status_session.execute(
                    select(Instance).where(Instance.sop_uid == norm.sop_uid)
                ).scalar_one()
                inst.status = "stored"
                inst.ingested_at = datetime.now(timezone.utc)
                inst.error_message = None

                # AUD-03: Áp dụng các thay đổi siêu dữ liệu cha đã hoãn từ Pha 1 (nếu có)
                if changes:
                    if "patient" in changes:
                        p = status_session.execute(
                            select(Patient).where(
                                Patient.patient_id == norm.patient_id,
                                Patient.issuer == norm.issuer,
                            )
                        ).scalar_one()
                        _apply_patient_metadata_update(p, norm, update_policy, {}, apply=True)

                    if "study" in changes:
                        s = status_session.execute(
                            select(Study).where(Study.study_uid == norm.study_uid)
                        ).scalar_one()
                        _apply_study_metadata_update(s, norm, update_policy, {}, apply=True)

                    if "series" in changes:
                        ser = status_session.execute(
                            select(Series).where(Series.series_uid == norm.series_uid)
                        ).scalar_one()
                        _apply_series_metadata_update(ser, norm, update_policy, {}, apply=True)

        if changes:
            record_metadata_updated_audit(
                factory,
                batch_id=batch_id,
                sop_uid=norm.sop_uid,
                study_uid=norm.study_uid,
                sha256_incoming=sha256,
                policy=update_policy.value,
                changes=changes,
                source_path=source_path_str,
            )

        record_stored_audit(
            factory,
            batch_id=batch_id,
            sop_uid=norm.sop_uid,
            study_uid=norm.study_uid,
            sha256_incoming=sha256,
            source_path=source_path_str,
            object_key=object_key,
            file_size=file_size,
        )
        return IngestResult(
            status="STORED",
            reason_code=None,
            message=f"STORED sop_uid={norm.sop_uid} sha256={sha256} object_key={object_key}",
            sha256=sha256,
            file_size=file_size,
            sop_uid=norm.sop_uid,
            study_uid=norm.study_uid,
            object_key=object_key,
            metadata_updated=bool(changes),
        )
    else:
        with factory() as status_session:
            with status_session.begin():
                inst = status_session.execute(
                    select(Instance).where(Instance.sop_uid == norm.sop_uid)
                ).scalar_one()
                inst.status = "failed"
                inst.ingested_at = None
                inst.error_message = str(upload_error)[:1000]

        record_failed_audit(
            factory,
            batch_id=batch_id,
            sop_uid=norm.sop_uid,
            study_uid=norm.study_uid,
            sha256_incoming=sha256,
            source_path=source_path_str,
            message=str(upload_error),
            object_key=object_key,
            error_type=type(upload_error).__name__,
        )
        return IngestResult(
            status="FAILED",
            reason_code="MINIO_UPLOAD_FAILED",
            message=str(upload_error),
            details={"object_key": object_key, "error_type": type(upload_error).__name__},
            sha256=sha256,
            file_size=file_size,
            sop_uid=norm.sop_uid,
            study_uid=norm.study_uid,
            object_key=object_key,
            metadata_updated=False,
        )
