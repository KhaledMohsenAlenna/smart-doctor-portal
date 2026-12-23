from datetime import timedelta

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class Clinic(Base):
    __tablename__ = "clinics"

    clinic_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    timezone: Mapped[str] = mapped_column(String(50), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # PDPL: the clinic may forbid all third-party AI processing (LLM, speech) of its patients' data
    external_ai_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Specialty(Base):
    __tablename__ = "specialties"

    specialty_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)


class BookingPolicy(Base):
    __tablename__ = "booking_policies"

    DEFAULT_CANCEL_WINDOW_HOURS = 24
    DEFAULT_MAX_RESCHEDULES = 2
    DEFAULT_MAX_ACTIVE_PER_PATIENT = 3
    DEFAULT_BOOKING_HORIZON_DAYS = 30

    policy_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False, unique=True)
    cancel_window_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    max_reschedules: Mapped[int] = mapped_column(Integer, nullable=False)
    max_active_per_patient: Mapped[int] = mapped_column(Integer, nullable=False)
    booking_horizon_days: Mapped[int] = mapped_column(Integer, nullable=False)

    @classmethod
    def default_for(cls, clinic_id):
        return cls(
            clinic_id=clinic_id,
            cancel_window_hours=cls.DEFAULT_CANCEL_WINDOW_HOURS,
            max_reschedules=cls.DEFAULT_MAX_RESCHEDULES,
            max_active_per_patient=cls.DEFAULT_MAX_ACTIVE_PER_PATIENT,
            booking_horizon_days=cls.DEFAULT_BOOKING_HORIZON_DAYS,
        )

    def is_cancellation_allowed(self, slot_start, now):
        return slot_start - now >= timedelta(hours=self.cancel_window_hours)

    def can_reschedule(self, count):
        return count < self.max_reschedules
