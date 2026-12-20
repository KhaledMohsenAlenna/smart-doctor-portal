from sqlalchemy import select

from ..models import Specialty
from .base_dao import BaseDAO


class SpecialtyDAO(BaseDAO):
    model = Specialty

    def __init__(self, database):
        super().__init__(database)

    def find_all(self):
        return list(self.session.execute(select(Specialty).order_by(Specialty.name)).scalars().all())

    def find_by_name(self, name):
        return self.find_one_by(name=name)
