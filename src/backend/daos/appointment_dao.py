from sqlalchemy import select

from ..models import Appointment, AppointmentStatus, AvailabilitySlot, Doctor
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

    def find_referenced_slot_ids(self, slot_ids):
        """Slots that any appointment points to, cancelled ones included (history must stay)."""
        return set(self.session.execute(
            select(Appointment.slot_id).where(Appointment.slot_id.in_(slot_ids))).scalars())

    def count_active_for_patient(self, patient_id):
        return len(self.find_all_by(patient_id=patient_id, status=AppointmentStatus.BOOKED))

    # ---------- Phase 5 read models (copilot and operations views) ----------
    def find_for_clinic_between(self, clinic_id, from_utc, to_utc):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
                     .where(Doctor.clinic_id == clinic_id,
                            AvailabilitySlot.starts_at >= from_utc,
                            AvailabilitySlot.starts_at < to_utc)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def find_for_patient_and_doctor(self, patient_id, doctor_id):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(Appointment.patient_id == patient_id, AvailabilitySlot.doctor_id == doctor_id)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def find_booked_for_doctor_after(self, doctor_id, from_utc):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(AvailabilitySlot.doctor_id == doctor_id, AvailabilitySlot.starts_at > from_utc,
                            Appointment.status == AppointmentStatus.BOOKED)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def patient_ids_for_clinic(self, clinic_id):
        statement = (select(Appointment.patient_id).distinct()
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
                     .where(Doctor.clinic_id == clinic_id))
        return set(self.session.execute(statement).scalars())

    # ---------- Phase 5: jobs, reports, records, schedule exceptions ----------
    def find_booked_starting_between(self, from_utc, to_utc):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(Appointment.status == AppointmentStatus.BOOKED,
                            AvailabilitySlot.starts_at >= from_utc, AvailabilitySlot.starts_at < to_utc)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def find_booked_for_doctor_between(self, doctor_id, from_utc, to_utc):
        statement = (select(Appointment)
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(AvailabilitySlot.doctor_id == doctor_id, Appointment.status == AppointmentStatus.BOOKED,
                            AvailabilitySlot.starts_at < to_utc, AvailabilitySlot.ends_at > from_utc)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def patient_ids_for_doctor(self, doctor_id):
        statement = (select(Appointment.patient_id).distinct()
                     .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                     .where(AvailabilitySlot.doctor_id == doctor_id))
        return set(self.session.execute(statement).scalars())
