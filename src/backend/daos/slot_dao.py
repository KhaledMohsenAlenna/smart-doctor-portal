from sqlalchemy import func, select

from ..models import AvailabilitySlot, SlotStatus
from .base_dao import BaseDAO


class SlotDAO(BaseDAO):
    model = AvailabilitySlot

    def __init__(self, database):
        super().__init__(database)

    def find_start_times(self, doctor_id, from_utc, to_utc):
        """Start times of the doctor's slots in [from_utc, to_utc), whatever their status."""
        statement = select(AvailabilitySlot.starts_at).where(
            AvailabilitySlot.doctor_id == doctor_id,
            AvailabilitySlot.starts_at >= from_utc,
            AvailabilitySlot.starts_at < to_utc,
        )
        return set(self.session.execute(statement).scalars().all())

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
