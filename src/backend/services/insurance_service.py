"""InsuranceService: the insurer catalog, each clinic's contracts and each doctor's accepted insurers.

A clinic admin adds insurers to the shared catalog and sets the contracts of their own clinic. A doctor accepts every
insurer of their clinic unless the admin narrows the doctor's own list (doctor_insurers). Used by the doctor search
filter, the doctor page and the assistant's "does Dr X take my insurance" answer.
"""
from sqlalchemy import delete, select

from ..models import ClinicInsurer, Doctor, DoctorInsurer, Insurer
from ..models.exceptions import ConflictException, NotFoundException
from .audit_service import AuditService
from .doctor_directory_service import DoctorDirectoryService
from .validation import optional_text, required_text


class InsuranceService:
    def __init__(self, database):
        self._database = database
        self._audit = AuditService(database)

    @property
    def _session(self):
        return self._database.session

    # ---------- reads ----------
    def active_insurers(self):
        return self._session.execute(select(Insurer).where(Insurer.is_active.is_(True))
                                     .order_by(Insurer.name)).scalars().all()

    def clinic_insurer_ids(self, clinic_id):
        return set(self._session.execute(select(ClinicInsurer.insurer_id)
                                         .where(ClinicInsurer.clinic_id == clinic_id)).scalars().all())

    def doctor_insurer_ids(self, doctor_id):
        return set(self._session.execute(select(DoctorInsurer.insurer_id)
                                         .where(DoctorInsurer.doctor_id == doctor_id)).scalars().all())

    def accepted_ids(self, doctor):
        clinic = self.clinic_insurer_ids(doctor.clinic_id)
        own = self.doctor_insurer_ids(doctor.doctor_id)
        return (own & clinic) if own else clinic

    def accepts(self, doctor, insurer_id):
        try:
            return int(insurer_id) in self.accepted_ids(doctor)
        except (TypeError, ValueError):
            return False

    def accepted_by_doctor(self, doctor):
        ids = self.accepted_ids(doctor)
        return [insurer for insurer in self.active_insurers() if insurer.insurer_id in ids]

    def accepted_by_doctor_id(self, doctor_id):
        doctor = self._session.get(Doctor, doctor_id)
        return self.accepted_by_doctor(doctor) if doctor is not None else []

    def find_by_name(self, text):
        """The insurer named in a free-text question (English or Arabic name), or None."""
        folded = (text or "").casefold()
        for insurer in self.active_insurers():
            if insurer.name.casefold() in folded or (insurer.name_ar and insurer.name_ar in (text or "")):
                return insurer
        return None

    # ---------- admin ----------
    def _clinic_id(self, actor):
        return DoctorDirectoryService(self._database).admin_profile(actor).clinic_id

    def admin_view(self, actor):
        clinic_id = self._clinic_id(actor)
        contracted = self.clinic_insurer_ids(clinic_id)
        doctors = self._session.execute(select(Doctor).where(Doctor.clinic_id == clinic_id)
                                        .order_by(Doctor.full_name)).unique().scalars().all()
        insurers = self._session.execute(select(Insurer).order_by(Insurer.name)).scalars().all()
        return {"insurers": [{"insurer_id": item.insurer_id, "name": item.name, "name_ar": item.name_ar,
                              "is_active": item.is_active, "contracted": item.insurer_id in contracted}
                             for item in insurers],
                "doctors": [{"doctor_id": doctor.doctor_id, "full_name": doctor.full_name,
                             "own": self.doctor_insurer_ids(doctor.doctor_id),
                             "accepted": [item.name for item in self.accepted_by_doctor(doctor)]}
                            for doctor in doctors],
                "contracted": [item for item in insurers if item.insurer_id in contracted and item.is_active]}

    def add_insurer(self, actor, data):
        self._clinic_id(actor)  # admins only
        name = required_text(data, "name", 120)
        name_ar = optional_text(data, "name_ar", 120)
        with self._database.transaction():
            exists = self._session.execute(select(Insurer)).scalars().all()
            if any(item.name.casefold() == name.casefold() for item in exists):
                raise ConflictException("This insurer is already in the catalog.")
            insurer = Insurer(name=name, name_ar=name_ar, is_active=True)
            self._session.add(insurer)
            self._session.flush()
            self._audit.record(actor.user_id, "INSURER_ADDED", "insurer", insurer.insurer_id)
        return insurer

    def _insurer(self, insurer_id):
        insurer = self._session.get(Insurer, insurer_id)
        if insurer is None:
            raise NotFoundException("Insurer not found.")
        return insurer

    def set_contract(self, actor, insurer_id, contracted):
        clinic_id = self._clinic_id(actor)
        with self._database.transaction():
            insurer = self._insurer(insurer_id)
            row = self._session.get(ClinicInsurer, (clinic_id, insurer.insurer_id))
            if contracted and row is None:
                self._session.add(ClinicInsurer(clinic_id=clinic_id, insurer_id=insurer.insurer_id))
            elif not contracted and row is not None:
                self._session.delete(row)
            self._audit.record(actor.user_id, "INSURER_CONTRACT_ADDED" if contracted else "INSURER_CONTRACT_REMOVED",
                               "insurer", insurer.insurer_id)

    def set_doctor_insurers(self, actor, doctor_id, insurer_ids):
        """The doctor's own list; empty = every insurer of the clinic. Ids outside the clinic's contracts are ignored."""
        clinic_id = self._clinic_id(actor)
        with self._database.transaction():
            doctor = self._session.get(Doctor, doctor_id)
            if doctor is None or doctor.clinic_id != clinic_id:
                raise NotFoundException("Doctor not found.")
            allowed = self.clinic_insurer_ids(clinic_id)
            chosen = set()
            for value in insurer_ids or ():
                try:
                    chosen.add(int(value))
                except (TypeError, ValueError):
                    continue
            self._session.execute(delete(DoctorInsurer).where(DoctorInsurer.doctor_id == doctor.doctor_id))
            for insurer_id in sorted(chosen & allowed):
                self._session.add(DoctorInsurer(doctor_id=doctor.doctor_id, insurer_id=insurer_id))
            self._audit.record(actor.user_id, "DOCTOR_INSURERS_SET", "doctor", doctor.doctor_id)
