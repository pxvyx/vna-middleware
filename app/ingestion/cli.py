"""
Giao diện dòng lệnh (CLI) cho hệ thống nạp dữ liệu VNA.
Hỗ trợ hai chế độ hoạt động:
  1. Chế độ Thư mục Hàng loạt (Batch Directory Mode): Tự động kích hoạt khi đường dẫn là một thư mục.
  2. Chế độ Đơn tệp (Single-File Mode): Dành cho tệp DICOM đơn lẻ hoặc kiểm tra tệp không tồn tại.

Tuân thủ quy tắc mã thoát nghiêm ngặt:
  - Mã 0: Thành công hoàn toàn (STORED hoặc DUPLICATE; với lô: không có tệp nào bị REJECTED, CONFLICT hay FAILED).
  - Mã 1: Dữ liệu bị từ chối hoặc xung đột (REJECTED hoặc CONFLICT; với lô: có ít nhất 1 tệp REJECTED/CONFLICT và 0 FAILED).
  - Mã 2: Lỗi hạ tầng hoặc tệp thất bại (FAILED; với lô: có ít nhất 1 tệp FAILED hoặc mất kết nối DB/MinIO).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from pathlib import Path
from sqlalchemy.exc import SQLAlchemyError

from app.ingestion.batch import BatchIngestResult, ingest_directory
from app.ingestion.reconciler import ReconciliationReport, reconcile_storage
from app.ingestion.service import IngestResult, MetadataUpdatePolicy, ingest_file


def _handle_batch_mode(
    dir_path: Path,
    batch_id: uuid.UUID,
    policy: MetadataUpdatePolicy,
    report_json: str | None,
) -> int:
    """
    Xử lý nạp hàng loạt cho chế độ thư mục (Batch Directory Mode).

    Các bước thực hiện:
      1. Gọi hàm điều phối lô `ingest_directory`.
      2. In bản tóm tắt kết quả lô rõ ràng ra stdout.
      3. Nếu người dùng chỉ định `--report-json`, xuất dữ liệu thống kê ra tệp JSON.
      4. Quyết định mã thoát (Exit Code) dựa trên kết quả thống kê lô:
         - Mã 2: Có ít nhất 1 tệp FAILED (hoặc lỗi hạ tầng).
         - Mã 1: Không có tệp FAILED nhưng có tệp REJECTED hoặc CONFLICT.
         - Mã 0: Toàn bộ các tệp đều STORED hoặc DUPLICATE (hoặc thư mục chỉ có tệp skipped).

    Tham số:
        dir_path: Đường dẫn thư mục cần nạp.
        batch_id: Mã UUID định danh duy nhất cho toàn bộ lô.
        policy: Chính sách cập nhật siêu dữ liệu (preserve, supplement, merge).
        report_json: Đường dẫn tệp JSON để lưu báo cáo (nếu có).

    Trả về:
        Mã thoát (0, 1 hoặc 2).
    """
    try:
        result: BatchIngestResult = ingest_directory(
            dir_path,
            batch_id=batch_id,
            update_policy=policy,
        )
    except (SQLAlchemyError, OSError) as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2

    # In bản tóm tắt kết quả lô ra stdout phục vụ giám sát và kiểm thử
    print(
        f"BATCH_SUMMARY batch_id={result.batch_id} "
        f"total_discovered={result.total_discovered} "
        f"processed={result.processed} "
        f"skipped={result.skipped} "
        f"stored={result.stored} "
        f"duplicate={result.duplicate} "
        f"conflict={result.conflict} "
        f"rejected={result.rejected} "
        f"failed={result.failed} "
        f"metadata_updated={result.metadata_updated} "
        f"duration_seconds={result.duration_seconds:.4f}"
    )

    # Nếu có tùy chọn --report-json, xuất cấu trúc thống kê chi tiết ra file JSON
    if report_json:
        try:
            out_file = Path(report_json)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(result.to_dict(), f, indent=2, ensure_ascii=False)
        except OSError as exc:
            print(f"FAILED_TO_WRITE_REPORT_JSON {exc}", file=sys.stderr)
            return 2

    # Áp dụng quy tắc mã thoát nghiêm ngặt cho chế độ thư mục
    if result.failed > 0:
        return 2

    if result.rejected > 0 or result.conflict > 0:
        return 1

    return 0


def _handle_single_file_mode(
    file_path: str,
    batch_id: uuid.UUID,
    policy: MetadataUpdatePolicy,
    report_json: str | None,
) -> int:
    """
    Xử lý nạp cho chế độ tệp đơn (Single-File Mode).

    Bảo toàn 100% định dạng xuất 1 dòng ra stdout từ Tuần 5 và Tuần 6 để không làm
    phá vỡ bất kỳ bài kiểm thử tự động nào trước đó.

    Tham số:
        file_path: Đường dẫn tệp DICOM (hoặc đường dẫn không tồn tại để kiểm tra FILE_NOT_FOUND).
        batch_id: Mã định danh giao dịch nạp.
        policy: Chính sách cập nhật siêu dữ liệu.
        report_json: Đường dẫn tệp JSON để lưu báo cáo (nếu có).

    Trả về:
        Mã thoát (0, 1 hoặc 2).
    """
    try:
        result: IngestResult = ingest_file(
            file_path,
            batch_id,
            update_policy=policy,
        )
    except (SQLAlchemyError, OSError) as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2

    # Nếu có yêu cầu ghi báo cáo JSON cho tệp đơn
    if report_json:
        try:
            out_file = Path(report_json)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            single_payload = {
                "batch_id": str(batch_id),
                "status": result.status,
                "reason_code": result.reason_code,
                "message": result.message,
                "details": result.details,
                "sha256": result.sha256,
                "file_size": result.file_size,
                "sop_uid": result.sop_uid,
                "study_uid": result.study_uid,
                "object_key": result.object_key,
                "metadata_updated": result.metadata_updated,
            }
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(single_payload, f, indent=2, ensure_ascii=False)
        except OSError as exc:
            print(f"FAILED_TO_WRITE_REPORT_JSON {exc}", file=sys.stderr)
            return 2

    # Xuất định dạng 1 dòng ra stdout và trả về mã thoát theo chuẩn Tuần 5 & 6
    if result.status == "STORED":
        print(f"STORED sop_uid={result.sop_uid} sha256={result.sha256} object_key={result.object_key}")
        return 0

    if result.status == "DUPLICATE":
        print(f"DUPLICATE sop_uid={result.sop_uid} sha256={result.sha256}")
        return 0

    if result.status == "CONFLICT":
        sha_existing = result.details.get("sha256_existing", "") if result.details else ""
        print(f"CONFLICT sop_uid={result.sop_uid} sha256_incoming={result.sha256} sha256_existing={sha_existing}")
        return 1

    if result.status == "REJECTED":
        print(f"REJECTED {result.reason_code} {result.message}")
        return 1

    if result.status == "FAILED":
        print(f"FAILED sop_uid={result.sop_uid} error={result.message}")
        return 2

    # Trạng thái không xác định
    print(f"UNKNOWN_STATUS {result.status} {result.message}")
    return 2


def _handle_reconcile_mode(report_json: str | None) -> int:
    """
    Xử lý đối soát toàn vẹn dữ liệu hai chiều giữa PostgreSQL 17 và MinIO (--reconcile).

    Tham số:
        report_json: Đường dẫn tệp JSON để lưu báo cáo đối soát chi tiết (nếu có).

    Trả về:
        0 nếu is_clean là True, 1 nếu is_clean là False, 2 nếu lỗi hạ tầng.
    """
    try:
        report: ReconciliationReport = reconcile_storage()
    except (SQLAlchemyError, OSError) as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"INFRASTRUCTURE_ERROR {exc}", file=sys.stderr)
        return 2

    # In đúng 1 dòng chuẩn hóa ra stdout (Bắt buộc theo đặc tả):
    print(
        f"RECONCILE_SUMMARY is_clean={report.is_clean} "
        f"db_total={report.db_total_instances} "
        f"db_stored={report.db_stored_instances} "
        f"minio_objects={report.minio_total_objects} "
        f"missing_in_minio={report.missing_in_minio_count} "
        f"size_mismatch={report.size_mismatch_count} "
        f"orphan_in_minio={report.orphan_in_minio_count} "
        f"stuck_instances={report.stuck_instances_count} "
        f"duration_seconds={report.duration_seconds:.4f}"
    )

    if report_json:
        try:
            out_file = Path(report_json)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(report.to_dict(), f, indent=2, ensure_ascii=False)
        except OSError as exc:
            print(f"FAILED_TO_WRITE_REPORT_JSON {exc}", file=sys.stderr)
            return 2

    if report.is_clean:
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    """
    Điểm vào chính (CLI Entrypoint) của tiến trình nạp dữ liệu VNA.

    Cú pháp:
        python -m app.ingestion.cli <path> [--update-policy POLICY] [--report-json REPORT_JSON]
        python -m app.ingestion.cli --reconcile [--report-json REPORT_JSON]
    """
    # Cấu hình log chỉ ghi từ mức WARNING vào stderr để giữ stdout sạch cho kết quả CLI
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    parser = argparse.ArgumentParser(
        prog="python -m app.ingestion.cli",
        description="Ingest a single DICOM file or an entire directory into VNA PostgreSQL metadata store and MinIO, or reconcile storage integrity.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to a single .dcm file or a directory to ingest",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Chạy đối soát toàn vẹn dữ liệu giữa PostgreSQL và MinIO",
    )
    parser.add_argument(
        "--update-policy",
        choices=["preserve", "supplement", "merge"],
        default="supplement",
        help="Metadata update policy for patient/study/series (default: supplement)",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="Optional path to output detailed batch summary or reconciliation report as a JSON file",
    )
    args = parser.parse_args(argv)

    if args.reconcile:
        return _handle_reconcile_mode(args.report_json)

    if not args.path:
        parser.error("the following arguments are required: path (hoặc sử dụng cờ --reconcile)")

    batch_id = uuid.uuid4()
    policy = MetadataUpdatePolicy(args.update_policy)
    target_path = Path(args.path)

    # Phân nhánh tự động:
    # 1. Nếu path là thư mục đang tồn tại trên đĩa -> Chế độ Thư mục Hàng loạt (Batch Mode)
    if target_path.is_dir():
        return _handle_batch_mode(target_path, batch_id, policy, args.report_json)

    # 2. Nếu path là tệp hoặc đường dẫn không tồn tại -> Chế độ Đơn tệp (Single-File Mode)
    # (Giữ các đường dẫn không tồn tại đi qua ingest_file để kiểm tra lỗi FILE_NOT_FOUND)
    return _handle_single_file_mode(args.path, batch_id, policy, args.report_json)


if __name__ == "__main__":
    sys.exit(main())
