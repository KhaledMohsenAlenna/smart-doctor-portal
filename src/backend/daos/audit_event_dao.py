from sqlalchemy import select

from ..models import AuditEvent
from .base_dao import BaseDAO


class AuditEventDAO(BaseDAO):
    """Append-only: only save and read. update/delete are rejected by the model and the database."""

    model = AuditEvent

    def __init__(self, database):
        super().__init__(database)

    def update(self, entity):
        raise NotImplementedError("audit_events is append-only.")

    def soft_delete(self, entity_id):
        raise NotImplementedError("audit_events is append-only.")

    def find_recent(self, limit=50):
        statement = select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(limit)
        return list(self.session.execute(statement).scalars().all())
