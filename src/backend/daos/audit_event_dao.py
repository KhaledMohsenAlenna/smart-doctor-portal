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

    def find_filtered(self, actor_user_ids=None, action=None, limit=200):
        statement = select(AuditEvent)
        if actor_user_ids is not None:
            if not actor_user_ids:
                return []
            statement = statement.where(AuditEvent.actor_user_id.in_(sorted(actor_user_ids)))
        if action:
            statement = statement.where(AuditEvent.action == action)
        statement = statement.order_by(AuditEvent.created_at.desc(), AuditEvent.event_id.desc()).limit(limit)
        return list(self.session.execute(statement).scalars().all())

    def find_actions(self, actor_user_ids):
        if not actor_user_ids:
            return []
        statement = (select(AuditEvent.action).distinct()
                     .where(AuditEvent.actor_user_id.in_(sorted(actor_user_ids))).order_by(AuditEvent.action))
        return list(self.session.execute(statement).scalars())

    def resource_ids_with_action(self, action, resource_type):
        statement = select(AuditEvent.resource_id).where(AuditEvent.action == action,
                                                         AuditEvent.resource_type == resource_type)
        return {value for value in self.session.execute(statement).scalars() if value is not None}
