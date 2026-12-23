from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, enum_column_type, utcnow
from .enums import ConsentMethod, ConsentPurpose


class Consent(Base):
    """One consent decision (PDPL 151/2020). Append-only: the newest row per user and purpose is current."""
    __tablename__ = "consents"
    __table_args__ = (Index("ix_consents_user_purpose", "user_id", "purpose", "consent_id"),)

    consent_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    purpose: Mapped[ConsentPurpose] = mapped_column(enum_column_type(ConsentPurpose, length=30), nullable=False)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    method: Mapped[ConsentMethod] = mapped_column(enum_column_type(ConsentMethod), nullable=False)
    recorded_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.user_id"), nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)


class WorkerHeartbeat(Base):
    """Liveness of one background worker process (python -m backend.worker)."""
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(120), nullable=False)
    pid: Mapped[int] = mapped_column(Integer, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    last_beat_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    last_success_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    passes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
