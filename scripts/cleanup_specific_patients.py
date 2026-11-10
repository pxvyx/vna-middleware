"""
Script xóa sạch dữ liệu của bệnh nhân thử nghiệm (P001 - Phạm Xuân Vỹ)
và tập dữ liệu RIDER-1129164940 (Lung CT) khỏi CSDL PostgreSQL và MinIO,
để hệ thống chỉ lưu giữ tập dữ liệu lâm sàng sạch TCIA RIDER Breast MRI.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Đảm bảo import được app package
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from sqlalchemy import delete, select
from app import config
from app.ingestion.service import get_default_session_factory
from app.models.models import IngestionAudit, Instance, Patient, Series, Study
from app.services.storage import MinioService

TARGET_PATIENT_IDS = ["RIDER-1129164940", "P001"]


def main():
    print(f"=== ĐANG DỌN DẸP DỮ LIỆU CSDL: {config.DB_NAME} (Port {config.DB_PORT}) ===")
    factory = get_default_session_factory()
    storage = MinioService()

    with factory() as session:
        # 1. Tìm các Patient mục tiêu
        patients = session.execute(
            select(Patient).where(Patient.patient_id.in_(TARGET_PATIENT_IDS))
        ).scalars().all()

        if not patients:
            print("Không tìm thấy bệnh nhân nào khớp với danh sách cần xóa.")
            return

        patient_uuids = [p.id for p in patients]
        patient_names = [f"{p.patient_id} ({p.name_raw})" for p in patients]
        print(f"Bệnh nhân được chọn để xóa: {patient_names}")

        # 2. Tìm Study liên quan
        studies = session.execute(
            select(Study).where(Study.patient_fk.in_(patient_uuids))
        ).scalars().all()
        study_uids = [st.study_uid for st in studies]

        # 3. Tìm Series liên quan
        series_list = session.execute(
            select(Series).where(Series.study_uid.in_(study_uids))
        ).scalars().all()
        series_uids = [se.series_uid for se in series_list]

        # 4. Tìm Instance liên quan
        instances = session.execute(
            select(Instance).where(Instance.series_uid.in_(series_uids))
        ).scalars().all()
        sop_uids = [i.sop_uid for i in instances]
        object_keys = [i.object_key for i in instances]

        print(
            f"Tìm thấy: {len(patients)} bệnh nhân, {len(studies)} ca khám, "
            f"{len(series_list)} chuỗi ảnh, {len(instances)} tệp ảnh."
        )

        # 5. Xóa các đối tượng vật lý trên MinIO
        deleted_minio_count = 0
        for key in object_keys:
            try:
                storage.client.remove_object(storage.bucket, key)
                deleted_minio_count += 1
            except Exception as err:
                print(f"Cảnh báo: Không thể xóa object MinIO '{key}': {err}")
        print(f"Đã xóa {deleted_minio_count}/{len(object_keys)} objects trên MinIO ({storage.bucket}).")

        # 6. Xóa dữ liệu trong CSDL theo thứ tự ràng buộc khóa ngoại (RESTRICT)
        if sop_uids:
            session.execute(
                delete(IngestionAudit).where(
                    (IngestionAudit.sop_uid.in_(sop_uids))
                    | (IngestionAudit.study_uid.in_(study_uids))
                )
            )
            session.execute(delete(Instance).where(Instance.sop_uid.in_(sop_uids)))
        if series_uids:
            session.execute(delete(Series).where(Series.series_uid.in_(series_uids)))
        if study_uids:
            session.execute(delete(Study).where(Study.study_uid.in_(study_uids)))
        session.execute(delete(Patient).where(Patient.id.in_(patient_uuids)))
        session.commit()

        print("Đã hoàn tất xóa sạch khỏi PostgreSQL và MinIO.")
        print("================================================================")


if __name__ == "__main__":
    main()
