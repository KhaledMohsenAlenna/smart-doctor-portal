from ..models import Patient
from .base_dao import BaseDAO


class PatientDAO(BaseDAO):
    model = Patient

    def __init__(self, database):
        super().__init__(database)

    def find_by_user_id(self, user_id):
        return self.find_one_by(user_id=user_id)
