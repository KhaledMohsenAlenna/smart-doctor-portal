"""Phone-first sign-in codes and two-way WhatsApp / SMS: what we asked, what came back, what we answer."""
from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, enum_column_type, utcnow
from .enums import Channel, DeliveryStatus, OtpPurpose, PromptKind


class OtpCode(Base):
    """One-time code. Only an HMAC of (phone, purpose, code) is kept; single use, expiring, attempt-limited."""
    __tablename__ = "otp_codes"
    __table_args__ = (Index("ix_otp_codes_phone_purpose", "phone_e164", "purpose", "otp_id"),)

    otp_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone_e164: Mapped[str] = mapped_column(String(16), nullable=False)
    purpose: Mapped[OtpPurpose] = mapped_column(enum_column_type(OtpPurpose), nullable=False)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.user_id"), nullable=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[Channel] = mapped_column(enum_column_type(Channel, length=10), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)

    def is_live(self, now):
        return self.used_at is None and self.expires_at > now


class MessagePrompt(Base):
    """An outbound reminder / waitlist offer that a bare "1" or "2" reply answers (the latest one wins)."""
    __tablename__ = "message_prompts"
    __table_args__ = (Index("ix_message_prompts_phone", "phone_e164", "prompt_id"),)

    prompt_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone_e164: Mapped[str] = mapped_column(String(16), nullable=False)
    channel: Mapped[Channel] = mapped_column(enum_column_type(Channel, length=10), nullable=False)
    kind: Mapped[PromptKind] = mapped_column(enum_column_type(PromptKind), nullable=False)
    appointment_id: Mapped[Optional[int]] = mapped_column(ForeignKey("appointments.appointment_id"), nullable=True)
    waitlist_entry_id: Mapped[Optional[int]] = mapped_column(ForeignKey("waitlist_entries.entry_id"), nullable=True)
    provider_message_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    sent_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    answered_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    answer: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)


class InboundMessage(Base):
    """A webhook message, stored once per provider id (idempotency). Only the interpreted reply is kept."""
    __tablename__ = "inbound_messages"
    __table_args__ = (UniqueConstraint("provider", "provider_message_id", name="uq_inbound_provider_message"),
                      Index("ix_inbound_messages_phone", "from_phone", "received_at"))

    inbound_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(10), nullable=False)
    provider_message_id: Mapped[str] = mapped_column(String(120), nullable=False)
    channel: Mapped[Channel] = mapped_column(enum_column_type(Channel, length=10), nullable=False)
    from_phone: Mapped[str] = mapped_column(String(16), nullable=False)
    reply: Mapped[str] = mapped_column(String(10), nullable=False)
    prompt_id: Mapped[Optional[int]] = mapped_column(ForeignKey("message_prompts.prompt_id"), nullable=True)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False)
    received_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)


class OutboundMessage(Base):
    """A free-text answer to an inbound message (inside the 24-hour window), delivered by the worker."""
    __tablename__ = "outbound_messages"
    __table_args__ = (Index("ix_outbound_messages_due", "status", "next_attempt_at"),)

    MAX_ATTEMPTS = 5

    outbound_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[Channel] = mapped_column(enum_column_type(Channel, length=10), nullable=False)
    to_phone: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[DeliveryStatus] = mapped_column(enum_column_type(DeliveryStatus, length=10), nullable=False,
                                                   default=DeliveryStatus.PENDING)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    provider_message_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    sent_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
