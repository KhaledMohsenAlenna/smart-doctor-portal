from datetime import datetime
from sqlalchemy import and_, func, or_
from src.backend.extensions import db
from src.backend.models import AvailabilitySlot, Clinic, Doctor, Specialty
from .base_dao import BaseDAO


class DoctorDAO(BaseDAO):
    model = Doctor

    def search(self, *, specialty_id=None, clinic_id=None, name=None,
               now: datetime, date_windows=None, page=1, page_size=10):
        """Return (rows, total). Only active doctors in active clinics.

        rows: list of (Doctor, Specialty, Clinic, next_slot_start_utc or None)
        date_windows: optional {clinic_id: (start_utc, end_utc)}; when given,
        only doctors with an OPEN slot inside their clinic's window are kept.
        """
        next_slot = (db.session.query(
                        AvailabilitySlot.doctor_id.label("doctor_id"),
                        func.min(AvailabilitySlot.starts_at).label("next_start"))
                     .filter(AvailabilitySlot.status == "OPEN",
                             AvailabilitySlot.starts_at > now)
                     .group_by(AvailabilitySlot.doctor_id)
                     .subquery())

        q = (db.session.query(Doctor, Specialty, Clinic, next_slot.c.next_start)
             .join(Specialty, Specialty.specialty_id == Doctor.specialty_id)
             .join(Clinic, Clinic.clinic_id == Doctor.clinic_id)
             .outerjoin(next_slot, next_slot.c.doctor_id == Doctor.doctor_id)
             .filter(Doctor.is_active.is_(True), Clinic.is_active.is_(True)))

        if specialty_id:
            q = q.filter(Doctor.specialty_id == specialty_id)
        if clinic_id:
            q = q.filter(Doctor.clinic_id == clinic_id)
        if name:
            like = "%" + name.replace("%", r"\%").replace("_", r"\_") + "%"
            q = q.filter(Doctor.full_name.like(like, escape="\\"))

        if date_windows is not None:
            if not date_windows:
                return [], 0
            conds = []
            for cid, (start, end) in date_windows.items():
                day_open = (db.session.query(AvailabilitySlot.slot_id)
                            .filter(AvailabilitySlot.doctor_id == Doctor.doctor_id,
                                    AvailabilitySlot.status == "OPEN",
                                    AvailabilitySlot.starts_at > now,
                                    AvailabilitySlot.starts_at >= start,
                                    AvailabilitySlot.starts_at < end)
                            .exists())
                conds.append(and_(Doctor.clinic_id == cid, day_open))
            q = q.filter(or_(*conds))

        total = q.order_by(None).count()
        rows = (q.order_by(next_slot.c.next_start.is_(None),
                           next_slot.c.next_start, Doctor.full_name)
                .offset((page - 1) * page_size).limit(page_size).all())
        return rows, total
