from sqlalchemy import select

from ..models import Appointment, AppointmentStatus, AvailabilitySlot
from .base_dao import BaseDAO


class AppointmentDAO(BaseDAO):
    model = Appointment

    def __init__(self, database):
        super().__init__(database)

    def find_for_doctor_between(self, doctor_id, from_utc, to_utc):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(AvailabilitySlot.doctor_id == doctor_id,
                            AvailabilitySlot.starts_at >= from_utc,
                            AvailabilitySlot.starts_at < to_utc)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def find_by_patient(self, patient_id):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(Appointment.patient_id == patient_id)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def count_active_for_patient(self, patient_id):
        return len(self.find_all_by(patient_id=patient_id, status=AppointmentStatus.BOOKED))
