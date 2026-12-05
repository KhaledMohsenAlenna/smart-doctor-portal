from sqlalchemy import select

from ..models import User
from .base_dao import BaseDAO


class UserDAO(BaseDAO):
    model = User

    def __init__(self, database):
        super().__init__(database)

    def find_by_email(self, email):
        statement = self._active_filter(select(User).where(User.email == User.normalize_email(email)))
        return self.session.execute(statement).scalar_one_or_none()
