from sqlalchemy import select

from ..models import Clinic
from .base_dao import BaseDAO


class ClinicDAO(BaseDAO):
    model = Clinic

    def __init__(self, database):
        super().__init__(database)

    def find_all(self):
        return list(self.session.execute(select(Clinic).order_by(Clinic.name)).scalars().all())

    def find_by_name(self, name):
        return self.find_one_by(name=name)
