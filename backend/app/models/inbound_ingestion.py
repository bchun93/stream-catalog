"""Inbound arrivals. One row per received object, not a catalog title or media asset."""

import enum
from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.db_enums import str_enum


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ArrivalStatus(str, enum.Enum):
    REGISTERED = "registered"
    FAILED = "failed"


class InboundPackage(Base):
    """The folder a drop landed in, under the inbound prefix. Not an outbound buyer package."""

    __tablename__ = "inbound_packages"

    id: Mapped[int] = mapped_column(primary_key=True)
    folder_name: Mapped[str] = mapped_column(String(512))
    relative_prefix: Mapped[str] = mapped_column(String(1024), unique=True, index=True)
    storage_uri: Mapped[str] = mapped_column(String(2048))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    events: Mapped[list["IngestionEvent"]] = relationship(back_populates="package")


class IngestionEvent(Base):
    """One received object. Retries of the same S3 event update this row instead of inserting another."""

    __tablename__ = "ingestion_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_ingestion_events_idempotency"),
        Index(
            "ix_ingestion_events_object_identity",
            "bucket",
            "object_key",
            "version_id",
            "etag",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    bucket: Mapped[str] = mapped_column(String(255), index=True)
    object_key: Mapped[str] = mapped_column(String(1024), index=True)
    filename: Mapped[str] = mapped_column(String(1024))
    storage_uri: Mapped[str] = mapped_column(String(2048))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sequencer: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    status: Mapped[ArrivalStatus] = mapped_column(
        str_enum(ArrivalStatus), default=ArrivalStatus.REGISTERED, index=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="notification")
    package_id: Mapped[int | None] = mapped_column(
        ForeignKey("inbound_packages.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    package: Mapped[InboundPackage | None] = relationship(back_populates="events")
