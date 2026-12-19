"""OpsViewsService: Phase 5 read-only operational views (audit trail, notification delivery).

RBAC: a clinic admin sees the events and notifications of their own clinic (its admins, its doctors
and the patients who booked there); a doctor sees only their own actions and the notifications
of their own appointments; every other role gets 403.
"""
import importlib.util

from sqlalchemy import select

from ..daos.appointment_dao import AppointmentDAO
from ..daos.audit_event_dao import AuditEventDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.notification_dao import NotificationDAO
from ..daos.user_dao import UserDAO
from ..models import Patient, Role
from ..models.base import to_local
from ..models.exceptions import ForbiddenException
from .schedule_service import ScheduleService

DISPATCHER_MODULE = "backend.services.notification_dispatcher"
BACKGROUND_REQUEST_ID = "background-job"


def dispatcher_configured():
    """True only when the (Phase 4 bonus) dispatcher module exists in this workspace."""
    try:
        return importlib.util.find_spec(DISPATCHER_MODULE) is not None
    except (ImportError, ValueError):
        return False


class OpsViewsService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._events = AuditEventDAO(database)
        self._users = UserDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._doctors = DoctorDAO(database)
        self._appointments = AppointmentDAO(database)
        self._notifications = NotificationDAO(database)
        self._schedule = ScheduleService(database, config)

    def _scope(self, actor):
        """('clinic', clinic_id) for an admin, ('doctor', doctor) for a doctor; 403 otherwise."""
        if actor is not None and actor.role == Role.CLINIC_ADMIN:
            admin = self._admins.find_by_user_id(actor.user_id)
            if admin is None:
                raise ForbiddenException("This account is not linked to a clinic.")
            return "clinic", admin.clinic_id
        if actor is not None and actor.role == Role.DOCTOR:
            return "doctor", self._schedule.doctor_for(actor)
        raise ForbiddenException("Only clinic admins and doctors can open operational views.")

    def _visible_actor_ids(self, actor):
        kind, value = self._scope(actor)
        if kind == "doctor":
            return {actor.user_id}
        ids = {admin.user_id for admin in self._admins.find_by_clinic(value)}
        ids |= {doctor.user_id for doctor in self._doctors.find_by_clinic(value)}
        patient_ids = self._appointments.patient_ids_for_clinic(value)
        if patient_ids:
            ids |= set(self._database.session.execute(
                select(Patient.user_id).where(Patient.patient_id.in_(sorted(patient_ids)))).scalars())
        return ids

    # ---------- audit trail ----------
    def audit_log(self, actor, action=None, limit=200):
        actor_ids = self._visible_actor_ids(actor)
        events = self._events.find_filtered(actor_ids, (action or "").strip().upper() or None, limit)
        users = self._users.find_by_ids({event.actor_user_id for event in events})
        rows = []
        for event in events:
            user = users.get(event.actor_user_id)
            rows.append({"event_id": event.event_id, "actor": user.email if user else f"user #{event.actor_user_id}",
                         "role": user.role.value if user else "?", "action": event.action,
                         "target": f"{event.resource_type} #{event.resource_id}" if event.resource_id is not None
                         else event.resource_type,
                         "timestamp": event.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                         "channel": "background job" if event.request_id == BACKGROUND_REQUEST_ID else "web request",
                         "request_id": event.request_id})
        return {"rows": rows, "actions": self._events.find_actions(actor_ids), "action": (action or "").upper()}

    # ---------- notification delivery ----------
    def notifications(self, actor, limit=200):
        kind, value = self._scope(actor)
        pairs = (self._notifications.find_for_scope(clinic_id=value, limit=limit) if kind == "clinic"
                 else self._notifications.find_for_scope(doctor_id=value.doctor_id, limit=limit))
        rows = []
        for notification, appointment in pairs:
            zone = appointment.slot.doctor.clinic.timezone
            rows.append({"notification_id": notification.notification_id, "type": notification.type.value,
                         "channel": notification.channel.value, "status": notification.status.value,
                         "attempts": notification.attempts, "max_attempts": notification.MAX_ATTEMPTS,
                         "next_attempt_at": (notification.next_attempt_at.strftime("%Y-%m-%d %H:%M UTC")
                                             if notification.next_attempt_at else None),
                         "appointment_id": appointment.appointment_id,
                         "appointment_time": f"{to_local(appointment.slot.starts_at, zone):%Y-%m-%d %H:%M}"})
        counts = {status: sum(1 for row in rows if row["status"] == status) for status in ("PENDING", "SENT", "FAILED")}
        return {"rows": rows, "counts": counts, "dispatcher_configured": dispatcher_configured()}

