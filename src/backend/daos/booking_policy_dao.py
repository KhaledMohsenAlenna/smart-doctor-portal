from ..models import BookingPolicy
from .base_dao import BaseDAO


class BookingPolicyDAO(BaseDAO):
    model = BookingPolicy

    def __init__(self, database):
        super().__init__(database)

    def find_by_clinic(self, clinic_id):
        return self.find_one_by(clinic_id=clinic_id)

    def get_or_default(self, clinic_id):
        """The clinic's policy, or the default values when the clinic has none (not saved)."""
        return self.find_by_clinic(clinic_id) or BookingPolicy.default_for(clinic_id)
