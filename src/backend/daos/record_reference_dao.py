from sqlalchemy import select

from ..models import RecordReference
from .base_dao import BaseDAO


class RecordReferenceDAO(BaseDAO):
    """References to records kept in external systems (lab, radiology). The portal never stores the record itself."""
    model = RecordReference

    def __init__(self, database):
        super().__init__(database)

    def find_by_patients(self, patient_ids):
        if not patient_ids:
            return []
        statement = (select(RecordReference).where(RecordReference.patient_id.in_(sorted(set(patient_ids))))
                     .order_by(RecordReference.patient_id, RecordReference.record_ref_id))
        return list(self.session.execute(statement).unique().scalars().all())
