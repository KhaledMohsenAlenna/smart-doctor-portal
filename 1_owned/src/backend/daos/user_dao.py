from sqlalchemy import select

from ..models import Appointment, AvailabilitySlot, ClinicAdmin, Doctor, Patient, User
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

    def find_for_clinic(self, clinic_id):
        """Users linked to one clinic: its admins, its doctors and patients with an appointment there."""
        admin_ids = select(ClinicAdmin.user_id).where(ClinicAdmin.clinic_id == clinic_id)
        doctor_ids = select(Doctor.user_id).where(Doctor.clinic_id == clinic_id)
        patient_ids = (select(Patient.user_id)
                       .join(Appointment, Appointment.patient_id == Patient.patient_id)
                       .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                       .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
                       .where(Doctor.clinic_id == clinic_id))
        statement = self._active_filter(select(User).where(
            User.user_id.in_(admin_ids) | User.user_id.in_(doctor_ids) | User.user_id.in_(patient_ids))
        ).order_by(User.role, User.email)
        return list(self.session.execute(statement).scalars().all())
