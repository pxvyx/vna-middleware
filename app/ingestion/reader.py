import logging
from pathlib import Path
import pydicom
from pydicom.dataset import Dataset
from pydicom.errors import InvalidDicomError
from pydicom.tag import Tag

logger = logging.getLogger(__name__)

# Danh sách 18 tag cố định theo Mục 4.2
ALLOWED_TAGS: list[Tag] = [
    Tag(0x0008, 0x0005),  # SpecificCharacterSet
    Tag(0x0008, 0x0016),  # SOPClassUID
    Tag(0x0008, 0x0018),  # SOPInstanceUID
    Tag(0x0008, 0x0020),  # StudyDate
    Tag(0x0008, 0x0030),  # StudyTime
    Tag(0x0008, 0x0050),  # AccessionNumber
    Tag(0x0008, 0x0060),  # Modality
    Tag(0x0008, 0x1030),  # StudyDescription
    Tag(0x0008, 0x103E),  # SeriesDescription
    Tag(0x0010, 0x0010),  # PatientName
    Tag(0x0010, 0x0020),  # PatientID
    Tag(0x0010, 0x0021),  # IssuerOfPatientID
    Tag(0x0010, 0x0030),  # PatientBirthDate
    Tag(0x0010, 0x0040),  # PatientSex
    Tag(0x0020, 0x000D),  # StudyInstanceUID
    Tag(0x0020, 0x000E),  # SeriesInstanceUID
    Tag(0x0020, 0x0011),  # SeriesNumber
    Tag(0x0020, 0x0013),  # InstanceNumber
]


class ReaderError(Exception):
    """Base exception for DicomReader errors."""

    reason_code: str = "READ_ERROR"

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


class FileNotFoundReadError(ReaderError):
    reason_code = "FILE_NOT_FOUND"


class NotDicomError(ReaderError):
    reason_code = "NOT_DICOM"


class DicomReadError(ReaderError):
    reason_code = "READ_ERROR"


class DicomReader:
    """Two-step DICOM reader loading only allowed metadata tags without pixel data."""

    def read(self, path: str | Path) -> Dataset:
        file_path = Path(path)
        if not file_path.exists() or not file_path.is_file():
            raise FileNotFoundReadError(
                f"File does not exist or is not a regular file: {file_path}",
                detail=str(file_path),
            )

        try:
            ds = pydicom.dcmread(
                file_path,
                stop_before_pixels=True,
                specific_tags=ALLOWED_TAGS,
                force=False,
            )
        except InvalidDicomError as exc:
            logger.warning(
                "Missing DICM preamble in %s (%s); retrying with force=True",
                file_path,
                exc,
            )
            try:
                ds = pydicom.dcmread(
                    file_path,
                    stop_before_pixels=True,
                    specific_tags=ALLOWED_TAGS,
                    force=True,
                )
            except InvalidDicomError as force_exc:
                raise NotDicomError(
                    f"Not a valid DICOM file: {force_exc}",
                    detail=str(force_exc),
                ) from force_exc
            except (OSError, EOFError, ValueError, TypeError, LookupError, UnicodeError) as io_exc:
                raise DicomReadError(
                    f"Corrupted or unreadable file on force read: {io_exc}",
                    detail=str(io_exc),
                ) from io_exc

            # Khi dùng force=True trên file rác (VD: file text ngẫu nhiên), pydicom có thể
            # trả về Dataset rỗng hoặc các tag lạ không nằm trong ALLOWED_TAGS.
            if len(ds) == 0:
                raise NotDicomError(
                    "Dataset is empty after reading with force=True",
                    detail="Empty dataset after force=True",
                )
        except (OSError, EOFError, ValueError, TypeError, LookupError, UnicodeError) as exc:
            raise DicomReadError(
                f"Read/IO error while parsing DICOM: {exc}",
                detail=str(exc),
            ) from exc
        except Exception as exc:
            raise DicomReadError(
                f"Unexpected error reading DICOM: {exc}",
                detail=str(exc),
            ) from exc

        return ds