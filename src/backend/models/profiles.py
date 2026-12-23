from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, enum_column_type, utcnow
from .enums import Relationship
from .exceptions import ValidationException


class Patient(Base):
    __tablename__ = "patients"

    patient_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    date_of_birth: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    def update_profile(self, full_name, phone):
        name = (full_name or "").strip()
        if not name:
            raise ValidationException("Full name is required.")
        self.full_name = name[:120]
        self.phone = (phone or "").strip()[:20] or None


class Doctor(Base):
    __tablename__ = "doctors"

    doctor_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False, unique=True)
    specialty_id: Mapped[int] = mapped_column(ForeignKey("specialties.specialty_id"), nullable=False)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    bio: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    clinic = relationship("Clinic", lazy="joined")
    specialty = relationship("Specialty", lazy="joined")

    def is_discoverable(self):
        clinic_active = self.clinic.is_active if self.clinic is not None else True
        return bool(self.is_active) and clinic_active

    def update_profile(self, bio):
        self.bio = (bio or "").strip() or None


class ClinicAdmin(Base):
    __tablename__ = "clinic_admins"

    admin_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False, unique=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False)

    def can_manage(self, clinic_id):
        return clinic_id is not None and self.clinic_id == clinic_id


class SupportStaff(Base):
    """A receptionist / support agent of one clinic (role SUPPORT)."""
    __tablename__ = "support_staff"

    staff_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False, unique=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)


class Dependent(Base):
    """A family member (child, parent...) a patient books for. Has no account: the guardian manages the bookings."""
    __tablename__ = "dependents"

    dependent_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    guardian_patient_id: Mapped[int] = mapped_column(ForeignKey("patients.patient_id"), nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    relationship: Mapped[Relationship] = mapped_column(enum_column_type(Relationship), nullable=False)
    date_of_birth: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
