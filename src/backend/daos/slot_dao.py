from sqlalchemy import delete, func, select

from ..models import AvailabilitySlot, Doctor, SlotStatus
from .base_dao import BaseDAO


class SlotDAO(BaseDAO):
    model = AvailabilitySlot

    def __init__(self, database):
        super().__init__(database)

    def lock_for_update(self, slot_ids):
        """Locks the slots in ascending id order (SD-2), so two transactions cannot deadlock."""
        statement = (select(AvailabilitySlot).where(AvailabilitySlot.slot_id.in_(sorted(set(slot_ids))))
                     .order_by(AvailabilitySlot.slot_id)
                     .with_for_update(of=AvailabilitySlot).execution_options(populate_existing=True))
        return {slot.slot_id: slot for slot in self.session.execute(statement).unique().scalars()}

    def lock_open_after(self, doctor_id, from_utc):
        statement = (select(AvailabilitySlot)
                     .where(AvailabilitySlot.doctor_id == doctor_id, AvailabilitySlot.status == SlotStatus.OPEN,
                            AvailabilitySlot.starts_at > from_utc)
                     .order_by(AvailabilitySlot.slot_id)
                     .with_for_update(of=AvailabilitySlot).execution_options(populate_existing=True))
        return list(self.session.execute(statement).unique().scalars())

    def delete_by_ids(self, slot_ids):
        self.session.execute(delete(AvailabilitySlot).where(AvailabilitySlot.slot_id.in_(slot_ids)))

    def find_ranges(self, doctor_id, from_utc, to_utc):
        """(start, end) of the doctor's slots that touch the period, whatever their status."""
        statement = select(AvailabilitySlot.starts_at, AvailabilitySlot.ends_at).where(
            AvailabilitySlot.doctor_id == doctor_id,
            AvailabilitySlot.starts_at < to_utc,
            AvailabilitySlot.ends_at > from_utc,
        )
        return [tuple(row) for row in self.session.execute(statement)]

    def find_open_by_doctor(self, doctor_id, from_utc, limit=50, to_utc=None):
        statement = (select(AvailabilitySlot)
                     .where(AvailabilitySlot.doctor_id == doctor_id,
                            AvailabilitySlot.status == SlotStatus.OPEN,
                            AvailabilitySlot.starts_at > from_utc))
        if to_utc is not None:
            statement = statement.where(AvailabilitySlot.starts_at < to_utc)
        statement = statement.order_by(AvailabilitySlot.starts_at).limit(limit)
        return list(self.session.execute(statement).unique().scalars().all())

    def save_all(self, slots):
        self.session.add_all(slots)
        self.session.flush()

    def count_by_status(self, doctor_id, from_utc):
        statement = (select(AvailabilitySlot.status, func.count())
                     .where(AvailabilitySlot.doctor_id == doctor_id, AvailabilitySlot.starts_at >= from_utc)
                     .group_by(AvailabilitySlot.status))
        return {status.value: count for status, count in self.session.execute(statement).all()}

    # ---------- Phase 5 read models ----------
    def find_for_doctor_between(self, doctor_id, from_utc, to_utc):
        statement = (select(AvailabilitySlot)
                     .where(AvailabilitySlot.doctor_id == doctor_id, AvailabilitySlot.starts_at >= from_utc,
                            AvailabilitySlot.starts_at < to_utc)
                     .order_by(AvailabilitySlot.starts_at))
        return list(self.session.execute(statement).unique().scalars().all())

    def count_for_clinic_between(self, clinic_id, from_utc, to_utc):
        statement = (select(AvailabilitySlot.status, func.count())
                     .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
                     .where(Doctor.clinic_id == clinic_id, AvailabilitySlot.starts_at >= from_utc,
                            AvailabilitySlot.starts_at < to_utc)
                     .group_by(AvailabilitySlot.status))
        return {status.value: count for status, count in self.session.execute(statement).all()}
