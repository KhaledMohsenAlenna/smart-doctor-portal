"""Notifications: queueing (inside the business transaction) and delivery (background worker).

queue(appointment_id, user_id, type)  one PENDING row per configured channel (NOTIFY_DEFAULT_CHANNELS) the recipient
                                      can receive (SMS / WhatsApp need a phone number on the patient profile).
dispatch_due(now)                     sends due rows. PostgreSQL rows are claimed with FOR UPDATE SKIP LOCKED, so
                                      several workers never send the same message twice. Failures are retried with
                                      backoff (1, 5, 30, 120 minutes) and marked FAILED after Notification.MAX_ATTEMPTS.
schedule_reminders(now)               queues a REMINDER for each booked appointment starting in the next 24 hours.
purge_expired(now)                    deletes chats past CHAT_RETENTION_HOURS (unless a staff ticket is still open),
                                      used confirmation nonces older than a day and auth sessions ended 30+ days ago.
"""
import logging
from datetime import timedelta

from sqlalchemy import delete, exists, select

from ..adapters.notify import DeliveryError, OutgoingMessage
from ..daos.notification_dao import NotificationDAO
from ..models import (Appointment, AppointmentStatus, AvailabilitySlot, Channel, ChatSession, ConfirmationNonce,
                      DeliveryStatus, HandoffRequest, HandoffStatus, Notification, NotificationType, Patient, Session,
                      User, utcnow)
from ..models.base import to_local
from . import notification_templates

logger = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 30, 120)
REMINDER_AHEAD = timedelta(hours=24)
BATCH_SIZE = 50


def configured_channels(config):
    names = (config.get("NOTIFY_DEFAULT_CHANNELS") or "EMAIL").upper().replace(" ", "").split(",")
    return [Channel(name) for name in names if name in Channel.__members__] or [Channel.EMAIL]


NO_EMAIL_SUFFIX = "@patients.invalid"  # patients registered by reception without an e-mail


def address_for(channel, user, patient):
    if channel == Channel.EMAIL:
        return user.email if user and not user.email.endswith(NO_EMAIL_SUFFIX) else None
    return (patient.phone or "").replace(" ", "") or None if patient else None


class NotificationService:
    def __init__(self, database, config=None, senders=None):
        self._database = database
        self._config = config or {}
        self._senders = senders or {}
        self._notifications = NotificationDAO(database)

    # ---------- queueing (called inside the caller's transaction) ----------
    def queue(self, appointment_id, recipient_user_id, notification_type):
        session = self._database.session
        user = session.get(User, recipient_user_id)
        patient = session.execute(select(Patient).where(Patient.user_id == recipient_user_id)).scalar_one_or_none()
        queued = []
        for channel in configured_channels(self._config):
            if address_for(channel, user, patient):
                queued.append(self._notifications.queue(appointment_id, recipient_user_id, notification_type, channel))
        return queued

    # reads used by the doctor / admin views
    def find_for_appointments(self, appointment_ids):
        return self._notifications.find_for_appointments(appointment_ids)

    def find_for_scope(self, clinic_id=None, doctor_id=None, limit=200):
        return self._notifications.find_for_scope(clinic_id, doctor_id, limit)

    # ---------- delivery ----------
    def _due(self, now, limit):
        statement = (select(Notification)
                     .where(Notification.status == DeliveryStatus.PENDING,
                            (Notification.next_attempt_at.is_(None)) | (Notification.next_attempt_at <= now))
                     .order_by(Notification.notification_id).limit(limit))
        if not self._database.is_sqlite:
            statement = statement.with_for_update(skip_locked=True)
        return list(self._database.session.execute(statement).scalars().all())

    def _message(self, notification):
        session = self._database.session
        user = session.get(User, notification.recipient_user_id)
        patient = session.execute(select(Patient).where(Patient.user_id == notification.recipient_user_id)
                                  ).scalar_one_or_none()
        appointment = session.get(Appointment, notification.appointment_id)
        address = address_for(notification.channel, user, patient)
        if not address or appointment is None:
            return None
        doctor = appointment.slot.doctor
        zone = doctor.clinic.timezone
        local = to_local(appointment.slot.starts_at, zone)
        base = self._config.get("PUBLIC_BASE_URL", "").rstrip("/")
        language = (user.preferred_language if user else None) or "en"
        context = {"doctor": doctor.full_name, "clinic": doctor.clinic.name, "date": f"{local:%Y-%m-%d}",
                   "time": f"{local:%H:%M}", "timezone": zone, "link": f"{base}/appointments",
                   "name": patient.full_name if patient else ""}
        kind = notification.type.value
        if notification.channel == Channel.EMAIL:
            subject, body = notification_templates.render(kind, language, **context)
        else:
            subject, body = "", notification_templates.short_text(kind, language, **context)
        return OutgoingMessage(notification.channel, address, body, subject)

    def dispatch_due(self, now=None, limit=BATCH_SIZE):
        """Sends due notifications. Returns {"sent": n, "retry": n, "failed": n}."""
        now = now or utcnow()
        result = {"sent": 0, "retry": 0, "failed": 0}
        with self._database.transaction():
            for notification in self._due(now, limit):
                sender = self._senders.get(notification.channel)
                message = self._message(notification)
                if sender is None or message is None:
                    notification.last_error = "channel_not_configured" if sender is None else "no_address"
                    notification.mark_failed()
                    result["failed"] += 1
                    continue
                try:
                    sender.send(message)
                except DeliveryError as error:
                    notification.last_error = error.reason
                    delay = RETRY_MINUTES[min(notification.attempts or 0, len(RETRY_MINUTES) - 1)]
                    notification.schedule_retry(now + timedelta(minutes=delay))
                    result["failed" if notification.status == DeliveryStatus.FAILED else "retry"] += 1
                    logger.warning("notification_delivery_failed id=%s channel=%s reason=%s",
                                   notification.notification_id, notification.channel.value, error.reason)
                    continue
                notification.mark_sent()
                result["sent"] += 1
        return result

    # ---------- reminders ----------
    def schedule_reminders(self, now=None):
        now = now or utcnow()
        session = self._database.session
        queued = 0
        with self._database.transaction():
            statement = (select(Appointment)
                         .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                         .where(Appointment.status == AppointmentStatus.BOOKED,
                                AvailabilitySlot.starts_at > now,
                                AvailabilitySlot.starts_at <= now + REMINDER_AHEAD,
                                ~exists().where(Notification.appointment_id == Appointment.appointment_id,
                                                Notification.type == NotificationType.REMINDER)))
            for appointment in session.execute(statement).unique().scalars().all():
                queued += len(self.queue(appointment.appointment_id, appointment.patient.user_id,
                                         NotificationType.REMINDER))
        return queued

    # ---------- retention ----------
    def purge_expired(self, now=None):
        now = now or utcnow()
        session = self._database.session
        with self._database.transaction():
            open_ticket = exists().where(HandoffRequest.session_id == ChatSession.session_id,
                                         HandoffRequest.status != HandoffStatus.RESOLVED)
            expired_chats = list(session.execute(
                select(ChatSession.session_id).where(ChatSession.expires_at < now, ~open_ticket)).scalars())
            if expired_chats:
                from ..models import ChatMessage

                session.execute(delete(ChatMessage).where(ChatMessage.session_id.in_(expired_chats)))
                session.execute(delete(HandoffRequest).where(HandoffRequest.session_id.in_(expired_chats)))
                session.execute(delete(ChatSession).where(ChatSession.session_id.in_(expired_chats)))
            nonces = session.execute(delete(ConfirmationNonce).where(
                ConfirmationNonce.used_at < now - timedelta(days=1))).rowcount
            sessions = session.execute(delete(Session).where(
                Session.expires_at < now - timedelta(days=30))).rowcount
        return {"chats": len(expired_chats), "nonces": nonces or 0, "sessions": sessions or 0}
