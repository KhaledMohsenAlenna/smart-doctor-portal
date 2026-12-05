from src.backend.extensions import db
from src.backend.models import Specialty
from .base_dao import BaseDAO


class SpecialtyDAO(BaseDAO):
    model = Specialty

    def list_all(self):
        return db.session.query(Specialty).order_by(Specialty.name).all()
