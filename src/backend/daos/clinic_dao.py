from src.backend.extensions import db
from src.backend.models import Clinic
from .base_dao import BaseDAO


class ClinicDAO(BaseDAO):
    model = Clinic

    def list_active(self):
        return (db.session.query(Clinic).filter(Clinic.is_active.is_(True))
                .order_by(Clinic.name).all())
