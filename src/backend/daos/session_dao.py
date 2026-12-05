from datetime import datetime
from src.backend.extensions import db
from src.backend.models import AuthSession
from .base_dao import BaseDAO


class SessionDAO(BaseDAO):
    model = AuthSession

    def find_active_by_hash(self, token_hash: str, now: datetime):
        return (db.session.query(AuthSession)
                .filter(AuthSession.token_hash == token_hash,
                        AuthSession.revoked_at.is_(None),
                        AuthSession.expires_at > now)
                .first())

    def revoke(self, session_id: int, now: datetime) -> None:
        s = self.find_by_id(session_id)
        if s is not None and s.revoked_at is None:
            s.revoked_at = now
            db.session.flush()
