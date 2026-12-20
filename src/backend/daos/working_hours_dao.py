from sqlalchemy import delete, select

from ..models import WorkingHours
from .base_dao import BaseDAO


class WorkingHoursDAO(BaseDAO):
    model = WorkingHours

    def __init__(self, database):
        super().__init__(database)

    def find_by_doctor(self, doctor_id):
        statement = (select(WorkingHours).where(WorkingHours.doctor_id == doctor_id)
                     .order_by(WorkingHours.weekday, WorkingHours.start_time))
        return list(self.session.execute(statement).scalars().all())

    def delete_by_doctor(self, doctor_id):
        self.session.execute(delete(WorkingHours).where(WorkingHours.doctor_id == doctor_id))
        self.session.flush()
