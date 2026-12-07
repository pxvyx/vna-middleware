import uuid
from datetime import date, time, datetime
from sqlalchemy import (
    String, Integer, BigInteger, Date, Time, DateTime, 
    ForeignKey, CheckConstraint, UniqueConstraint, Index, text
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID, JSONB
from app.models.base import Base

class Patient(Base):
    __tablename__ = "patient"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))
    patient_id: Mapped[str] = mapped_column(String(64), nullable=False)
    issuer: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    name_raw: Mapped[str | None] = mapped_column(String(200), nullable=True)
    family_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    given_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    sex: Mapped[str | None] = mapped_column(String(1), nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), nullable=False)

    studies: Mapped[list["Study"]] = relationship(back_populates="patient", passive_deletes="all")

    __table_args__ = (
        CheckConstraint("length(patient_id) > 0", name="patient_id_not_empty"),
        CheckConstraint("sex IN ('M', 'F', 'O')", name="sex_valid_values"),
        UniqueConstraint("patient_id", "issuer"),
    )

class Study(Base):
    __tablename__ = "study"

    study_uid: Mapped[str] = mapped_column(String(64), primary_key=True)
    patient_fk: Mapped[uuid.UUID] = mapped_column(ForeignKey("patient.id", ondelete="RESTRICT"), nullable=False)
    study_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    study_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    accession_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    description: Mapped[str | None] = mapped_column(String(64), nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), nullable=False)

    patient: Mapped["Patient"] = relationship(back_populates="studies")
    series: Mapped[list["Series"]] = relationship(back_populates="study", passive_deletes="all")

    __table_args__ = (
        Index("ix_study_patient_fk", "patient_fk"),
        Index("ix_study_study_date", "study_date"),
    )

class Series(Base):
    __tablename__ = "series"

    series_uid: Mapped[str] = mapped_column(String(64), primary_key=True)
    study_uid: Mapped[str] = mapped_column(ForeignKey("study.study_uid", ondelete="RESTRICT"), nullable=False)
    modality: Mapped[str] = mapped_column(String(16), nullable=False)
    series_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    description: Mapped[str | None] = mapped_column(String(64), nullable=True)

    study: Mapped["Study"] = relationship(back_populates="series")
    instances: Mapped[list["Instance"]] = relationship(back_populates="series", passive_deletes="all")

    __table_args__ = (
        Index("ix_series_study_uid", "study_uid"),
        Index("ix_series_modality", "modality"),
    )

class Instance(Base):
    __tablename__ = "instance"

    sop_uid: Mapped[str] = mapped_column(String(64), primary_key=True)
    series_uid: Mapped[str] = mapped_column(ForeignKey("series.series_uid", ondelete="RESTRICT"), nullable=False)
    sop_class_uid: Mapped[str] = mapped_column(String(64), nullable=False)
    instance_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    object_key: Mapped[str] = mapped_column(String(256), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending", server_default="pending")
    error_message: Mapped[str | None] = mapped_column(String, nullable=True)
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    series: Mapped["Series"] = relationship(back_populates="instances")

    __table_args__ = (
        CheckConstraint("length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'", name="sha256_format"),
        CheckConstraint("file_size >= 0", name="file_size_non_negative"),
        CheckConstraint("status IN ('pending', 'stored', 'failed')", name="status_valid_values"),
        # Cấu trúc logic: (Nếu stored thì phải có ingested_at) VÀ (Nếu có error_message thì phải là failed)
        CheckConstraint("status != 'stored' OR ingested_at IS NOT NULL", name="stored_requires_ingested_at"),
        CheckConstraint("error_message IS NULL OR status = 'failed'", name="error_message_only_on_failed"),
        Index("ix_instance_series_uid", "series_uid"),
        Index("ix_instance_status", "status"),
    )

class IngestionAudit(Base):
    __tablename__ = "ingestion_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), nullable=False)
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    
    sop_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    study_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_path: Mapped[str | None] = mapped_column(String, nullable=True)
    sha256_incoming: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sha256_existing: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message: Mapped[str | None] = mapped_column(String, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('STORED', 'DUPLICATE', 'CONFLICT', 'FAILED', 'REJECTED', 'METADATA_UPDATED')", 
            name="event_type_valid_values"
        ),
        Index("ix_audit_batch_id", "batch_id"),
        Index("ix_audit_sop_uid", "sop_uid"),
    )