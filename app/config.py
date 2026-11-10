import os
from dotenv import load_dotenv

load_dotenv()

# Cấu hình SQLAlchemy URL (Lưu ý: driver psycopg dùng cho psycopg3)
DB_USER = os.getenv("POSTGRES_USER", "vna_admin")
DB_PASS = os.getenv("POSTGRES_PASSWORD", "vna_secure_password")
DB_HOST = os.getenv("POSTGRES_HOST", "localhost")
DB_PORT = os.getenv("POSTGRES_PORT", "5433")
DB_NAME = os.getenv("POSTGRES_DB", "vna_dev")

SQLALCHEMY_DATABASE_URI = f"postgresql+psycopg://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"


# MINIO CONFIGURATION
MINIO_URL = os.getenv("MINIO_URL", "localhost:9000") # Không có http://
MINIO_ACCESS_KEY = os.getenv("MINIO_ROOT_USER", "admin")
MINIO_SECRET_KEY = os.getenv("MINIO_ROOT_PASSWORD", "admin12345")
MINIO_BUCKET_NAME = os.getenv("MINIO_BUCKET_NAME", "dicom-bucket")
MINIO_SECURE = os.getenv("MINIO_SECURE", "False").lower() in ("true", "1", "t")

DEFAULT_TIMEZONE: str = os.getenv("DEFAULT_TIMEZONE", "+07:00")

# Thêm vào cuối file app/config.py
TCIA_4D_LUNG_DIR = os.getenv("TCIA_4D_LUNG_DIR", "")
TCIA_BREAST_MRI_DIR = os.getenv("TCIA_BREAST_MRI_DIR", "")