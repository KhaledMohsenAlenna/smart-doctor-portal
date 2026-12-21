from sqlalchemy import select

from ..models import Clinic, Doctor
from .base_dao import BaseDAO


class DoctorDAO(BaseDAO):
    model = Doctor

    def __init__(self, database):
        super().__init__(database)

    def find_by_user_id(self, user_id):
        return self.find_one_by(user_id=user_id)

    def find_by_clinic(self, clinic_id):
        statement = select(Doctor).where(Doctor.clinic_id == clinic_id).order_by(Doctor.full_name)
        return list(self.session.execute(statement).unique().scalars().all())

    def search_discoverable(self, clinic_id=None, specialty_id=None, name=None):
        """Active doctors of active clinics, filtered by clinic, specialty and part of the name."""
        statement = (select(Doctor).join(Clinic, Doctor.clinic_id == Clinic.clinic_id)
                     .where(Doctor.is_active.is_(True), Clinic.is_active.is_(True)))
        if clinic_id:
            statement = statement.where(Doctor.clinic_id == clinic_id)
        if specialty_id:
            statement = statement.where(Doctor.specialty_id == specialty_id)
        if name:
            statement = statement.where(Doctor.full_name.ilike(f"%{name}%"))
        return list(self.session.execute(statement.order_by(Doctor.full_name)).unique().scalars().all())

    def find_active(self):
        statement = self._active_filter(select(Doctor).where(Doctor.is_active.is_(True)).order_by(Doctor.doctor_id))
        return list(self.session.execute(statement).unique().scalars().all())
