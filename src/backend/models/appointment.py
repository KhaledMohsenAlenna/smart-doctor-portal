from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type, utcnow
from .enums import AppointmentStatus, BookingChannel, Channel, DeliveryStatus, NotificationType
from .exceptions import InvalidStateException


class Appointment(Base):
    __tablename__ = "appointments"
    # Same partial unique index as schema.sql: at most one BOOKED appointment per slot.
    __table_args__ = (
        Index("uq_appointments_active_slot", "slot_id", unique=True,
              postgresql_where=text("status = 'BOOKED'"), sqlite_where=text("status = 'BOOKED'")),
    )

    LEGAL_TRANSITIONS = {
        AppointmentStatus.BOOKED: {
            AppointmentStatus.CANCELLED,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        },
        AppointmentStatus.CANCELLED: set(),
        AppointmentStatus.COMPLETED: set(),
        AppointmentStatus.NO_SHOW: set(),
    }

    appointment_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.patient_id"), nullable=False)
    slot_id: Mapped[int] = mapped_column(ForeignKey("availability_slots.slot_id"), nullable=False)
    status: Mapped[AppointmentStatus] = mapped_column(
        enum_column_type(AppointmentStatus), nullable=False, default=AppointmentStatus.BOOKED
    )
    rescheduled_from_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("appointments.appointment_id"), nullable=True
    )
    reschedule_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    cancel_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    # who the visit is for when the patient books for a family member; None = the patient themself
    dependent_id: Mapped[Optional[int]] = mapped_column(ForeignKey("dependents.dependent_id"), nullable=True)
    # a receptionist booking by phone or for a walk-in; None = the patient booked themself
    booked_by_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.user_id"), nullable=True)
    booking_channel: Mapped[BookingChannel] = mapped_column(enum_column_type(BookingChannel, length=10),
                                                            nullable=False, default=BookingChannel.ONLINE)
    checked_in_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    # the patient confirmed attendance (reply "1" to a reminder); used for no-show metrics
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    confirmation_channel: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)

    slot = relationship("AvailabilitySlot", lazy="joined")
    patient = relationship("Patient", lazy="joined")
    dependent = relationship("Dependent", lazy="joined")

    @property
    def visitor_name(self):
        """The person who comes to the visit."""
        if self.dependent is not None:
            return self.dependent.full_name
        return self.patient.full_name if self.patient is not None else ""

    def check_in(self, now=None):
        if self.status != AppointmentStatus.BOOKED:
            raise InvalidStateException("Only a booked appointment can be checked in.")
        if self.checked_in_at is not None:
            raise InvalidStateException("The patient is already checked in.")
        self.checked_in_at = now or utcnow()

    def confirm(self, channel, now=None):
        if self.status != AppointmentStatus.BOOKED:
            raise InvalidStateException("Only a booked appointment can be confirmed.")
        if self.confirmed_at is None:
            self.confirmed_at = now or utcnow()
            self.confirmation_channel = str(channel)[:10]

    def can_transition_to(self, next_status):
        return next_status in self.LEGAL_TRANSITIONS.get(self.status, set())

    def _transition(self, next_status):
        if not self.can_transition_to(next_status):
            raise InvalidStateException(
                f"Illegal appointment status change from {self.status.value} to {next_status.value}."
            )
        self.status = next_status

    def cancel(self, by, reason, now=None):
        self._transition(AppointmentStatus.CANCELLED)
        self.cancelled_at = now or utcnow()
        self.cancel_reason = (reason or f"CANCELLED_BY_{by}")[:255]

    def _ensure_started(self, now):
        # Design Appendix C: a doctor closes an appointment only after the slot start time.
        if now is not None and self.slot is not None and now < self.slot.starts_at:
            raise InvalidStateException("The appointment has not started yet.")

    def complete(self, now=None):
        self._ensure_started(now)
        self._transition(AppointmentStatus.COMPLETED)

    def mark_no_show(self, now=None):
        self._ensure_started(now)
        self._transition(AppointmentStatus.NO_SHOW)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("uq_notifications_reminder_channel", "appointment_id", "type", "channel", unique=True,
              postgresql_where=text("type = 'REMINDER'"), sqlite_where=text("type = 'REMINDER'")),
    )

    MAX_ATTEMPTS = 5

    notification_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.appointment_id"), nullable=False)
    recipient_user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    type: Mapped[NotificationType] = mapped_column(enum_column_type(NotificationType), nullable=False)
    channel: Mapped[Channel] = mapped_column(enum_column_type(Channel, length=10), nullable=False)
    status: Mapped[DeliveryStatus] = mapped_column(
        enum_column_type(DeliveryStatus), nullable=False, default=DeliveryStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    sent_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    provider_message_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    def _ensure_pending(self):
        if self.status != DeliveryStatus.PENDING:
            raise InvalidStateException("Only a pending notification can change delivery state.")

    def mark_sent(self):
        self._ensure_pending()
        self.status = DeliveryStatus.SENT
        self.attempts = (self.attempts or 0) + 1
        self.next_attempt_at = None
        self.sent_at = utcnow()
        self.last_error = None

    def schedule_retry(self, at):
        self._ensure_pending()
        self.attempts = (self.attempts or 0) + 1
        if self.attempts >= self.MAX_ATTEMPTS:
            self.mark_failed()
            return
        self.next_attempt_at = at

    def mark_failed(self):
        if self.status == DeliveryStatus.SENT:
            raise InvalidStateException("A sent notification cannot fail.")
        self.status = DeliveryStatus.FAILED
        self.next_attempt_at = None
