from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type, utcnow
from .enums import ConflictCause, ConflictStatus
from .exceptions import InvalidStateException


class ScheduleConflict(Base):
    """A booked appointment hit by a doctor's schedule change (time off, closed slot, new working hours).
    The appointment is never cancelled silently: the conflict waits in the admin / reception queue until the patient
    reschedules or cancels, or a staff member resolves it."""
    __tablename__ = "schedule_conflicts"
    __table_args__ = (
        Index("uq_schedule_conflicts_open", "appointment_id", unique=True,
              postgresql_where=text("status = 'OPEN'"), sqlite_where=text("status = 'OPEN'")),
    )

    conflict_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.appointment_id"), nullable=False)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False)
    cause: Mapped[ConflictCause] = mapped_column(enum_column_type(ConflictCause), nullable=False)
    status: Mapped[ConflictStatus] = mapped_column(enum_column_type(ConflictStatus), nullable=False,
                                                   default=ConflictStatus.OPEN)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    resolved_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.user_id"), nullable=True)
    resolution: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)

    appointment = relationship("Appointment", lazy="joined")

    def is_open(self):
        return self.status == ConflictStatus.OPEN

    def resolve(self, user_id, resolution, now=None):
        if not self.is_open():
            raise InvalidStateException("This conflict is already resolved.")
        self.status = ConflictStatus.RESOLVED
        self.resolved_at = now or utcnow()
        self.resolved_by = user_id
        self.resolution = (resolution or "RESOLVED")[:40]
