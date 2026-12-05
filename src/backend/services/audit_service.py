from flask import g, has_request_context

from ..daos.audit_event_dao import AuditEventDAO
from ..models import AuditEvent, utcnow


class AuditService:
    """Records who did what. Called inside the caller's transaction."""

    def __init__(self, database):
        self._events = AuditEventDAO(database)

    @staticmethod
    def _request_id():
        if has_request_context():
            return (getattr(g, "request_id", None) or "no-request-id")[:40]
        return "background-job"

    def record(self, actor_user_id, action, resource_type, resource_id=None):
        return self._events.save(AuditEvent(
            actor_user_id=actor_user_id,
            action=action[:80],
            resource_type=resource_type[:50],
            resource_id=resource_id,
            request_id=self._request_id(),
            created_at=utcnow(),
        ))
