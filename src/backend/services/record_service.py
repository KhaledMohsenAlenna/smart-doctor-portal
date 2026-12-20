"""Medical record references (Phase 5).

UC-17  a patient views the references to their own records (lab, radiology) that the policy lets patients see
UC-23  a doctor views the references of patients they have an appointment with (treating doctor only)
The portal stores only references (source system + external id), never the record. Every view is audit-logged.
"""
from ..daos.appointment_dao import AppointmentDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.patient_dao import PatientDAO
from ..daos.record_reference_dao import RecordReferenceDAO
from ..models import Role
from ..models.exceptions import ForbiddenException, NotFoundException
from .audit_service import AuditService


class RecordService:
    def __init__(self, database, config=None):
        self._database = database
        self._records = RecordReferenceDAO(database)
        self._patients = PatientDAO(database)
        self._doctors = DoctorDAO(database)
        self._appointments = AppointmentDAO(database)
        self._audit = AuditService(database)

    @staticmethod
    def view(reference):
        return {"record_ref_id": reference.record_ref_id, "patient_id": reference.patient_id,
                "patient": reference.patient.full_name if reference.patient else None,
                "source_system": reference.source_system, "external_ref": reference.external_ref,
                "access_policy": reference.access_policy}

    def records_for(self, actor):
        if actor is None:
            raise ForbiddenException("Sign in to view records.")
        if actor.role == Role.PATIENT:
            patient = self._patients.find_by_user_id(actor.user_id)
            if patient is None:
                raise NotFoundException("Patient profile not found.")
            visible = [reference for reference in self._records.find_by_patients([patient.patient_id])
                       if reference.is_accessible_by(actor.user_id, actor.role)]
        elif actor.role == Role.DOCTOR:
            doctor = self._doctors.find_by_user_id(actor.user_id)
            if doctor is None:
                raise NotFoundException("Doctor profile not found.")
            patient_ids = self._appointments.patient_ids_for_doctor(doctor.doctor_id)
            visible = [reference for reference in self._records.find_by_patients(patient_ids)
                       if reference.is_accessible_by(actor.user_id, actor.role, {actor.user_id})]
        else:
            raise ForbiddenException("Only patients and their treating doctors can view record references.")
        with self._database.transaction():
            self._audit.record(actor.user_id, "RECORDS_VIEWED", "record_reference")
        return [self.view(reference) for reference in visible]
