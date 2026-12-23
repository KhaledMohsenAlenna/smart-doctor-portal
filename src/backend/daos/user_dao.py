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

    def find_by_ids(self, user_ids):
        if not user_ids:
            return {}
        statement = select(User).where(User.user_id.in_(sorted(set(user_ids))))
        return {user.user_id: user for user in self.session.execute(statement).scalars()}

    def find_by_phone(self, phone_e164):
        if not phone_e164:
            return None
        statement = self._active_filter(select(User).where(User.phone_e164 == phone_e164))
        return self.session.execute(statement).scalar_one_or_none()
