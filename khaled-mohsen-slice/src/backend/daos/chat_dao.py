from sqlalchemy import select

from ..models import ChatMessage, ChatSession, ChatStatus, HandoffRequest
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
