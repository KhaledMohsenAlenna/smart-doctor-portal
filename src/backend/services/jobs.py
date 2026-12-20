"""System use cases that run as jobs (UC-37 .. UC-41, Design Appendix B).

  dispatch     NotificationDispatchJob  sends PENDING notifications; on failure retries with exponential back-off,
                                        FAILED after Notification.MAX_ATTEMPTS
  reminders    ReminderJob              queues one REMINDER for each BOOKED appointment starting within 24 hours
  expiry       DocumentExpiryJob        records the expiry of published knowledge documents (they are already
                                        excluded from retrieval) once, in the audit log
  slots        SlotGenerationJob        keeps every active doctor's slots generated over the booking horizon
  retention    ChatRetentionJob         deletes chat sessions past CHAT_RETENTION_HOURS (not ones with an open ticket)

Run them with `flask --app "backend.app:create_app()" jobs run [name ...]` (cron / scheduler) or from the admin
Operations page. Every job is idempotent, so running it twice changes nothing more.
"""
import logging
from datetime import timedelta

from ..adapters.messaging import DeliveryError, build_sender
from ..daos.appointment_dao import AppointmentDAO
from ..daos.audit_event_dao import AuditEventDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.chat_dao import HandoffRequestDAO, delete_chat_session, expired_chat_sessions
from ..daos.doctor_dao import DoctorDAO
from ..daos.knowledge_dao import KnowledgeDocumentDAO
from ..daos.notification_dao import NotificationDAO
from ..daos.patient_dao import PatientDAO
from ..daos.user_dao import UserDAO
from ..daos.working_hours_dao import WorkingHoursDAO
from ..models import Actor, DeliveryStatus, NotificationType, Role, utcnow
from ..models.base import to_local
from ..models.exceptions import DomainException
from .account_service import NOTIFICATION_TEXT
from .audit_service import AuditService
from .schedule_service import ScheduleService

logger = logging.getLogger(__name__)
REMINDER_WINDOW = timedelta(hours=24)
DOCUMENT_EXPIRED = "KNOWLEDGE_EXPIRED"


def retry_delay(attempts):
    """1, 2, 4, 8 ... minutes, at most one hour."""
    return timedelta(minutes=min(60, 2 ** max(0, attempts - 1)))


class NotificationDispatchJob:
    name = "dispatch"

    def __init__(self, database, config, sender=None):
        self._database = database
        self._sender = sender or build_sender(config)
        self._notifications = NotificationDAO(database)
        self._users = UserDAO(database)
        self._patients = PatientDAO(database)
        self._appointments = AppointmentDAO(database)

    def _message(self, notification):
        appointment = self._appointments.find_by_id(notification.appointment_id)
        slot = appointment.slot if appointment else None
        when = ""
        if slot is not None and slot.doctor is not None:
            when = (f" Doctor: {slot.doctor.full_name}, "
                    f"{to_local(slot.starts_at, slot.doctor.clinic.timezone):%Y-%m-%d %H:%M} "
                    f"({slot.doctor.clinic.name}).")
        text = NOTIFICATION_TEXT.get(notification.type.value, notification.type.value)
        return f"ClinicCare: {text}", f"{text}{when}\nAppointment #{notification.appointment_id}."

    def _address(self, notification, user):
        """E-mail address for EMAIL, the patient's phone number for SMS."""
        if user is None:
            return None
        if getattr(notification.channel, "value", notification.channel) == "SMS":
            patient = self._patients.find_by_user_id(user.user_id)
            return patient.phone if patient else None
        return user.email

    def run(self, now=None):
        now = now or utcnow()
        result = {"sent": 0, "retry": 0, "failed": 0}
        with self._database.transaction():
            due = self._notifications.find_due(now)
            users = self._users.find_by_ids([notification.recipient_user_id for notification in due])
            for notification in due:
                user = users.get(notification.recipient_user_id)
                subject, body = self._message(notification)
                try:
                    self._sender.send(notification.channel, self._address(notification, user), subject, body)
                    notification.mark_sent()
                    result["sent"] += 1
                except DeliveryError:
                    notification.schedule_retry(now + retry_delay((notification.attempts or 0) + 1))
                    result["failed" if notification.status == DeliveryStatus.FAILED else "retry"] += 1
        return result


class ReminderJob:
    name = "reminders"

    def __init__(self, database, config=None):
        self._database = database
        self._appointments = AppointmentDAO(database)
        self._notifications = NotificationDAO(database)

    def run(self, now=None):
        now = now or utcnow()
        queued = 0
        with self._database.transaction():
            for appointment in self._appointments.find_booked_starting_between(now, now + REMINDER_WINDOW):
                if not self._notifications.has_type_for_appointment(appointment.appointment_id,
                                                                    NotificationType.REMINDER):
                    self._notifications.queue(appointment.appointment_id, appointment.patient.user_id,
                                              NotificationType.REMINDER)
                    queued += 1
        return {"queued": queued}


class DocumentExpiryJob:
    name = "expiry"

    def __init__(self, database, config=None):
        self._database = database
        self._documents = KnowledgeDocumentDAO(database)
        self._events = AuditEventDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._audit = AuditService(database)

    def run(self, now=None):
        now = now or utcnow()
        recorded = self._events.resource_ids_with_action(DOCUMENT_EXPIRED, "knowledge_document")
        newly = []
        with self._database.transaction():
            for document in self._documents.find_expired_published(now):
                if document.document_id in recorded:
                    continue
                admins = self._admins.find_by_clinic(document.clinic_id)
                if admins:  # the audit row is written on behalf of the clinic's (first) admin
                    self._audit.record(admins[0].user_id, DOCUMENT_EXPIRED, "knowledge_document",
                                       document.document_id)
                newly.append(document.document_id)
        return {"expired": len(newly)}


class SlotGenerationJob:
    name = "slots"

    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._doctors = DoctorDAO(database)
        self._hours = WorkingHoursDAO(database)

    def run(self, now=None):
        now = now or utcnow()
        schedule = ScheduleService(self._database, self._config)
        result = {"doctors": 0, "created": 0}
        for doctor in self._doctors.find_active():
            if not self._hours.find_by_doctor(doctor.doctor_id):
                continue
            try:
                outcome = schedule.generate_slots(Actor.of(doctor.user_id, Role.DOCTOR, doctor.clinic_id), now=now)
            except DomainException as error:  # one doctor's problem never stops the others
                logger.warning("slot_job_skipped doctor_id=%s reason=%s", doctor.doctor_id, error.error_code)
                continue
            result["doctors"] += 1
            result["created"] += outcome["created"]
        return result


class ChatRetentionJob:
    name = "retention"

    def __init__(self, database, config=None):
        self._database = database
        self._handoffs = HandoffRequestDAO(database)

    def run(self, now=None):
        now = now or utcnow()
        deleted = 0
        with self._database.transaction():
            for chat in expired_chat_sessions(self._database, now):
                handoff = self._handoffs.find_by_session(chat.session_id)
                if handoff is not None and handoff.is_open():
                    continue  # staff still has to answer
                delete_chat_session(self._database, chat)
                deleted += 1
        return {"deleted_sessions": deleted}


JOBS = (NotificationDispatchJob, ReminderJob, DocumentExpiryJob, SlotGenerationJob, ChatRetentionJob)
JOB_NAMES = tuple(job.name for job in JOBS)


def run_jobs(database, config, names=None, now=None, sender=None):
    """Runs the named jobs (all by default) in a safe order: reminders before dispatch, so they go out at once."""
    order = ("expiry", "slots", "reminders", "dispatch", "retention")
    wanted = [name for name in order if not names or name in names]
    unknown = set(names or ()) - set(JOB_NAMES)
    if unknown:
        raise ValueError(f"Unknown job(s): {', '.join(sorted(unknown))}. Known: {', '.join(JOB_NAMES)}")
    results = {}
    for name in wanted:
        job_class = next(job for job in JOBS if job.name == name)
        job = job_class(database, config, sender) if job_class is NotificationDispatchJob else job_class(database,
                                                                                                         config)
        results[name] = job.run(now)
        logger.info("job_finished name=%s result=%s", name, results[name])
    return results
