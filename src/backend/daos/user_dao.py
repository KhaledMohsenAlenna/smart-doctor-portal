from src.backend.extensions import db
from src.backend.models import User
from .base_dao import BaseDAO


class UserDAO(BaseDAO):
    model = User

    def find_by_email(self, email: str):
        return (db.session.query(User)
                .filter(User.email == email, User.deleted_at.is_(None))
                .first())

    def email_exists(self, email: str) -> bool:
        # includes soft-deleted rows: the UNIQUE key still applies to them
        return db.session.query(User.user_id).filter(User.email == email).first() is not None
