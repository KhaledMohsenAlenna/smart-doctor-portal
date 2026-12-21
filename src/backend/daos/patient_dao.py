from sqlalchemy import select

from ..models import Patient
from .base_dao import BaseDAO


class PatientDAO(BaseDAO):
    model = Patient

    def __init__(self, database):
        super().__init__(database)

    def user_ids_for(self, patient_ids):
        if not patient_ids:
            return set()
        statement = select(Patient.user_id).where(Patient.patient_id.in_(sorted(set(patient_ids))))
        return set(self.session.execute(statement).scalars())

    def find_by_user_id(self, user_id):
        return self.find_one_by(user_id=user_id)
