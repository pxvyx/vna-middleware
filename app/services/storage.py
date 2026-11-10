import io
from pathlib import Path
from minio import Minio
from minio.error import S3Error
from app import config


def generate_object_key(study_uid: str, series_uid: str, sop_uid: str) -> str:
    """
    Sinh object_key lưu trữ trên MinIO theo đúng cấu trúc thư mục phân cấp.
    Độ dài tối đa: 64 + 1 + 64 + 1 + 64 + 4 = 198 ký tự.
    Phù hợp với cột VARCHAR(256) trong CSDL.
    """
    if not all([study_uid, series_uid, sop_uid]):
        raise ValueError("Thiếu UID để tạo object_key. Cả 3 UID đều bắt buộc.")

    return f"{study_uid}/{series_uid}/{sop_uid}.dcm"


class MinioService:
    def __init__(
        self,
        bucket_name: str | None = None,
        minio_client: Minio | None = None,
    ):
        self.client = minio_client or Minio(
            config.MINIO_URL,
            access_key=config.MINIO_ACCESS_KEY,
            secret_key=config.MINIO_SECRET_KEY,
            secure=config.MINIO_SECURE,
        )
        self.bucket = bucket_name or config.MINIO_BUCKET_NAME

    def check_exists(self, object_key: str) -> bool:
        """Kiểm tra xem file đã tồn tại trên MinIO chưa."""
        try:
            self.client.stat_object(self.bucket, object_key)
            return True
        except S3Error as err:
            if err.code == "NoSuchKey":
                return False
            raise err  # Quăng lỗi nếu là lỗi khác (mạng, quyền...)

    def stat_object(self, object_key: str):
        """Lấy metadata/thông tin object trên MinIO."""
        return self.client.stat_object(self.bucket, object_key)

    def list_objects(self, prefix: str | None = None, recursive: bool = True):
        """
        Liệt kê toàn bộ các đối tượng trong bucket (hỗ trợ recursive=True).
        Trả về iterator các đối tượng MinIO (có object_name, size, v.v.).
        """
        return self.client.list_objects(self.bucket, prefix=prefix, recursive=recursive)

    def upload_file(self, object_key: str, file_path: str | Path) -> str:
        """
        Upload một file vật lý lên MinIO.
        Hành vi mặc định của fput_object là ghi đè nếu key đã tồn tại (hỗ trợ lũy đẳng).
        """
        self.client.fput_object(
            bucket_name=self.bucket,
            object_name=object_key,
            file_path=str(file_path),
        )
        return object_key

    def upload_bytes(self, object_key: str, file_bytes: bytes) -> str:
        """Upload từ bộ nhớ (Bytes) lên MinIO."""
        data = io.BytesIO(file_bytes)
        self.client.put_object(
            bucket_name=self.bucket,
            object_name=object_key,
            data=data,
            length=len(file_bytes),
        )
        return object_key
