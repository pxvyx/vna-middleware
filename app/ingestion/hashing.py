import hashlib
from dataclasses import dataclass
from pathlib import Path

CHUNK_SIZE = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class FileHashResult:
    sha256: str
    file_size: int


def compute_file_sha256(path: str | Path, chunk_size: int = CHUNK_SIZE) -> FileHashResult:
    """Read file in 1 MiB chunks and return lowercase SHA-256 and exact byte count."""
    hasher = hashlib.sha256()
    total_bytes = 0
    file_path = Path(path)

    with file_path.open("rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
            total_bytes += len(chunk)

    return FileHashResult(sha256=hasher.hexdigest().lower(), file_size=total_bytes)