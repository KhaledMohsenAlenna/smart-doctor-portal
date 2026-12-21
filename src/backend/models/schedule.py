from datetime import datetime, time
from typing import Optional

from sqlalchemy import ForeignKey, Integer, SmallInteger, String, Time, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type
from .enums import SlotStatus
from .exceptions import InvalidStateException, SlotUnavailableException, ValidationException

# weekday follows Python: 0 = Monday ... 6 = Sunday
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class WorkingHours(Base):
    __tablename__ = "working_hours"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), nullable=False)
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)

    def validate(self):
        if self.weekday not in range(7):
            raise ValidationException("weekday must be between 0 (Monday) and 6 (Sunday).")
        if self.end_time <= self.start_time:
            raise ValidationException(f"{WEEKDAY_NAMES[self.weekday]}: end time must be after start time.")

    def overlaps(self, other):
        if self.doctor_id != other.doctor_id or self.weekday != other.weekday:
            return False
        return self.start_time < other.end_time and other.start_time < self.end_time

    def label(self):
        return f"{WEEKDAY_NAMES[self.weekday]} {self.start_time:%H:%M}-{self.end_time:%H:%M}"


class TimeOff(Base):
    __tablename__ = "time_off"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(nullable=False)
    ends_at: Mapped[datetime] = mapped_column(nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    def overlaps(self, other):
        if self.doctor_id != other.doctor_id:
            return False
        return self.starts_at < other.ends_at and other.starts_at < self.ends_at

    def covers(self, slot_start):
        return self.starts_at <= slot_start < self.ends_at


class AvailabilitySlot(Base):
    __tablename__ = "availability_slots"
    # Same rule as uq_availability_slots_doctor_start in schema.sql (also enforced on SQLite).
    __table_args__ = (UniqueConstraint("doctor_id", "starts_at", name="uq_availability_slots_doctor_start"),)

    slot_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(nullable=False)
    ends_at: Mapped[datetime] = mapped_column(nullable=False)
    status: Mapped[SlotStatus] = mapped_column(
        enum_column_type(SlotStatus), nullable=False, default=SlotStatus.OPEN
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    doctor = relationship("Doctor", lazy="joined")

    def is_open(self):
        return self.status == SlotStatus.OPEN

    def reserve(self):
        if not self.is_open():
            raise SlotUnavailableException()
        self.status = SlotStatus.BOOKED
        self.version = (self.version or 0) + 1

    def release(self):
        if self.status != SlotStatus.BOOKED:
            raise InvalidStateException("Only a booked slot can be released.")
        self.status = SlotStatus.OPEN
        self.version = (self.version or 0) + 1

    def block(self):
        """Used when a cancelled slot is in the past or inside a time off (BOOKED -> BLOCKED)."""
        if self.status == SlotStatus.BLOCKED:
            return
        self.status = SlotStatus.BLOCKED
        self.version = (self.version or 0) + 1

    def reopen(self):
        """Doctor copilot: a BLOCKED slot becomes bookable again (BLOCKED -> OPEN)."""
        if self.status != SlotStatus.BLOCKED:
            raise InvalidStateException("Only a blocked slot can be reopened.")
        self.status = SlotStatus.OPEN
        self.version = (self.version or 0) + 1

    def block_if_open(self):
        """Used by doctor time off (SD-3): only OPEN slots are blocked, BOOKED slots stay BOOKED
        and become schedule exceptions for the admin. Returns True when the slot was blocked."""
        if self.status != SlotStatus.OPEN:
            return False
        self.block()
        return True
