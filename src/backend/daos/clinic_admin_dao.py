from ..models import ClinicAdmin
from .base_dao import BaseDAO


class ClinicAdminDAO(BaseDAO):
    model = ClinicAdmin

    def __init__(self, database):
        super().__init__(database)

    def find_by_user_id(self, user_id):
        return self.find_one_by(user_id=user_id)

    def find_by_clinic(self, clinic_id):
        return self.find_all_by(clinic_id=clinic_id)
