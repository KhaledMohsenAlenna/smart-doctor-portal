from src.backend.extensions import db
from src.backend.models import Patient
from .base_dao import BaseDAO


class PatientDAO(BaseDAO):
    model = Patient

    def find_by_user_id(self, user_id: int):
        return db.session.query(Patient).filter(Patient.user_id == user_id).first()
