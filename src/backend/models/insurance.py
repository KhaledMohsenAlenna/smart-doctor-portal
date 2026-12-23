from typing import Optional

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class Insurer(Base):
    __tablename__ = "insurers"

    insurer_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    name_ar: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    def label(self, language="en"):
        return self.name_ar if language == "ar" and self.name_ar else self.name


class ClinicInsurer(Base):
    """An insurer the clinic has a contract with."""
    __tablename__ = "clinic_insurers"

    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), primary_key=True)
    insurer_id: Mapped[int] = mapped_column(ForeignKey("insurers.insurer_id"), primary_key=True)


class DoctorInsurer(Base):
    """A doctor's own list. A doctor without rows accepts every insurer of the clinic."""
    __tablename__ = "doctor_insurers"

    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.doctor_id"), primary_key=True)
    insurer_id: Mapped[int] = mapped_column(ForeignKey("insurers.insurer_id"), primary_key=True)
