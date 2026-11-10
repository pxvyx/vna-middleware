"""
Mô-đun Đối soát Toàn vẹn Dữ liệu hai chiều giữa PostgreSQL 17 và MinIO (Reconciliation).
Cung cấp khả năng kiểm toán định kỳ và phát hiện bất đồng bộ (Drift Detection) giữa:
  - Siêu dữ liệu đối tượng ảnh y tế trong bảng 'instance' (PostgreSQL).
  - Đối tượng tệp nhị phân thực tế lưu trữ trong bucket (MinIO).

Tuân thủ nguyên tắc:
  - Quét MinIO bucket 1 lượt duy nhất (list_objects recursive=True), không gọi stat_object lẻ tẻ.
  - Sắp xếp tất định đa nền tảng và giới hạn ngưỡng chi tiết details_limit để bảo vệ bộ nhớ.
  - Bất biến is_clean: True khi không có missing_in_minio, size_mismatch, orphan_in_minio.
    (stuck_instances là cảnh báo vận hành cho pending/failed, không làm is_clean thành False).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.ingestion.service import get_default_session_factory
from app.models.models import Instance
from app.services.storage import MinioService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconciliationReport:
    """
    Báo cáo kết quả đối soát toàn vẹn dữ liệu hai chiều PostgreSQL và MinIO.
    """
    is_clean: bool
    db_total_instances: int
    db_stored_instances: int
    minio_total_objects: int
    missing_in_minio_count: int
    size_mismatch_count: int
    orphan_in_minio_count: int
    stuck_instances_count: int
    duration_seconds: float
    details_limit: int = 1000
    missing_in_minio: list[dict[str, Any]] = field(default_factory=list)
    size_mismatch: list[dict[str, Any]] = field(default_factory=list)
    orphan_in_minio: list[dict[str, Any]] = field(default_factory=list)
    stuck_instances: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """
        Chuyển đổi toàn bộ báo cáo sang dict có thể tuần tự hóa thành JSON.
        """
        return {
            "is_clean": self.is_clean,
            "db_total_instances": self.db_total_instances,
            "db_stored_instances": self.db_stored_instances,
            "minio_total_objects": self.minio_total_objects,
            "missing_in_minio_count": self.missing_in_minio_count,
            "size_mismatch_count": self.size_mismatch_count,
            "orphan_in_minio_count": self.orphan_in_minio_count,
            "stuck_instances_count": self.stuck_instances_count,
            "duration_seconds": round(self.duration_seconds, 4),
            "details_limit": self.details_limit,
            "missing_in_minio": self.missing_in_minio,
            "size_mismatch": self.size_mismatch,
            "orphan_in_minio": self.orphan_in_minio,
            "stuck_instances": self.stuck_instances,
        }


def reconcile_storage(
    session_factory: sessionmaker[Session] | None = None,
    storage_service: MinioService | None = None,
    details_limit: int = 1000,
) -> ReconciliationReport:
    """
    Thực hiện đối soát toàn vẹn dữ liệu hai chiều giữa bảng instance (PostgreSQL)
    và các đối tượng vật lý thực tế trên MinIO bucket.

    Tham số:
        session_factory: Factory phiên làm việc SQLAlchemy (tự động khởi tạo nếu None).
        storage_service: Service lưu trữ MinIO (tự động khởi tạo nếu None).
        details_limit: Ngưỡng tối đa các bản ghi chi tiết trong mỗi danh sách (mặc định 1000).

    Trả về:
        ReconciliationReport chứa các chỉ số đối soát, cờ is_clean và các danh sách chi tiết.
    """
    start_time = time.perf_counter()

    factory = session_factory or get_default_session_factory()
    storage = storage_service or MinioService()

    # Bước 1: Đọc toàn bộ các bản ghi trong bảng instance (PostgreSQL 17)
    with factory() as session:
        instances: list[Instance] = session.execute(select(Instance)).scalars().all()

    db_total_instances = len(instances)
    stored_instances = [inst for inst in instances if inst.status == "stored"]
    db_stored_instances = len(stored_instances)

    # Lập chỉ mục các bản ghi trong CSDL theo object_key để tra cứu O(1)
    inst_by_key: dict[str, Instance] = {inst.object_key: inst for inst in instances}

    # Danh sách các bản ghi pending / failed (cảnh báo vận hành)
    stuck_raw: list[dict[str, Any]] = [
        {
            "sop_uid": inst.sop_uid,
            "object_key": inst.object_key,
            "status": inst.status,
            "error_message": inst.error_message,
        }
        for inst in instances
        if inst.status in ("pending", "failed")
    ]

    # Bước 2: Quét toàn bộ đối tượng vật lý trên MinIO bucket (1 lượt duy nhất)
    minio_objects: dict[str, int] = {}
    for obj in storage.list_objects(recursive=True):
        if not getattr(obj, "is_dir", False):
            minio_objects[obj.object_name] = obj.size

    minio_total_objects = len(minio_objects)

    # Bước 3: Đối soát chiều DB (stored) -> MinIO
    missing_in_minio_raw: list[dict[str, Any]] = []
    size_mismatch_raw: list[dict[str, Any]] = []

    for inst in stored_instances:
        if inst.object_key not in minio_objects:
            missing_in_minio_raw.append({
                "sop_uid": inst.sop_uid,
                "object_key": inst.object_key,
                "expected_size": inst.file_size,
                "sha256": inst.sha256,
            })
        else:
            minio_obj_size = minio_objects[inst.object_key]
            if inst.file_size != minio_obj_size:
                size_mismatch_raw.append({
                    "sop_uid": inst.sop_uid,
                    "object_key": inst.object_key,
                    "db_size": inst.file_size,
                    "minio_size": minio_obj_size,
                })

    # Bước 4: Đối soát chiều MinIO -> DB (orphan objects)
    # Các đối tượng trên MinIO không khớp với bất kỳ bản ghi instance có status == 'stored' nào trong DB
    orphan_in_minio_raw: list[dict[str, Any]] = []
    for obj_name, obj_size in minio_objects.items():
        matched_inst = inst_by_key.get(obj_name)
        if matched_inst is None or matched_inst.status != "stored":
            orphan_in_minio_raw.append({
                "object_key": obj_name,
                "minio_size": obj_size,
                "db_status": matched_inst.status if matched_inst else None,
            })

    # Bước 5: Đếm tổng số lượng thực tế 100% trước khi cắt ngưỡng details_limit
    missing_in_minio_count = len(missing_in_minio_raw)
    size_mismatch_count = len(size_mismatch_raw)
    orphan_in_minio_count = len(orphan_in_minio_raw)
    stuck_instances_count = len(stuck_raw)

    # Quy tắc bắt buộc: is_clean = (missing_in_minio_count == 0) and (size_mismatch_count == 0) and (orphan_in_minio_count == 0)
    is_clean = (
        missing_in_minio_count == 0
        and size_mismatch_count == 0
        and orphan_in_minio_count == 0
    )

    # Bước 6: Sắp xếp tất định và áp dụng giới hạn ngưỡng details_limit
    missing_in_minio_raw.sort(key=lambda x: (x["object_key"] or "", x["sop_uid"]))
    size_mismatch_raw.sort(key=lambda x: (x["object_key"] or "", x["sop_uid"]))
    orphan_in_minio_raw.sort(key=lambda x: x["object_key"])
    stuck_raw.sort(key=lambda x: (x["object_key"] or "", x["sop_uid"]))

    duration_seconds = time.perf_counter() - start_time

    return ReconciliationReport(
        is_clean=is_clean,
        db_total_instances=db_total_instances,
        db_stored_instances=db_stored_instances,
        minio_total_objects=minio_total_objects,
        missing_in_minio_count=missing_in_minio_count,
        size_mismatch_count=size_mismatch_count,
        orphan_in_minio_count=orphan_in_minio_count,
        stuck_instances_count=stuck_instances_count,
        duration_seconds=duration_seconds,
        details_limit=details_limit,
        missing_in_minio=missing_in_minio_raw[:details_limit],
        size_mismatch=size_mismatch_raw[:details_limit],
        orphan_in_minio=orphan_in_minio_raw[:details_limit],
        stuck_instances=stuck_raw[:details_limit],
    )
