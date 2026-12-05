from src.backend.extensions import db
from src.backend.models import AuthToken
from .base_dao import BaseDAO


class AuthTokenDAO(BaseDAO):
    model = AuthToken

    def find_by_hash(self, token_hash: str, token_type: str):
        return (db.session.query(AuthToken)
                .filter(AuthToken.token_hash == token_hash,
                        AuthToken.type == token_type)
                .first())
