from sqlalchemy import select

from ..models import Doctor, TimeOff
from .base_dao import BaseDAO


class TimeOffDAO(BaseDAO):
    model = TimeOff

    def __init__(self, database):
        super().__init__(database)

    def find_by_doctor(self, doctor_id, from_utc=None):
        statement = select(TimeOff).where(TimeOff.doctor_id == doctor_id)
        if from_utc is not None:
            statement = statement.where(TimeOff.ends_at > from_utc)
        return list(self.session.execute(statement.order_by(TimeOff.starts_at)).scalars().all())

    def find_overlapping(self, doctor_id, starts_at, ends_at):
        statement = select(TimeOff).where(TimeOff.doctor_id == doctor_id, TimeOff.starts_at < ends_at,
                                          TimeOff.ends_at > starts_at)
        return list(self.session.execute(statement).scalars().all())

    def find_for_clinic(self, clinic_id, from_utc):
        statement = (select(TimeOff).join(Doctor, TimeOff.doctor_id == Doctor.doctor_id)
                     .where(Doctor.clinic_id == clinic_id, TimeOff.ends_at > from_utc)
                     .order_by(TimeOff.starts_at))
        return list(self.session.execute(statement).scalars().all())
