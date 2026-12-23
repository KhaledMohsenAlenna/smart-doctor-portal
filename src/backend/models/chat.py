import json
from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, enum_column_type, utcnow
from .enums import ChatStatus, HandoffStatus, Sender
from .exceptions import InvalidStateException


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    session_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    # the clinic whose staff handle this chat or ticket; None (older rows) means DEFAULT_CLINIC_ID
    clinic_id: Mapped[Optional[int]] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=True, index=True)
    status: Mapped[ChatStatus] = mapped_column(
        enum_column_type(ChatStatus), nullable=False, default=ChatStatus.ACTIVE
    )
    expires_at: Mapped[datetime] = mapped_column(nullable=False)

    def is_expired(self, now):
        return self.expires_at <= now

    def is_open(self, now):
        return self.status != ChatStatus.CLOSED and not self.is_expired(now)

    def accepts_assistant_answers(self, now):
        # a staff ticket no longer locks the chat: the assistant keeps answering while the ticket is open
        # (HANDOFF is still accepted for sessions stored by older versions)
        return self.status != ChatStatus.CLOSED and not self.is_expired(now)

    def mark_handoff(self):
        if self.status != ChatStatus.ACTIVE:
            raise InvalidStateException("Only an ACTIVE chat session can be handed off.")
        self.status = ChatStatus.HANDOFF

    def close(self):
        self.status = ChatStatus.CLOSED


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE"), nullable=False
    )
    sender: Mapped[Sender] = mapped_column(enum_column_type(Sender), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    # assistant replies: answer | abstained | refusal | tool | notice (None for older rows and other senders)
    kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    def citation_ids(self):
        if not self.citations:
            return []
        try:
            values = json.loads(self.citations)
        except (TypeError, ValueError):
            return []
        return [int(value) for value in values if isinstance(value, int) or str(value).isdigit()]

    def set_citation_ids(self, document_ids):
        unique_ids = sorted({int(value) for value in document_ids})
        self.citations = json.dumps(unique_ids) if unique_ids else None


class HandoffRequest(Base):
    __tablename__ = "handoff_requests"

    handoff_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE"), nullable=False, unique=True
    )
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.user_id"), nullable=True)
    status: Mapped[HandoffStatus] = mapped_column(
        enum_column_type(HandoffStatus), nullable=False, default=HandoffStatus.OPEN
    )

    def assign(self, staff_id):
        if self.status == HandoffStatus.RESOLVED:
            raise InvalidStateException("A resolved handoff cannot be assigned.")
        if self.status == HandoffStatus.ASSIGNED and self.assigned_to != staff_id:
            raise InvalidStateException("The handoff is already assigned to another staff member.")
        self.assigned_to = staff_id
        self.status = HandoffStatus.ASSIGNED

    def resolve(self):
        if self.status != HandoffStatus.ASSIGNED:
            raise InvalidStateException("Only an ASSIGNED handoff can be resolved.")
        self.status = HandoffStatus.RESOLVED

    def is_open(self):
        return self.status != HandoffStatus.RESOLVED

    def reopen(self):
        """A new escalation in a chat whose earlier ticket was resolved: the same ticket goes back to the queue."""
        if self.status != HandoffStatus.RESOLVED:
            raise InvalidStateException("Only a resolved handoff can be reopened.")
        self.status = HandoffStatus.OPEN
        self.assigned_to = None
