from sqlalchemy import select

from ..models import AuthToken
from .base_dao import BaseDAO


class AuthTokenDAO(BaseDAO):
    """Email-verification and password-reset tokens. Only the SHA-256 hash of a token is stored."""
    model = AuthToken

    def __init__(self, database):
        super().__init__(database)

    def find_by_hash(self, token_hash, token_type):
        statement = select(AuthToken).where(AuthToken.token_hash == token_hash, AuthToken.type == token_type)
        return self.session.execute(statement).scalar_one_or_none()

    def find_unused_for_user(self, user_id, token_type):
        statement = select(AuthToken).where(AuthToken.user_id == user_id, AuthToken.type == token_type,
                                            AuthToken.used_at.is_(None))
        return list(self.session.execute(statement).scalars().all())
