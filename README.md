# VNA Middleware — Hệ thống Lưu trữ Ảnh Y tế Trung lập (HL7 FHIR R4)

Hệ thống **VNA Middleware** (Vendor Neutral Archive) tiếp nhận tệp DICOM theo luồng giao dịch 2 pha an toàn vào **PostgreSQL 17** (siêu dữ liệu & nhật ký kiểm toán) và **MinIO** (lưu trữ nhị phân S3-compatible), đối soát toàn vẹn hai chiều, và cung cấp RESTful API chỉ đọc chuẩn **HL7 FHIR R4 (`v4.0.1`)** kèm **Giao diện Web HTML** phục vụ demo & tra cứu nhanh.

---

## 1. Tổng quan Kiến trúc

- **Nạp dữ liệu DICOM 2 pha (`app/ingestion/*`):** Băm SHA-256 streaming `1 MiB`, đọc chọn lọc 18 tag (`stop_before_pixels=True`), thẩm định 7 mức ưu tiên (gồm kiểm tra leading zero UID theo DICOM PS3.5), giao dịch 2 pha (`pending` $\rightarrow$ upload MinIO $\rightarrow$ `stored` + diff siêu dữ liệu cha nguyên tử), chính sách `MetadataUpdatePolicy` (`preserve`, `supplement`, `merge`) và nhật ký kiểm toán cô lập lỗi (`ingestion_audit`).
- **Đối soát hai chiều (`app/ingestion/reconciler.py`):** Quét 1 lượt MinIO và đối chiếu $O(1)$ với PostgreSQL 17 (`missing_in_minio`, `size_mismatch`, `orphan_in_minio`, `stuck_instances`).
- **Tầng HL7 FHIR R4 chỉ đọc (`/fhir/*`):** Dùng `fhir.resources.R4B` trên Pydantic v2, `FhirRepository` chống $N+1$ (`selectinload` + `with_loader_criteria`), chuẩn `application/fhir+json` và chuẩn hóa lỗi `OperationOutcome`.
- **Tầng Upload & Web Console tách biệt khỏi `/fhir/*`:**
  - `POST /api/ingest`: Nhận 1 hoặc nhiều tệp DICOM (form field `files`), streaming `1 MiB` ra thư mục tạm, giới hạn `100 MiB / tệp` và `50 tệp / lượt`, dọn file handle ngay sau từng tệp.
  - `GET /`: Giao diện Web HTML/CSS/JS thuần (chạy offline 100%, không CDN) cho phép nạp DICOM, tra cứu `Patient` / `ImagingStudy`, xem cây `Study -> Series -> Instance` kèm MinIO `object-key`, và kiểm tra JSON thô.
- **Trạng thái nghiệm thu cuối Tuần 13 (Code Freeze):**
  - `121/121 pytest PASSED` (cô lập trên `vna_test` & `vna-test-bucket`).
  - **HL7 FHIR Validator `7.0.10`** (`-version 4.0.1`, `https://tx.fhir.org`): **29/29 tệp dương tính PASS (0 Errors)**, **3/3 tệp âm tính CAUGHT**.
  - `vna_dev`: `7 Patient / 12 Study / 52 Series / 3.432 Instance` — đối soát `--reconcile` đạt **Zero Drift (`is_clean=True`)**.

---

## 2. Yêu cầu Hệ thống & Cấu hình Biến Môi trường

- **Docker Desktop** (Compose v2) — để chạy trọn gói cả ngăn xếp `db`, `minio`, `minio-init`, `api`.
- **Python 3.12+** (đã phát triển trên `3.12.9`, Windows 11 8GB RAM / 256GB SSD) — nếu chạy local CLI, test hoặc benchmark.
- Sao chép tệp mẫu cấu hình:
  ```powershell
  Copy-Item .env.example .env
  ```
- Các biến chính trong [.env.example](file:///c:/Users/aduma/projects/da2/.env.example):
  | Biến | Mặc định | Ý nghĩa |
  | :--- | :--- | :--- |
  | `POSTGRES_USER` / `POSTGRES_PASSWORD` | `vna_admin` / `vna_secure_password` | Tài khoản PostgreSQL 17 |
  | `POSTGRES_DB` | `vna_dev` | CSDL chính (`vna_test` được tạo sẵn bởi `docker/initdb/init-db.sql`) |
  | `POSTGRES_PORT` | `5433` | Cổng PostgreSQL ánh xạ ra host (tránh đụng `5432`) |
  | `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` | `admin` / `admin12345` | Tài khoản MinIO |
  | `MINIO_BUCKET_NAME` | `dicom-bucket` | Bucket lưu trữ DICOM dev (`vna-test-bucket` cho test) |
  | `MINIO_PORT` / `MINIO_CONSOLE_PORT` | `9000` / `9001` | Cổng S3 API & MinIO Console |
  | `API_PORT` | `8000` | Cổng FastAPI & Web UI ánh xạ ra host |
  | `DEFAULT_TIMEZONE` | `+07:00` | Múi giờ mặc định cho `ImagingStudy.started` |
  | `MAX_UPLOAD_FILE_BYTES` | `104857600` | Giới hạn kích thước mỗi tệp tại `POST /api/ingest` (`100 MiB`) |
  | `MAX_UPLOAD_FILES_PER_REQUEST` | `50` | Giới hạn số tệp tối đa mỗi lượt gửi tại `POST /api/ingest` |

---

## 3. Cách 1 — Khởi chạy Trọn gói 1 Lệnh bằng Docker Compose (Khuyến nghị)

```powershell
docker compose -f docker/docker-compose.yml up -d --build
```

Ngăn xếp gồm 4 dịch vụ trên cùng project `da2`:
- `vna_postgres` (`postgres:17-alpine`, volume `pgdata`, host `5433:5432`, có `healthcheck`).
- `vna_minio` (`cgr.dev/chainguard/minio:latest`, volume `minio_data`, host `9000:9000` & `9001:9001`).
- `vna_minio_init` (container chạy 1 lần tạo bucket `dicom-bucket`, sau đó `Exited (0)`).
- `vna_api` (`vna-middleware-api:1.0.0`, build từ `Dockerfile` nền `python:3.12-slim`, non-root `appuser`, host `8000:8000`): chờ `db` healthy và `minio-init` hoàn tất, tự động chạy `alembic upgrade head` rồi khởi động `uvicorn app.main:app --host 0.0.0.0 --port 8000`.

Kiểm tra trạng thái:
```powershell
docker compose -f docker/docker-compose.yml ps
```

Mở trên trình duyệt:
- **Giao diện Web VNA Console:** `http://localhost:8000/`
- **Tài liệu OpenAPI Swagger:** `http://localhost:8000/docs`
- **MinIO Console:** `http://localhost:9001/`

---

## 4. Cách 2 — Chạy Phát triển Cục bộ (Windows PowerShell / `.venv`)

```powershell
# 1. Tạo & kích hoạt virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Cài đặt phụ thuộc
pip install -r requirements.txt

# 3. Khởi động riêng PostgreSQL 17 & MinIO (nếu chưa chạy)
docker compose -f docker/docker-compose.yml up -d db minio minio-init

# 4. Chạy migration (đảm bảo ở revision 46ec7b26a56c)
.\.venv\Scripts\alembic upgrade head

# 5. Chạy FastAPI + Web UI cục bộ
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

---

## 5. Danh mục API Endpoints & Sử dụng CLI

### Bảng API Endpoints

| Method | Endpoint | Vai trò | Media Type | Mã HTTP chính |
| :---: | :--- | :--- | :--- | :--- |
| `GET` | `/` | Giao diện Web HTML (Upload DICOM & Tra cứu FHIR R4) | `text/html` | `200` |
| `GET` | `/health` | Kiểm tra liveness & kết nối PostgreSQL (`SELECT 1`) | `application/json` | `200`, `503` |
| `GET` | `/fhir/metadata` | `CapabilityStatement` chuẩn HL7 FHIR R4 (`4.0.1`) | `application/fhir+json` | `200` |
| `GET` | `/fhir/Patient` | Tìm kiếm `Patient` (`identifier`, `_count`, `_offset`) | `application/fhir+json` | `200`, `400` |
| `GET` | `/fhir/Patient/{patient_id}` | Đọc `Patient` theo UUID | `application/fhir+json` | `200`, `404` |
| `GET` | `/fhir/ImagingStudy` | Tìm kiếm `ImagingStudy` có ảnh `stored` (`subject`, `patient`, `modality`, `started`, `_count`, `_offset`) | `application/fhir+json` | `200`, `400` |
| `GET` | `/fhir/ImagingStudy/{study_uid}` | Đọc `ImagingStudy` theo `StudyInstanceUID` (kèm extension `object-key`) | `application/fhir+json` | `200`, `404` |
| `POST` | `/api/ingest` | Nạp 1 hoặc nhiều tệp DICOM (`multipart/form-data`, field duy nhất `files`, tùy chọn `update_policy`) | `application/json` | `201`, `200`, `207`, `400`, `409`, `422`, `502` |

> **Bất biến chỉ đọc:** Toàn bộ tuyến `/fhir/*` tuyệt đối chỉ đọc. Các thao tác ghi như `POST /fhir/Patient` hay `POST /fhir/ImagingStudy` trả `405 Method Not Allowed` dưới dạng `OperationOutcome` (`application/fhir+json`).

### Lệnh CLI nạp dữ liệu & đối soát

```powershell
# Nạp 1 tệp DICOM đơn lẻ
.\.venv\Scripts\python -m app.ingestion.cli <duong_dan_file.dcm> --update-policy supplement

# Nạp cả thư mục đệ quy (tự động xuất báo cáo JSON nếu truyền --report-json)
.\.venv\Scripts\python -m app.ingestion.cli <duong_dan_thu_muc> --update-policy supplement --report-json reports/batch.json

# Đối soát toàn vẹn hai chiều PostgreSQL 17 <-> MinIO
.\.venv\Scripts\python -m app.ingestion.cli --reconcile
```

---

## 6. Kịch bản Demo Upload Tuần 14 & Dọn dữ liệu Demo An toàn

1. Chuẩn bị tệp DICOM demo mang mã bệnh nhân riêng (ví dụ `P001`, **không** trùng với 7 bệnh nhân TCIA trên `vna_dev`).
2. Mở `http://localhost:8000/` $\rightarrow$ kéo thả tệp vào mục **1. Tiếp nhận tệp DICOM** $\rightarrow$ nhấn **Nạp DICOM lên VNA**:
   - Lần 1: `201 Created` (`STORED`).
   - Lần 2 (cùng tệp): `200 OK` (`DUPLICATE` — chứng minh lũy đẳng).
   - Bấm **Xem ImagingStudy** để xem cây `Study -> Series -> Instance` kèm `object-key` MinIO và JSON chuẩn FHIR R4.
3. **Dọn sạch bệnh nhân demo sau buổi bảo vệ bằng `scripts/cleanup_specific_patients.py`:**
   > **CẢNH BÁO AN TOÀN:** Script [cleanup_specific_patients.py](file:///c:/Users/aduma/projects/da2/scripts/cleanup_specific_patients.py) **không nhận tham số dòng lệnh** và hiện đang hardcode `TARGET_PATIENT_IDS = ["RIDER-1129164940", "P001"]`. **Bắt buộc mở tệp và sửa lại thành `TARGET_PATIENT_IDS = ["P001"]`** (loại bỏ `"RIDER-1129164940"` để không xóa nhầm 67 ảnh CT lâm sàng của tập TCIA RIDER Lung CT trên `vna_dev`) trước khi chạy:
   ```powershell
   .\.venv\Scripts\python scripts/cleanup_specific_patients.py
   .\.venv\Scripts\python -m app.ingestion.cli --reconcile
   ```
   Xác nhận kết quả đối soát quay về đúng `is_clean=True db_stored=3432 minio_objects=3432`.

---

## 7. Đo đạc Hiệu năng API (`scripts/benchmark_fhir_api.py`)

Chạy thuần chỉ đọc (`100% HTTP GET`) trên tập `3.432` ảnh (`vna_dev`), kiểm tra đồng thời `concurrency = [1, 5, 10, 20]` và tự động kiểm chứng chống $N+1$ trên dữ liệu thật:

```powershell
# Đảm bảo API đang lắng nghe trên cổng 8000 (Docker hoặc Uvicorn local)
$env:PYTHONPATH="."
.\.venv\Scripts\python -u scripts/benchmark_fhir_api.py --base-url http://127.0.0.1:8000
```

Đầu ra tự động lưu tại `reports/fhir_benchmark_results.json` và `reports/fhir_benchmark_summary.csv`. Các tùy chọn CLI: `--light-requests` (`200`), `--heavy-requests` (`50`), `--warmup` (`5`), `--concurrency` (`1,5,10,20`), `--skip-n-plus-1`.

---

## 8. Quy trình 4 Cổng Kiểm chứng Nghiệm thu

Trên máy **8GB RAM**, nếu container `vna_api` đang chạy, hãy tạm dừng riêng `api` trước khi chạy HL7 FHIR Validator (`-Xmx4g`) để đảm bảo đủ bộ nhớ:

```powershell
docker compose -f docker/docker-compose.yml stop api

# Cổng 1: Xuất 31 mẫu JSON HL7 FHIR R4 (chỉ đọc vna_dev + ca biên/âm tính in-memory)
$env:PYTHONPATH="."
.\.venv\Scripts\python scripts/export_fhir_samples.py

# Cổng 2: Kiểm định chính thức bằng HL7 FHIR Validator v7.0.10 (cần JDK >= 17 trong tools/ & kết nối tx.fhir.org)
$env:PYTHONPATH="."
.\.venv\Scripts\python -u scripts/run_fhir_validator.py

# Cổng 3: Toàn bộ bộ kiểm thử tự động (cô lập trên vna_test & vna-test-bucket)
$env:PYTHONPATH="."
.\.venv\Scripts\pytest -v

# Cổng 4: Đối soát toàn vẹn hai chiều PostgreSQL 17 <-> MinIO trên vna_dev
.\.venv\Scripts\python -m app.ingestion.cli --reconcile

# Bật lại container API sau khi nghiệm thu xong
docker compose -f docker/docker-compose.yml start api
```

---

## 9. Tài liệu Kỹ thuật Tham khảo

- [docs/architecture.md](file:///c:/Users/aduma/projects/da2/docs/architecture.md) — Kiến trúc hệ thống toàn diện (v1.5).
- [docs/week10_11_technical_report.md](file:///c:/Users/aduma/projects/da2/docs/week10_11_technical_report.md) — Báo cáo HL7 FHIR R4 Mapping & FastAPI.
- [docs/week12_technical_report.md](file:///c:/Users/aduma/projects/da2/docs/week12_technical_report.md) — Báo cáo Kiểm định HL7 FHIR Validator & `StructureDefinition`.
- [docs/week13_technical_report.md](file:///c:/Users/aduma/projects/da2/docs/week13_technical_report.md) — Báo cáo Tuần 13 (Web UI, `POST /api/ingest`, Benchmark & Docker Freeze).
