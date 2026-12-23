from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Index, Integer, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type, utcnow
from .enums import WaitlistStatus
from .exceptions import InvalidStateException


class WaitlistEntry(Base):
    """A patient waiting for an earlier time with a doctor. When a slot frees up, the first waiting entry gets a
    time-limited offer: nobody else can book that slot until the offer is taken or expires."""
    __tablename__ = "waitlist_entries"
    __table_args__ = (
        Index("ix_waitlist_doctor_status", "doctor_id", "status", "entry_id"),
        Index("uq_waitlist_offer_slot", "offered_slot_id", unique=True,
              postgresql_where=text("status = 'OFFERED'"), sqlite_where=text("status = 'OFFERED'")),
    )

    entry_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.patient_id"), nullable=False)
    dependent_id: Mapped[Optional[int]] = mapped_column(ForeignKey("dependents.dependent_id"), nullable=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), nullable=False)
    status: Mapped[WaitlistStatus] = mapped_column(enum_column_type(WaitlistStatus), nullable=False,
                                                   default=WaitlistStatus.WAITING)
    offered_slot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("availability_slots.slot_id"), nullable=True)
    offer_expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    offer_notified_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    notify_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)

    doctor = relationship("Doctor", lazy="joined")
    patient = relationship("Patient", lazy="joined")
    dependent = relationship("Dependent", lazy="joined")
    offered_slot = relationship("AvailabilitySlot", lazy="joined")

    def is_active(self):
        return self.status in (WaitlistStatus.WAITING, WaitlistStatus.OFFERED)

    def offer(self, slot_id, expires_at):
        if self.status != WaitlistStatus.WAITING:
            raise InvalidStateException("Only a waiting entry can receive an offer.")
        self.status = WaitlistStatus.OFFERED
        self.offered_slot_id = slot_id
        self.offer_expires_at = expires_at
        self.offer_notified_at = None
        self.notify_attempts = 0

    def offer_is_live(self, now):
        return self.status == WaitlistStatus.OFFERED and self.offer_expires_at is not None and self.offer_expires_at > now

    def expire(self):
        """The offer lapsed: the entry is done (the patient may join again)."""
        if self.status != WaitlistStatus.OFFERED:
            raise InvalidStateException("Only an offered entry can expire.")
        self.status = WaitlistStatus.EXPIRED

    def mark_booked(self):
        self.status = WaitlistStatus.BOOKED

    def cancel(self):
        if not self.is_active():
            raise InvalidStateException("This waitlist entry is already closed.")
        self.status = WaitlistStatus.CANCELLED
