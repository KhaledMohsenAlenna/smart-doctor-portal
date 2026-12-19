from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base
from .enums import RecordAccessPolicy, Role


class RecordReference(Base):
    __tablename__ = "record_references"

    PATIENT_VISIBLE = {
        RecordAccessPolicy.PATIENT_AND_TREATING_DOCTOR.value,
        RecordAccessPolicy.PATIENT_ONLY.value,
    }
    DOCTOR_VISIBLE = {
        RecordAccessPolicy.PATIENT_AND_TREATING_DOCTOR.value,
        RecordAccessPolicy.TREATING_DOCTOR_ONLY.value,
    }

    record_ref_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.patient_id"), nullable=False)
    source_system: Mapped[str] = mapped_column(String(80), nullable=False)
    external_ref: Mapped[str] = mapped_column(String(120), nullable=False)
    access_policy: Mapped[str] = mapped_column(String(40), nullable=False)

    patient = relationship("Patient", lazy="joined")

    def is_accessible_by(self, user_id, role, treating_doctor_user_ids=()):
        role_value = role.value if isinstance(role, Role) else role
        if role_value == Role.PATIENT.value:
            owner_user_id = self.patient.user_id if self.patient is not None else None
            return owner_user_id == user_id and self.access_policy in self.PATIENT_VISIBLE
        if role_value == Role.DOCTOR.value:
            return user_id in set(treating_doctor_user_ids) and self.access_policy in self.DOCTOR_VISIBLE
        return False
