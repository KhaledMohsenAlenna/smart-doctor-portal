"""Two-way WhatsApp / SMS.

Outbound  build_phone_message() decides how a message to a mobile may be sent:
          SMS                      always free text (one segment).
          WhatsApp, window open    free text: the patient wrote to us in the last 24 hours (inbound_messages).
          WhatsApp, window closed  only a Meta-approved template (WHATSAPP_TEMPLATE_<KIND>, or Twilio
                                   TWILIO_CONTENT_SID_<KIND>); without one the message is skipped with
                                   "template_not_configured" instead of failing at Meta.
          Reminders and waitlist offers create a message_prompts row first, so the quick-reply buttons carry
          "P<prompt_id>:1" / "P<prompt_id>:2" and a typed "1" / "2" answers the latest prompt.
Inbound   ReplyService.handle() (from the signed webhooks) applies a reply exactly once (unique provider message id):
          reminder       1 = confirm attendance (appointments.confirmed_at), 2 = cancel (clinic window applies;
                         a freed slot goes to the waitlist)
          waitlist offer 1 = book the held time, 2 = pass it to the next waiting patient
          Any message from a number proves it: phone_verified_at is set. The answer is queued in outbound_messages
          (free text is allowed: the patient just wrote) and the worker delivers it.
Metrics   no_show_metrics(): reminders sent, confirmations, early cancellations by reply, offers taken by reply and
          the no-show rate of confirmed vs unconfirmed visits.
"""
import logging
import re
from datetime import timedelta

from sqlalchemy import func, select

from ..adapters.notify import DeliveryError, OutgoingMessage, TemplateMessage
from ..models import (Actor, Appointment, AppointmentStatus, AvailabilitySlot, BookingChannel, Channel,
                      DeliveryStatus, Doctor, InboundMessage, MessagePrompt, Notification, NotificationType,
                      OutboundMessage, Patient, PromptKind, ReplyIntent, Role, User, WaitlistEntry, WaitlistStatus,
                      utcnow)
from ..models.base import to_local
from ..models.exceptions import ConflictException, DomainException, PolicyViolationException
from .phone import normalize_phone

logger = logging.getLogger(__name__)

TEMPLATE_KINDS = ("OTP", "REMINDER", "WAITLIST_OFFER", "BOOKED", "CANCELLED", "RESCHEDULED", "SCHEDULE_CHANGED")
WINDOW = timedelta(hours=24)
RETRY_MINUTES = (1, 5, 30, 120)
CANCEL_REASON = "WHATSAPP_REPLY"
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_PAYLOAD = re.compile(r"^P(\d{1,12}):([12])$")
CONFIRM_WORDS = {"1", "confirm", "confirmed", "yes", "ok", "book", "نعم", "ايوه", "أيوه", "تأكيد", "تاكيد", "اكد", "أكد",
                 "موافق", "احجز"}
CANCEL_WORDS = {"2", "cancel", "no", "pass", "لا", "إلغاء", "الغاء", "الغي", "ألغي", "اعتذر"}

REPLIES = {
    "confirmed": {"en": "Thank you, your visit with {doctor} on {date} at {time} is confirmed.",
                  "ar": "شكرًا، تم تأكيد ميعادك مع {doctor} يوم {date} الساعة {time}."},
    "cancelled": {"en": "Your appointment with {doctor} on {date} at {time} is cancelled. The time goes to another "
                        "patient. Book again any time: {link}",
                  "ar": "تم إلغاء ميعادك مع {doctor} يوم {date} الساعة {time}، والميعاد هيروح لمريض تاني. تقدر تحجز "
                        "تاني في أي وقت: {link}"},
    "too_late": {"en": "It is too late to cancel online. Please call the clinic.",
                 "ar": "فات ميعاد الإلغاء أونلاين. من فضلك كلم العيادة."},
    "not_booked": {"en": "That appointment is no longer booked, so nothing changed.",
                   "ar": "الميعاد ده مش محجوز دلوقتي، فماحصلش أي تغيير."},
    "offer_booked": {"en": "Booked: {doctor} on {date} at {time}. See you then. Manage it: {link}",
                     "ar": "تم الحجز: {doctor} يوم {date} الساعة {time}. تقدر تتابعه من هنا: {link}"},
    "offer_declined": {"en": "OK, we offered the time to the next patient and took you off this waitlist.",
                       "ar": "تمام، عرضنا الميعاد على المريض اللي بعدك وشيلناك من قائمة الانتظار دي."},
    "offer_expired": {"en": "Sorry, this time is no longer held for you.",
                      "ar": "للأسف الميعاد ده مبقاش محجوز ليك."},
    "offer_failed": {"en": "Sorry, we could not book this time: {reason}",
                     "ar": "للأسف ماقدرناش نحجز الميعاد ده: {reason}"},
    "help": {"en": "Reply 1 to confirm or 2 to cancel your latest appointment message. For anything else, please "
                   "call the clinic.",
             "ar": "رد بـ 1 للتأكيد أو 2 للإلغاء على آخر رسالة ميعاد. لأي حاجة تانية كلم العيادة من فضلك."},
}


def reply_intent(text):
    """1 / ١ / confirm / نعم -> CONFIRM; 2 / ٢ / cancel / لا -> CANCEL; anything else -> OTHER."""
    value = (text or "").translate(_ARABIC_DIGITS).strip().lower().strip(".!؟? ")
    if value in CONFIRM_WORDS:
        return ReplyIntent.CONFIRM
    if value in CANCEL_WORDS:
        return ReplyIntent.CANCEL
    return ReplyIntent.OTHER


def template_for(config, kind, language, params, buttons=(), url_button=""):
    """The approved template for kind (Meta name or Twilio Content SID), or None when none is configured."""
    name = (config.get(f"WHATSAPP_TEMPLATE_{kind}") or "").strip()
    content_sid = (config.get(f"TWILIO_CONTENT_SID_{kind}") or "").strip()
    if not name and not content_sid:
        return None
    code = config.get("WHATSAPP_TEMPLATE_LANG_AR", "ar") if language == "ar" else \
        config.get("WHATSAPP_TEMPLATE_LANG_EN", "en")
    return TemplateMessage(kind=kind, name=name, language=code, params=[str(value) for value in params],
                           buttons=list(buttons), url_button=url_button, content_sid=content_sid)


def phone_of(user, patient):
    """The mobile number messages go to: the account's verified-or-not E.164 number, else the profile phone."""
    if user is not None and user.phone_e164:
        return user.phone_e164
    return normalize_phone(patient.phone) if patient is not None and patient.phone else None


def window_open(session, phone, now):
    """True when the number wrote to us within 24 hours (WhatsApp customer-service window)."""
    if not phone:
        return False
    last = session.execute(select(func.max(InboundMessage.received_at)).where(
        InboundMessage.from_phone == phone)).scalar()
    return last is not None and now - last < WINDOW


def build_phone_message(config, session, channel, phone, body, kind, language, params=(), buttons=(),
                        url_button="", now=None):
    """OutgoingMessage for SMS / WhatsApp, or (None, reason) when WhatsApp would need a missing template."""
    now = now or utcnow()
    if channel != Channel.WHATSAPP:
        return OutgoingMessage(channel, phone, body), None
    template = template_for(config, kind, language, params, buttons, url_button)
    if window_open(session, phone, now) and kind != "OTP":
        return OutgoingMessage(channel, phone, body), None  # free text inside the window
    if template is None:
        return None, "template_not_configured"
    return OutgoingMessage(channel, phone, body, template=template), None


def open_prompt(session, phone, channel, kind, now, appointment_id=None, entry_id=None):
    """Creates the prompt before sending (its id goes into the quick-reply payloads)."""
    prompt = MessagePrompt(phone_e164=phone, channel=channel, kind=kind, appointment_id=appointment_id,
                           waitlist_entry_id=entry_id, sent_at=now)
    session.add(prompt)
    session.flush()
    return prompt


def prompt_buttons(prompt):
    return [f"P{prompt.prompt_id}:1", f"P{prompt.prompt_id}:2"]


class ReplyService:
    def __init__(self, database, config, senders=None):
        self._database = database
        self._config = config or {}
        self._senders = senders or {}

    @property
    def _session(self):
        return self._database.session

    # ---------- inbound ----------
    def handle(self, provider, provider_message_id, channel, from_raw, text=None, payload=None, now=None):
        """Applies one inbound message. Returns the outcome code ("duplicate" when it was already applied)."""
        now = now or utcnow()
        phone = normalize_phone(from_raw)
        if not phone or not provider_message_id:
            return "ignored"
        message_id = str(provider_message_id)[:120]
        if self._session.execute(select(InboundMessage.inbound_id).where(
                InboundMessage.provider == provider, InboundMessage.provider_message_id == message_id)).first():
            return "duplicate"
        prompt_id, intent = self._read(payload, text)
        try:
            with self._database.transaction():
                record = self._record(provider, message_id, channel, phone, intent, now)
                user, patient = self._mark_verified(phone, now)
                prompt = self._prompt(phone, prompt_id, now)
                record.prompt_id = prompt.prompt_id if prompt else None
                outcome, context = self._apply(prompt, intent, patient, now)
                record.outcome = outcome
                if prompt is not None and intent != ReplyIntent.OTHER:
                    prompt.answered_at, prompt.answer = now, intent.value
                self._answer(channel, phone, outcome, context, user, patient)
        except ConflictException as error:
            if self._is_duplicate(provider, message_id):
                return "duplicate"
            return self._record_failure(provider, message_id, channel, phone, intent, now, error)
        except DomainException as error:
            return self._record_failure(provider, message_id, channel, phone, intent, now, error)
        logger.info("inbound_reply provider=%s channel=%s outcome=%s", provider, channel.value, outcome)
        return outcome

    @staticmethod
    def _read(payload, text):
        match = _PAYLOAD.match((payload or "").strip())
        if match:
            return int(match.group(1)), ReplyIntent.CONFIRM if match.group(2) == "1" else ReplyIntent.CANCEL
        return None, reply_intent(payload or text)

    def _record(self, provider, message_id, channel, phone, intent, now):
        record = InboundMessage(provider=provider, provider_message_id=message_id, channel=channel,
                                from_phone=phone, reply=intent.value, outcome="processing", received_at=now)
        self._session.add(record)
        self._session.flush()  # the unique (provider, id) constraint fires here for a concurrent retry
        return record

    def _is_duplicate(self, provider, message_id):
        return self._session.execute(select(InboundMessage.inbound_id).where(
            InboundMessage.provider == provider, InboundMessage.provider_message_id == message_id)).first() is not None

    def _record_failure(self, provider, message_id, channel, phone, intent, now, error):
        """The action was refused (e.g. too late to cancel): keep the message once and tell the patient why."""
        outcome = "too_late" if isinstance(error, PolicyViolationException) else "refused"
        try:
            with self._database.transaction():
                self._record(provider, message_id, channel, phone, intent, now).outcome = outcome
                user, patient = self._mark_verified(phone, now)
                self._answer(channel, phone, outcome if outcome == "too_late" else "offer_failed",
                             {"reason": error.message}, user, patient)
        except ConflictException:
            return "duplicate"
        return outcome

    def _mark_verified(self, phone, now):
        user = self._session.execute(select(User).where(User.phone_e164 == phone)).scalar_one_or_none()
        patient = None
        if user is not None:
            if user.phone_verified_at is None:
                user.phone_verified_at = now  # the number wrote to us: it belongs to this account holder
            patient = self._session.execute(select(Patient).where(Patient.user_id == user.user_id)).scalar_one_or_none()
        return user, patient

    def _prompt(self, phone, prompt_id, now):
        since = now - timedelta(hours=self._config.get("PROMPT_TTL_HOURS", 72))
        statement = select(MessagePrompt).where(MessagePrompt.phone_e164 == phone, MessagePrompt.sent_at >= since)
        if prompt_id is not None:
            statement = statement.where(MessagePrompt.prompt_id == prompt_id)  # a button: exactly that question
        return self._session.execute(statement.order_by(MessagePrompt.prompt_id.desc()).limit(1)).scalar_one_or_none()

    def _apply(self, prompt, intent, patient, now):
        if prompt is None or intent == ReplyIntent.OTHER:
            return ("help" if prompt is not None or patient is not None else "no_prompt"), {}
        if prompt.kind == PromptKind.REMINDER:
            return self._reminder(prompt, intent, now)
        return self._offer(prompt, intent, now)

    def _context(self, appointment_or_slot):
        slot = appointment_or_slot.slot if isinstance(appointment_or_slot, Appointment) else appointment_or_slot
        zone = slot.doctor.clinic.timezone
        local = to_local(slot.starts_at, zone)
        base = self._config.get("PUBLIC_BASE_URL", "").rstrip("/")
        return {"doctor": slot.doctor.full_name, "date": f"{local:%Y-%m-%d}", "time": f"{local:%H:%M}",
                "link": f"{base}/appointments"}

    def _reminder(self, prompt, intent, now):
        from .audit_service import AuditService
        from .booking_service import BookingService

        appointment = self._session.get(Appointment, prompt.appointment_id)
        if appointment is None or appointment.status != AppointmentStatus.BOOKED or appointment.slot.starts_at <= now:
            return "not_booked", {}
        context = self._context(appointment)
        actor = Actor.of(appointment.patient.user_id, Role.PATIENT, appointment.slot.doctor.clinic_id)
        if intent == ReplyIntent.CONFIRM:
            appointment.confirm(prompt.channel.value, now)
            AuditService(self._database).record(actor.user_id, "APPOINTMENT_CONFIRMED", "appointment",
                                                appointment.appointment_id)
            return "confirmed", context
        BookingService(self._database, self._config).cancel(actor, appointment.appointment_id, CANCEL_REASON, now)
        return "cancelled", context

    def _offer(self, prompt, intent, now):
        from .booking_service import BookingService
        from .waitlist_service import WaitlistService

        entry = self._session.get(WaitlistEntry, prompt.waitlist_entry_id)
        if entry is None or entry.status != WaitlistStatus.OFFERED or not entry.offer_is_live(now) \
                or entry.offered_slot_id is None:
            return "offer_expired", {}
        actor = Actor.of(entry.patient.user_id, Role.PATIENT, entry.doctor.clinic_id)
        if intent == ReplyIntent.CANCEL:
            WaitlistService(self._database, self._config).leave(actor, entry.patient, entry.entry_id, now)
            return "offer_declined", {}
        slot = entry.offered_slot
        context = self._context(slot)
        BookingService(self._database, self._config).book_as(entry.patient, actor.user_id, slot.slot_id, now,
                                                             dependent_id=entry.dependent_id,
                                                             channel=BookingChannel.WHATSAPP)
        return "offer_booked", context

    def _answer(self, channel, phone, outcome, context, user, patient):
        """Queues the free-text answer (only to numbers we know: never to strangers)."""
        if user is None and patient is None:
            return None
        language = (user.preferred_language if user else None) or "en"
        texts = REPLIES.get(outcome) or REPLIES["help"]
        body = (texts.get(language) or texts["en"]).format_map(_Blank(context))
        message = OutboundMessage(channel=channel, to_phone=phone, kind=f"REPLY_{outcome.upper()}"[:30], body=body,
                                  status=DeliveryStatus.PENDING, attempts=0)
        self._session.add(message)
        return message

    # ---------- outbound queue (worker) ----------
    def dispatch_outbound(self, now=None, limit=50):
        now = now or utcnow()
        result = {"sent": 0, "retry": 0, "failed": 0}
        with self._database.transaction():
            statement = (select(OutboundMessage)
                         .where(OutboundMessage.status == DeliveryStatus.PENDING,
                                (OutboundMessage.next_attempt_at.is_(None)) | (OutboundMessage.next_attempt_at <= now))
                         .order_by(OutboundMessage.outbound_id).limit(limit))
            if not self._database.is_sqlite:
                statement = statement.with_for_update(skip_locked=True)
            for message in self._session.execute(statement).scalars().all():
                sender = self._senders.get(message.channel)
                if sender is None:
                    message.status, message.last_error = DeliveryStatus.FAILED, "channel_not_configured"
                    result["failed"] += 1
                    continue
                try:
                    message.provider_message_id = str(sender.send(OutgoingMessage(message.channel, message.to_phone,
                                                                                  message.body)))[:120]
                except DeliveryError as error:
                    message.attempts = (message.attempts or 0) + 1
                    message.last_error = error.reason
                    if message.attempts >= OutboundMessage.MAX_ATTEMPTS:
                        message.status = DeliveryStatus.FAILED
                        result["failed"] += 1
                    else:
                        delay = RETRY_MINUTES[min(message.attempts - 1, len(RETRY_MINUTES) - 1)]
                        message.next_attempt_at = now + timedelta(minutes=delay)
                        result["retry"] += 1
                    continue
                message.status, message.sent_at = DeliveryStatus.SENT, now
                message.attempts = (message.attempts or 0) + 1
                result["sent"] += 1
        return result


class _Blank(dict):
    def __missing__(self, key):
        return ""


def no_show_metrics(database, clinic_id, now=None, days=30):
    """What two-way messaging did for the clinic over the last `days` days."""
    now = now or utcnow()
    since = now - timedelta(days=days)
    session = database.session
    in_clinic = (select(Appointment.appointment_id)
                 .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
                 .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
                 .where(Doctor.clinic_id == clinic_id))
    reminders = session.execute(select(func.count(func.distinct(Notification.appointment_id))).where(
        Notification.type == NotificationType.REMINDER, Notification.status == DeliveryStatus.SENT,
        Notification.sent_at >= since, Notification.appointment_id.in_(in_clinic))).scalar() or 0
    confirmed = session.execute(select(func.count()).select_from(Appointment).where(
        Appointment.confirmed_at >= since, Appointment.appointment_id.in_(in_clinic))).scalar() or 0
    cancelled = session.execute(select(func.count()).select_from(Appointment).where(
        Appointment.cancel_reason == CANCEL_REASON, Appointment.cancelled_at >= since,
        Appointment.appointment_id.in_(in_clinic))).scalar() or 0
    rebooked = session.execute(select(func.count()).select_from(Appointment).where(
        Appointment.booking_channel == BookingChannel.WHATSAPP, Appointment.created_at >= since,
        Appointment.appointment_id.in_(in_clinic))).scalar() or 0
    past = session.execute(
        select(Appointment.status, Appointment.confirmed_at)
        .join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
        .join(Doctor, AvailabilitySlot.doctor_id == Doctor.doctor_id)
        .where(Doctor.clinic_id == clinic_id, AvailabilitySlot.starts_at >= since, AvailabilitySlot.starts_at < now,
               Appointment.status.in_([AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW]))).all()

    def rate(rows):
        if not rows:
            return None
        return round(100 * sum(1 for status, _ in rows if status == AppointmentStatus.NO_SHOW) / len(rows), 1)

    confirmed_rows = [row for row in past if row[1] is not None]
    unconfirmed_rows = [row for row in past if row[1] is None]
    return {"days": days, "reminders_sent": reminders, "confirmed": confirmed, "cancelled_by_reply": cancelled,
            "offers_taken_by_reply": rebooked,
            "confirm_rate": round(100 * confirmed / reminders, 1) if reminders else None,
            "no_show_rate_confirmed": rate(confirmed_rows), "no_show_rate_unconfirmed": rate(unconfirmed_rows),
            "visits_confirmed": len(confirmed_rows), "visits_unconfirmed": len(unconfirmed_rows)}
