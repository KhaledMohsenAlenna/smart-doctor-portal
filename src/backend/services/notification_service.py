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
                      DeliveryStatus, HandoffRequest, HandoffStatus, Notification, NotificationType, Patient, PromptKind,
                      Session, User, utcnow)
from ..models.base import to_local
from . import notification_templates
from .messaging import build_phone_message, open_prompt, phone_of, prompt_buttons

logger = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 30, 120)
REMINDER_AHEAD = timedelta(hours=24)
BATCH_SIZE = 50


def configured_channels(config):
    names = (config.get("NOTIFY_DEFAULT_CHANNELS") or "EMAIL").upper().replace(" ", "").split(",")
    return [Channel(name) for name in names if name in Channel.__members__] or [Channel.EMAIL]


NO_EMAIL_SUFFIX = "@patients.invalid"  # placeholder addresses of older desk registrations (migration 0006 clears them)
PROMPT_KINDS = {NotificationType.REMINDER: PromptKind.REMINDER}


def address_for(channel, user, patient):
    """E-mail address or E.164 mobile for the channel, or None when the recipient cannot get it."""
    if channel == Channel.EMAIL:
        email = user.email if user is not None else None
        return email if email and not email.endswith(NO_EMAIL_SUFFIX) else None
    return phone_of(user, patient)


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

    def _message(self, notification, now):
        """(OutgoingMessage, None, prompt) or (None, reason, None)."""
        session = self._database.session
        user = session.get(User, notification.recipient_user_id)
        patient = session.execute(select(Patient).where(Patient.user_id == notification.recipient_user_id)
                                  ).scalar_one_or_none()
        appointment = session.get(Appointment, notification.appointment_id)
        address = address_for(notification.channel, user, patient)
        if not address or appointment is None:
            return None, "no_address", None
        doctor = appointment.slot.doctor
        zone = doctor.clinic.timezone
        local = to_local(appointment.slot.starts_at, zone)
        base = self._config.get("PUBLIC_BASE_URL", "").rstrip("/")
        language = (user.preferred_language if user else None) or "en"
        name = patient.full_name if patient else ""
        context = {"doctor": doctor.full_name, "clinic": doctor.clinic.name, "date": f"{local:%Y-%m-%d}",
                   "time": f"{local:%H:%M}", "timezone": zone, "link": f"{base}/appointments", "name": name}
        kind = notification.type.value
        if notification.channel == Channel.EMAIL:
            subject, body = notification_templates.render(kind, language, **context)
            return OutgoingMessage(notification.channel, address, body, subject), None, None
        prompt_kind = PROMPT_KINDS.get(notification.type)
        prompt = open_prompt(session, address, notification.channel, prompt_kind, now,
                             appointment_id=appointment.appointment_id) if prompt_kind else None
        body = notification_templates.short_text(kind, language, reply_hint=prompt is not None,
                                                 hint_first=notification.channel == Channel.SMS, **context)
        params = (name, doctor.full_name, doctor.clinic.name, context["date"], context["time"])
        message, reason = build_phone_message(self._config, session, notification.channel, address, body, kind,
                                              language, params, prompt_buttons(prompt) if prompt else (), now=now)
        if message is None and prompt is not None:
            session.delete(prompt)
            prompt = None
        return message, reason, prompt

    def dispatch_due(self, now=None, limit=BATCH_SIZE):
        """Sends due notifications. Returns {"sent": n, "retry": n, "failed": n}."""
        now = now or utcnow()
        result = {"sent": 0, "retry": 0, "failed": 0}
        session = self._database.session
        with self._database.transaction():
            for notification in self._due(now, limit):
                sender = self._senders.get(notification.channel)
                if sender is None:
                    notification.last_error = "channel_not_configured"
                    notification.mark_failed()
                    result["failed"] += 1
                    continue
                message, reason, prompt = self._message(notification, now)
                if message is None:
                    notification.last_error = reason  # no_address | template_not_configured
                    notification.mark_failed()
                    result["failed"] += 1
                    continue
                try:
                    provider_id = sender.send(message)
                except DeliveryError as error:
                    if prompt is not None:
                        session.delete(prompt)  # nothing was asked: a later reply must not match it
                    notification.last_error = error.reason
                    delay = RETRY_MINUTES[min(notification.attempts or 0, len(RETRY_MINUTES) - 1)]
                    notification.schedule_retry(now + timedelta(minutes=delay))
                    result["failed" if notification.status == DeliveryStatus.FAILED else "retry"] += 1
                    logger.warning("notification_delivery_failed id=%s channel=%s reason=%s",
                                   notification.notification_id, notification.channel.value, error.reason)
                    continue
                notification.mark_sent()
                notification.provider_message_id = str(provider_id or "")[:120] or None
                if prompt is not None:
                    prompt.provider_message_id = notification.provider_message_id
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
