from sqlalchemy import or_, select

from ..models import ChatMessage, ChatSession, ChatStatus, HandoffRequest, HandoffStatus, Sender
from .base_dao import BaseDAO


class ChatSessionDAO(BaseDAO):
    model = ChatSession

    def __init__(self, database):
        super().__init__(database)

    def find_open_for_user(self, user_id, now):
        statement = (select(ChatSession)
                     .where(ChatSession.user_id == user_id, ChatSession.status != ChatStatus.CLOSED,
                            ChatSession.expires_at > now)
                     .order_by(ChatSession.session_id.desc()).limit(1))
        return self.session.execute(statement).scalar_one_or_none()


class ChatMessageDAO(BaseDAO):
    model = ChatMessage

    def __init__(self, database):
        super().__init__(database)

    def find_by_session(self, session_id):
        statement = (select(ChatMessage).where(ChatMessage.session_id == session_id)
                     .order_by(ChatMessage.created_at, ChatMessage.message_id))
        return list(self.session.execute(statement).scalars().all())


class HandoffRequestDAO(BaseDAO):
    model = HandoffRequest

    def __init__(self, database):
        super().__init__(database)

    def find_by_session(self, session_id):
        return self.find_one_by(session_id=session_id)


# ---------- Phase 5 read models ----------
def clinic_filter(clinic_id, default_clinic_id):
    """Rows of one clinic; rows written before chats carried a clinic belong to the default clinic."""
    if clinic_id == default_clinic_id:
        return or_(ChatSession.clinic_id == clinic_id, ChatSession.clinic_id.is_(None))
    return ChatSession.clinic_id == clinic_id


def recent_assistant_messages_without_citations(database, clinic_id, default_clinic_id, limit=200):
    statement = (select(ChatMessage).join(ChatSession, ChatMessage.session_id == ChatSession.session_id)
                 .where(ChatMessage.sender == Sender.ASSISTANT, ChatMessage.citations.is_(None),
                        clinic_filter(clinic_id, default_clinic_id))
                 .order_by(ChatMessage.created_at.desc(), ChatMessage.message_id.desc()).limit(limit))
    return list(database.session.execute(statement).scalars().all())


def previous_patient_message(database, message):
    statement = (select(ChatMessage)
                 .where(ChatMessage.session_id == message.session_id, ChatMessage.sender == Sender.PATIENT,
                        ChatMessage.message_id < message.message_id)
                 .order_by(ChatMessage.message_id.desc()).limit(1))
    return database.session.execute(statement).scalar_one_or_none()


def open_handoffs(database, clinic_id, default_clinic_id):
    statement = (select(HandoffRequest).join(ChatSession, HandoffRequest.session_id == ChatSession.session_id)
                 .where(HandoffRequest.status != HandoffStatus.RESOLVED, clinic_filter(clinic_id, default_clinic_id))
                 .order_by(HandoffRequest.handoff_id))
    return list(database.session.execute(statement).scalars().all())


def handoffs_for_user(database, user_id, limit=20):
    """(HandoffRequest, ChatSession) pairs of one user's support requests, newest first."""
    statement = (select(HandoffRequest, ChatSession).join(ChatSession, HandoffRequest.session_id == ChatSession.session_id)
                 .where(ChatSession.user_id == user_id)
                 .order_by(HandoffRequest.handoff_id.desc()).limit(limit))
    return list(database.session.execute(statement).all())


def count_open_handoffs_for_user(database, user_id):
    return len([1 for handoff, _ in handoffs_for_user(database, user_id, limit=100)
                if handoff.status != HandoffStatus.RESOLVED])
