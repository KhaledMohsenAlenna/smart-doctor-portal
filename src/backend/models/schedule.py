from datetime import datetime, time
from typing import Optional

from sqlalchemy import ForeignKey, Integer, SmallInteger, String, Time
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type
from .enums import SlotStatus
from .exceptions import InvalidStateException, SlotUnavailableException


class WorkingHours(Base):
    __tablename__ = "working_hours"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), nullable=False)
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)

    def overlaps(self, other):
        if self.doctor_id != other.doctor_id or self.weekday != other.weekday:
            return False
        return self.start_time < other.end_time and other.start_time < self.end_time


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
        if self.status == SlotStatus.BLOCKED:
            return
        self.status = SlotStatus.BLOCKED
        self.version = (self.version or 0) + 1
