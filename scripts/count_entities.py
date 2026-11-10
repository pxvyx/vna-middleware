"""
Script đếm số lượng thực thể hiện có trong CSDL VNA PostgreSQL.
"""
import sys
from pathlib import Path

# Cấu hình stdout UTF-8 cho Windows console
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Đảm bảo import được app package
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from sqlalchemy import text
from app.ingestion.service import get_default_session_factory
from app import config

def main():
    print(f"=== ĐANG KẾT NỐI TỚI DATABASE: {config.DB_NAME} (Port {config.DB_PORT}) ===")
    factory = get_default_session_factory()
    with factory() as session:
        pat_count = session.execute(text("SELECT count(*) FROM patient")).scalar()
        std_count = session.execute(text("SELECT count(*) FROM study")).scalar()
        ser_count = session.execute(text("SELECT count(*) FROM series")).scalar()
        inst_count = session.execute(text("SELECT count(*) FROM instance")).scalar()
        audit_count = session.execute(text("SELECT count(*) FROM ingestion_audit")).scalar()

        # Đếm chi tiết theo trạng thái instance
        stored_inst = session.execute(text("SELECT count(*) FROM instance WHERE status = 'stored'")).scalar()
        pending_inst = session.execute(text("SELECT count(*) FROM instance WHERE status = 'pending'")).scalar()
        failed_inst = session.execute(text("SELECT count(*) FROM instance WHERE status = 'failed'")).scalar()

        print(f"1. Patient        : {pat_count}")
        print(f"2. Study          : {std_count}")
        print(f"3. Series         : {ser_count}")
        print(f"4. Instance       : {inst_count} (stored={stored_inst}, pending={pending_inst}, failed={failed_inst})")
        print(f"5. IngestionAudit : {audit_count}")
        print("=================================================================")

        # Thống kê chi tiết theo từng Patient
        print("\n=== PHÂN BỔ DỮ LIỆU THEO TỪNG BỆNH NHÂN (PATIENT HIERARCHY) ===")
        rows = session.execute(text("""
            SELECT p.patient_id, p.name_raw, 
                   count(DISTINCT st.study_uid) as studies_count, 
                   count(DISTINCT se.series_uid) as series_count, 
                   count(i.sop_uid) as instances_count
            FROM patient p
            LEFT JOIN study st ON st.patient_fk = p.id
            LEFT JOIN series se ON se.study_uid = st.study_uid
            LEFT JOIN instance i ON i.series_uid = se.series_uid
            GROUP BY p.patient_id, p.name_raw
            ORDER BY instances_count DESC
        """)).fetchall()

        for r in rows:
            p_id, name, n_studies, n_series, n_inst = r
            name_str = name if name else "(Khuyết tên)"
            print(f"- Patient ID: {p_id:<20} | Tên: {name_str:<22} | Studies: {n_studies} | Series: {n_series:<2} | Instances: {n_inst}")
        print("=================================================================")

if __name__ == "__main__":
    main()
