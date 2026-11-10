"""
Module nạp hàng loạt theo thư mục (Batch Directory Ingestion) cho hệ thống VNA.
Tuân thủ các tiêu chuẩn y tế quốc tế và kiến trúc hệ thống:
- DICOM PS3.10 / PS3.12 (DICOM Media Interchange: Hỗ trợ tệp không đuôi mở rộng, loại trừ DICOMDIR).
- IHE ITI-32 (Lưu trữ và phân phối tệp ảnh y tế trung lập).
- DICOMweb STOW-RS PS3.18 (Quy tắc bảo toàn số lượng và cấu trúc phản hồi thống kê lô).
- Cơ chế quản lý lô của Orthanc và dcm4chee-arc-light.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.ingestion.service import (
    MetadataUpdatePolicy,
    get_default_session_factory,
    ingest_file,
)
from app.services.storage import MinioService

logger = logging.getLogger(__name__)

# Danh sách tên tệp không có phần mở rộng (suffix == "") bị loại trừ theo chuẩn
# DICOM Media Interchange (PS3.12) và quy ước tệp thông dụng y tế / TCIA.
# Không phân biệt hoa / thường (so khớp với stem.upper()).
EXCLUDED_NON_EXTENSION_NAMES: frozenset[str] = frozenset({
    "DICOMDIR",
    "README",
    "LICENSE",
    "MANIFEST",
    "VERSION",
    "AUTHORS",
    "CHANGELOG",
})

# Tập hợp phần mở rộng chuẩn cho tệp ảnh DICOM
DICOM_EXTENSIONS: frozenset[str] = frozenset({".dcm", ".dicom"})


class DiscoveryResult(NamedTuple):
    """
    Kết quả phân loại tệp sau khi quét thư mục đệ quy.

    Kế thừa NamedTuple để vừa hỗ trợ truy xuất theo tên trường (.candidates, .skipped)
    vừa hỗ trợ giải nén tuple: `candidates, skipped = discover_dicom_files(root_dir)`.

    Thuộc tính:
        candidates: Danh sách Path của các tệp DICOM hợp lệ được đưa vào pipeline xử lý.
        skipped: Danh sách Path của các tệp bị bỏ qua (tệp ẩn, DICOMDIR, tệp phi DICOM).
    """
    candidates: list[Path]
    skipped: list[Path]


@dataclass
class BatchIngestResult:
    """
    Cấu trúc báo cáo thống kê kết quả nạp thư mục (Batch Ingest Summary).
    Tuân thủ nguyên tắc STOW-RS (PS3.18) và phân tách rõ kết cục tệp chính với sự kiện phụ trợ.

    Bất biến toán học bắt buộc (Invariants):
      1. total_discovered == processed + skipped
      2. processed == stored + duplicate + conflict + rejected + failed
      3. metadata_updated là bộ đếm sự kiện phụ trợ độc lập, không cộng dồn vào processed.
    """
    batch_id: UUID
    root_path: str
    update_policy: str
    total_discovered: int      # Tổng số tệp quét thấy trên đĩa (processed + skipped)
    processed: int             # Tổng số tệp đưa vào ingest_file (= stored + duplicate + conflict + rejected + failed)
    skipped: int               # Số tệp phi DICOM bị bỏ qua (.csv, DICOMDIR, .txt, tệp ẩn...)
    stored: int                # Số tệp nạp mới hoặc phục hồi (retry) thành công lên MinIO
    duplicate: int             # Số tệp đã lưu trữ từ trước (trùng sop_uid và sha256)
    conflict: int              # Số tệp xung đột (trùng sop_uid nhưng khác sha256)
    rejected: int              # Số tệp bị từ chối do vi phạm quy tắc đọc / chuẩn hóa / cấu trúc cha-con
    failed: int                # Số tệp lỗi hạ tầng (MinIO / CSDL PostgreSQL)
    metadata_updated: int      # Bộ đếm phụ trợ: Số lần thực thể cha (Patient/Study/Series) được cập nhật siêu dữ liệu
    total_bytes_stored: int    # Tổng dung lượng (bytes) của các tệp đạt trạng thái STORED trong lượt nạp này
    duration_seconds: float    # Tổng thời gian thực thi lô (tính bằng giây)
    reason_breakdown: dict[str, int] = field(default_factory=dict)  # Phân rã chi tiết số lượng theo reason_code

    def to_dict(self) -> dict[str, Any]:
        """
        Chuyển đổi toàn bộ cấu trúc báo cáo sang dict có thể tuần tự hóa thành JSON,
        phục vụ cờ dòng lệnh --report-json và lưu trữ kết quả thực nghiệm.
        """
        return {
            "batch_id": str(self.batch_id),
            "root_path": self.root_path,
            "update_policy": self.update_policy,
            "total_discovered": self.total_discovered,
            "processed": self.processed,
            "skipped": self.skipped,
            "stored": self.stored,
            "duplicate": self.duplicate,
            "conflict": self.conflict,
            "rejected": self.rejected,
            "failed": self.failed,
            "metadata_updated": self.metadata_updated,
            "total_bytes_stored": self.total_bytes_stored,
            "duration_seconds": round(self.duration_seconds, 4),
            "reason_breakdown": self.reason_breakdown,
        }


def discover_dicom_files(root_dir: str | Path) -> DiscoveryResult:
    """
    Quét đệ quy cây thư mục để phát hiện và phân loại các tệp DICOM ứng viên.

    Quy tắc phân loại:
      1. Tệp ứng viên (Candidates):
         - Tệp thường có phần mở rộng .dcm hoặc .dicom (không phân biệt hoa/thường).
         - Tệp thường không có phần mở rộng (suffix == "") hoặc có đuôi chỉ gồm chữ số
           (ví dụ SOPInstanceUID, số hiệu lát cắt), ngoại trừ các tệp nằm trong
           EXCLUDED_NON_EXTENSION_NAMES (ví dụ DICOMDIR, README...) và không phải tệp ẩn.
      2. Tệp bị bỏ qua (Skipped):
         - Tệp ẩn hoặc nằm trong thư mục con ẩn (bất kỳ thành phần đường dẫn nào bắt đầu bằng dấu chấm '.').
         - Tệp chỉ mục DICOMDIR hoặc tệp không đuôi nằm trong danh sách loại trừ.
         - Mọi tệp có phần mở rộng khác .dcm / .dicom (.csv, .txt, .json, .md, .tcia...).

    Quy tắc sắp xếp tất định đa nền tảng (Cross-Platform Deterministic Order):
      - Danh sách tệp được sắp xếp theo khóa chuẩn hóa POSIX tương đối:
        `lambda p: p.relative_to(root_path).as_posix()`.
      - Đảm bảo thứ tự duyệt tuyệt đối đồng nhất giữa Windows (dấu '\\') và Linux/macOS (dấu '/').

    Tham số:
        root_dir: Đường dẫn thư mục gốc cần quét.

    Trả về:
        DiscoveryResult chứa danh sách `candidates` và `skipped`.
    """
    root_path = Path(root_dir)
    if not root_path.exists():
        raise FileNotFoundError(f"Thư mục không tồn tại: {root_path}")
    if not root_path.is_dir():
        raise NotADirectoryError(f"Đường dẫn không phải là thư mục: {root_path}")

    candidates: list[Path] = []
    skipped: list[Path] = []

    # Duyệt đệ quy tất cả các mục trong cây thư mục
    for item in root_path.rglob("*"):
        # Chỉ xét các tệp thông thường (bỏ qua thư mục trung gian)
        if not item.is_file():
            continue

        rel_parts = item.relative_to(root_path).parts

        # 1. Kiểm tra tệp ẩn hoặc tệp nằm trong thư mục con ẩn (.git, .hidden, .DS_Store...)
        if any(part.startswith(".") for part in rel_parts):
            skipped.append(item)
            continue

        suffix_lower = item.suffix.lower()

        # 2. Tệp có phần mở rộng .dcm hoặc .dicom
        if suffix_lower in DICOM_EXTENSIONS:
            candidates.append(item)
        # 3. Tệp không có phần mở rộng hoặc có đuôi chỉ gồm chữ số (SOPInstanceUID / số lát cắt)
        elif suffix_lower == "" or suffix_lower[1:].isdigit():
            if item.name.upper() in EXCLUDED_NON_EXTENSION_NAMES:
                skipped.append(item)
            else:
                candidates.append(item)
        # 4. Tệp có phần mở rộng khác (.csv, .txt, .json, .tcia, .md...)
        else:
            skipped.append(item)

    # Sắp xếp tất định theo khóa POSIX tương đối
    candidates.sort(key=lambda p: p.relative_to(root_path).as_posix())
    skipped.sort(key=lambda p: p.relative_to(root_path).as_posix())

    return DiscoveryResult(candidates=candidates, skipped=skipped)


def ingest_directory(
    root_dir: str | Path,
    batch_id: UUID | None = None,
    session_factory: sessionmaker[Session] | None = None,
    storage_service: MinioService | None = None,
    update_policy: MetadataUpdatePolicy | str = MetadataUpdatePolicy.SUPPLEMENT,
) -> BatchIngestResult:
    """
    Thực thi luồng nạp hàng loạt theo thư mục (Batch Directory Ingestion).

    Đặc tính kiến trúc:
      1. Khởi tạo một `batch_id` (UUID v4) duy nhất cho toàn bộ đợt chạy thư mục.
      2. Tái sử dụng kết nối CSDL (sessionmaker) và MinioService xuyên suốt toàn bộ lô,
         tránh chi phí khởi tạo kết nối ở mỗi tệp.
      3. Thực thi tuần tự (single-threaded sequential execution) nhằm loại bỏ hoàn toàn
         hiện tượng tương tranh (Race Condition) khi cập nhật Metadata Diff (SUPPLEMENT/MERGE)
         lên các thực thể cha (Patient/Study/Series).
      4. Cô lập lỗi cấp độ tệp (Fault Isolation): Ngoại lệ ở tệp thứ i không làm dừng tiến trình;
         hệ thống ghi nhận vào thống kê và tiếp tục xử lý tệp i+1.
      5. Hỗ trợ phục hồi lũy đẳng (Idempotent Recovery): Tự động nhận diện DUPLICATE (không đẩy lại MinIO)
         và phục hồi RETRY cho các tệp đang ở trạng thái pending/failed.

    Tham số:
        root_dir: Đường dẫn thư mục gốc chứa các tệp DICOM.
        batch_id: Mã định danh lô (tùy chọn, tự động sinh UUID v4 nếu không truyền).
        session_factory: Factory phiên làm việc SQLAlchemy (tùy chọn, tái sử dụng).
        storage_service: Client lưu trữ MinIO (tùy chọn, tái sử dụng).
        update_policy: Chính sách cập nhật siêu dữ liệu (preserve, supplement, merge).

    Trả về:
        BatchIngestResult chứa đầy đủ các bộ đếm thống kê và thời gian thực thi.
    """
    start_time = time.perf_counter()
    root_path = Path(root_dir)

    # Khởi tạo batch_id duy nhất cho toàn bộ lô nếu chưa được cung cấp
    active_batch_id = batch_id or uuid.uuid4()

    # Chuẩn hóa chính sách cập nhật siêu dữ liệu
    policy = (
        MetadataUpdatePolicy(update_policy)
        if isinstance(update_policy, str)
        else update_policy
    )

    # Tái sử dụng session_factory và MinioService để tối ưu hiệu năng
    factory = session_factory or get_default_session_factory()
    storage = storage_service or MinioService()

    # Bước 1: Quét và phân loại tệp tất định
    discovery = discover_dicom_files(root_path)

    # Khởi tạo các bộ đếm kết cục tệp chính và bộ đếm phụ trợ
    stored_count = 0
    duplicate_count = 0
    conflict_count = 0
    rejected_count = 0
    failed_count = 0
    metadata_updated_count = 0
    total_bytes_stored = 0
    reason_breakdown: dict[str, int] = {}

    # Bước 2: Duyệt tuần tự từng tệp ứng viên với cơ chế cô lập lỗi tuyệt đối
    for file_path in discovery.candidates:
        try:
            result = ingest_file(
                file_path,
                batch_id=active_batch_id,
                session_factory=factory,
                storage_service=storage,
                update_policy=policy,
            )
        except Exception as exc:
            # Bắt ngoại lệ bất ngờ ngoài ý muốn để không làm gián đoạn cả lô
            failed_count += 1
            reason = type(exc).__name__
            reason_breakdown[reason] = reason_breakdown.get(reason, 0) + 1
            logger.exception("Ngoại lệ bất ngờ khi nạp tệp %s: %s", file_path, exc)
            continue

        # Phân loại và tổng hợp kết quả theo trạng thái trả về
        if result.status == "STORED":
            stored_count += 1
            if result.file_size is not None:
                total_bytes_stored += result.file_size
        elif result.status == "DUPLICATE":
            duplicate_count += 1
        elif result.status == "CONFLICT":
            conflict_count += 1
            code = result.reason_code or "CONFLICT"
            reason_breakdown[code] = reason_breakdown.get(code, 0) + 1
        elif result.status == "REJECTED":
            rejected_count += 1
            code = result.reason_code or "REJECTED"
            reason_breakdown[code] = reason_breakdown.get(code, 0) + 1
        elif result.status == "FAILED":
            failed_count += 1
            code = result.reason_code or "FAILED"
            reason_breakdown[code] = reason_breakdown.get(code, 0) + 1
        else:
            # Trường hợp trạng thái không xác định
            failed_count += 1
            reason_breakdown["UNKNOWN_STATUS"] = (
                reason_breakdown.get("UNKNOWN_STATUS", 0) + 1
            )

        # Cập nhật bộ đếm phụ trợ độc lập
        if result.metadata_updated:
            metadata_updated_count += 1

    duration_seconds = time.perf_counter() - start_time
    processed_count = len(discovery.candidates)
    skipped_count = len(discovery.skipped)
    total_discovered_count = processed_count + skipped_count

    return BatchIngestResult(
        batch_id=active_batch_id,
        root_path=str(root_path),
        update_policy=policy.value,
        total_discovered=total_discovered_count,
        processed=processed_count,
        skipped=skipped_count,
        stored=stored_count,
        duplicate=duplicate_count,
        conflict=conflict_count,
        rejected=rejected_count,
        failed=failed_count,
        metadata_updated=metadata_updated_count,
        total_bytes_stored=total_bytes_stored,
        duration_seconds=duration_seconds,
        reason_breakdown=reason_breakdown,
    )
