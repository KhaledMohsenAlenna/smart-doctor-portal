"""WaitlistService: patients wait for an earlier time with a doctor.

When a booked slot is freed (a cancellation, a reschedule, a doctor reopening a closed slot), the first waiting entry
for that doctor whose person has no other appointment at that time gets a time-limited offer
(WAITLIST_OFFER_MINUTES, default 30). While the offer is live nobody else can book the slot; when it lapses the
worker offers the slot to the next entry. Offers are sent by the worker through the configured channels
(e-mail, SMS, WhatsApp) with retries.
"""
import logging
from datetime import timedelta

from sqlalchemy import select

from ..adapters.notify import DeliveryError, OutgoingMessage
from ..daos.base_dao import BaseDAO
from ..models import (Appointment, AppointmentStatus, Channel, Dependent, PromptKind, SlotStatus, User,
                      WaitlistEntry, WaitlistStatus, utcnow)
from ..models.base import to_local
from ..models.exceptions import ConflictException, NotFoundException, SlotUnavailableException
from . import notification_templates
from .audit_service import AuditService
from .messaging import build_phone_message, open_prompt, prompt_buttons
from .notification_service import address_for, configured_channels

logger = logging.getLogger(__name__)

MAX_ACTIVE_ENTRIES = 3
MIN_LEAD = timedelta(hours=1)  # a slot starting sooner is not worth offering
MAX_NOTIFY_ATTEMPTS = 4


def _overlaps(first, second):
    return first.starts_at < second.ends_at and second.starts_at < first.ends_at


class WaitlistService:
    def __init__(self, database, config=None, senders=None):
        self._database = database
        self._config = config or {}
        self._senders = senders or {}
        self._audit = AuditService(database)

    @property
    def _session(self):
        return self._database.session

    def _offer_minutes(self):
        return int(self._config.get("WAITLIST_OFFER_MINUTES", 30))

    # ---------- the patient's side ----------
    def entries_for(self, patient, now=None):
        now = now or utcnow()
        rows = self._session.execute(
            select(WaitlistEntry).where(WaitlistEntry.patient_id == patient.patient_id,
                                        WaitlistEntry.status.in_([WaitlistStatus.WAITING, WaitlistStatus.OFFERED]))
            .order_by(WaitlistEntry.entry_id)).unique().scalars().all()
        return [self.view(entry, now) for entry in rows]

    def view(self, entry, now):
        zone = entry.doctor.clinic.timezone
        offer = None
        if entry.offer_is_live(now) and entry.offered_slot is not None:
            local = to_local(entry.offered_slot.starts_at, zone)
            until = to_local(entry.offer_expires_at, zone)
            offer = {"slot_id": entry.offered_slot_id, "label": local.strftime("%a %d %b %Y, %H:%M"),
                     "hold_until": until.strftime("%H:%M")}
        return {"entry_id": entry.entry_id, "doctor": entry.doctor.full_name, "doctor_id": entry.doctor_id,
                "for": entry.dependent.full_name if entry.dependent else None, "status": entry.status.value,
                "offer": offer}

    def _check_dependent(self, patient, dependent_id):
        if dependent_id in (None, "", 0, "0"):
            return None
        try:
            dependent = self._session.get(Dependent, int(dependent_id))
        except (TypeError, ValueError):
            dependent = None
        if dependent is None or not dependent.is_active or dependent.guardian_patient_id != patient.patient_id:
            raise NotFoundException("Family member not found.")
        return dependent

    def join(self, actor, patient, doctor_id, dependent_id=None, now=None):
        from ..daos.doctor_dao import DoctorDAO

        now = now or utcnow()
        try:
            doctor = DoctorDAO(self._database).find_by_id(int(doctor_id))
        except (TypeError, ValueError):
            doctor = None
        if doctor is None or not doctor.is_discoverable():
            raise NotFoundException("Doctor not found.")
        with self._database.transaction():
            from ..daos.patient_dao import PatientDAO

            PatientDAO(self._database).find_by_id_for_update(patient.patient_id)  # one join at a time per patient
            dependent = self._check_dependent(patient, dependent_id)
            active = self._session.execute(
                select(WaitlistEntry).where(WaitlistEntry.patient_id == patient.patient_id,
                                            WaitlistEntry.status.in_([WaitlistStatus.WAITING,
                                                                      WaitlistStatus.OFFERED]))).scalars().all()
            person = dependent.dependent_id if dependent else None
            if any(entry.doctor_id == doctor.doctor_id and entry.dependent_id == person for entry in active):
                raise ConflictException("You are already on this doctor's waitlist.")
            if len(active) >= MAX_ACTIVE_ENTRIES:
                raise ConflictException(f"You can wait for at most {MAX_ACTIVE_ENTRIES} doctors at a time.")
            entry = WaitlistEntry(patient_id=patient.patient_id, doctor_id=doctor.doctor_id, dependent_id=person,
                                  status=WaitlistStatus.WAITING, created_at=now)
            self._session.add(entry)
            self._session.flush()
            self._audit.record(actor.user_id, "WAITLIST_JOINED", "waitlist_entry", entry.entry_id)
        return entry

    def leave(self, actor, patient, entry_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            entry = BaseDAO(self._database, WaitlistEntry).find_by_id_for_update(entry_id)  # FOR UPDATE OF the entry
            if entry is None or entry.patient_id != patient.patient_id:
                raise NotFoundException("Waitlist entry not found.")
            if not entry.is_active():
                raise ConflictException("This waitlist entry is already closed.")
            slot = entry.offered_slot if entry.status == WaitlistStatus.OFFERED else None
            entry.cancel()
            self._audit.record(actor.user_id, "WAITLIST_LEFT", "waitlist_entry", entry.entry_id)
            if slot is not None:  # declining an offer passes the slot on
                self._session.flush()
                self.offer_slot(slot, now, actor.user_id)
        return entry

    # ---------- booking hooks (inside the booking transaction) ----------
    def live_offer_for_slot(self, slot_id, now):
        entry = self._session.execute(
            select(WaitlistEntry).where(WaitlistEntry.offered_slot_id == slot_id,
                                        WaitlistEntry.status == WaitlistStatus.OFFERED)).scalars().first()
        return entry if entry is not None and entry.offer_is_live(now) else None

    def check_slot_free_for(self, slot_id, patient_id, now):
        """A slot under a live offer can be booked only by the patient it is held for."""
        entry = self.live_offer_for_slot(slot_id, now)
        if entry is not None and entry.patient_id != patient_id:
            raise SlotUnavailableException()

    def held_slot_ids(self, slot_ids, now):
        if not slot_ids:
            return set()
        rows = self._session.execute(
            select(WaitlistEntry.offered_slot_id).where(WaitlistEntry.offered_slot_id.in_(list(slot_ids)),
                                                        WaitlistEntry.status == WaitlistStatus.OFFERED,
                                                        WaitlistEntry.offer_expires_at > now)).scalars().all()
        return set(rows)

    def on_booked(self, patient_id, dependent_id, slot, now, by_user_id=None):
        """The person got a time with this doctor: their offer (if any) is taken and their wait is over."""
        rows = self._session.execute(
            select(WaitlistEntry).where(WaitlistEntry.patient_id == patient_id,
                                        WaitlistEntry.doctor_id == slot.doctor_id,
                                        WaitlistEntry.status.in_([WaitlistStatus.WAITING,
                                                                  WaitlistStatus.OFFERED]))).scalars().all()
        for entry in rows:
            if entry.dependent_id == dependent_id:
                if entry.status == WaitlistStatus.OFFERED and entry.offered_slot_id != slot.slot_id:
                    other = entry.offered_slot
                    entry.mark_booked()
                    self._session.flush()
                    if other is not None:
                        self.offer_slot(other, now, by_user_id)  # the held slot is passed on
                else:
                    entry.mark_booked()

    def offer_slot(self, slot, now=None, by_user_id=None):
        """Offers a freshly freed OPEN slot to the first suitable waiting entry. Returns the entry or None.
        by_user_id: the user whose action freed the slot (audited); None when the worker passes a lapsed offer on."""
        now = now or utcnow()
        if slot is None or slot.status != SlotStatus.OPEN or slot.starts_at <= now + MIN_LEAD:
            return None
        if self.live_offer_for_slot(slot.slot_id, now) is not None:
            return None
        waiting = self._session.execute(
            select(WaitlistEntry).where(WaitlistEntry.doctor_id == slot.doctor_id,
                                        WaitlistEntry.status == WaitlistStatus.WAITING)
            .order_by(WaitlistEntry.entry_id)).unique().scalars().all()
        for entry in waiting:
            if self._person_busy(entry, slot, now):
                continue
            entry.offer(slot.slot_id, now + timedelta(minutes=self._offer_minutes()))
            entry.offered_slot = slot  # keep the loaded relationship in step with the new foreign key
            self._session.flush()
            if by_user_id is not None:
                self._audit.record(by_user_id, "WAITLIST_OFFERED", "waitlist_entry", entry.entry_id)
            logger.info("waitlist_offered entry=%s slot=%s", entry.entry_id, slot.slot_id)
            return entry
        return None

    def _person_busy(self, entry, slot, now):
        booked = self._session.execute(
            select(Appointment).where(Appointment.patient_id == entry.patient_id,
                                      Appointment.status == AppointmentStatus.BOOKED)).unique().scalars().all()
        return any(item.dependent_id == entry.dependent_id and item.slot.starts_at > now and _overlaps(item.slot, slot)
                   for item in booked)

    # ---------- worker ----------
    def expire_offers(self, now=None):
        """Lapsed offers close; their slots go to the next waiting entry. Returns the number expired."""
        now = now or utcnow()
        expired = 0
        with self._database.transaction():
            statement = select(WaitlistEntry).where(WaitlistEntry.status == WaitlistStatus.OFFERED,
                                                    WaitlistEntry.offer_expires_at <= now)
            if not self._database.is_sqlite:
                statement = statement.with_for_update(skip_locked=True, of=WaitlistEntry)
            for entry in self._session.execute(statement).unique().scalars().all():
                slot = entry.offered_slot
                entry.expire()
                expired += 1
                self._session.flush()
                self.offer_slot(slot, now)
        return expired

    def _message(self, entry, channel, now=None):
        """(OutgoingMessage, prompt) for one channel, or (None, None) when it cannot be sent there."""
        now = now or utcnow()
        user = self._session.get(User, entry.patient.user_id)
        address = address_for(channel, user, entry.patient)
        if not address or entry.offered_slot is None:
            return None, None
        doctor = entry.doctor
        zone = doctor.clinic.timezone
        local = to_local(entry.offered_slot.starts_at, zone)
        until = to_local(entry.offer_expires_at, zone)
        base = self._config.get("PUBLIC_BASE_URL", "").rstrip("/")
        language = (user.preferred_language if user else None) or "en"
        context = {"doctor": doctor.full_name, "clinic": doctor.clinic.name, "date": f"{local:%Y-%m-%d}",
                   "time": f"{local:%H:%M}", "timezone": zone, "hold_until": f"{until:%H:%M}",
                   "link": f"{base}/book/{entry.offered_slot_id}", "name": entry.patient.full_name}
        if channel == Channel.EMAIL:
            subject, body = notification_templates.render("WAITLIST_OFFER", language, **context)
            return OutgoingMessage(channel, address, body, subject), None
        prompt = open_prompt(self._session, address, channel, PromptKind.WAITLIST_OFFER, now, entry_id=entry.entry_id)
        body = notification_templates.short_text("WAITLIST_OFFER", language, reply_hint=True,
                                                 hint_first=channel == Channel.SMS, **context)
        params = (entry.patient.full_name, doctor.full_name, context["date"], context["time"], context["hold_until"])
        message, reason = build_phone_message(self._config, self._session, channel, address, body, "WAITLIST_OFFER",
                                              language, params, prompt_buttons(prompt), now=now)
        if message is None:
            self._session.delete(prompt)
            logger.info("waitlist_offer_skipped entry=%s channel=%s reason=%s", entry.entry_id, channel.value, reason)
            return None, None
        return message, prompt

    def dispatch_offers(self, now=None):
        """Sends each live, not yet notified offer on every configured channel. Returns {"sent", "failed"}."""
        now = now or utcnow()
        result = {"sent": 0, "failed": 0}
        with self._database.transaction():
            statement = select(WaitlistEntry).where(WaitlistEntry.status == WaitlistStatus.OFFERED,
                                                    WaitlistEntry.offer_notified_at.is_(None),
                                                    WaitlistEntry.offer_expires_at > now,
                                                    WaitlistEntry.notify_attempts < MAX_NOTIFY_ATTEMPTS)
            if not self._database.is_sqlite:
                statement = statement.with_for_update(skip_locked=True, of=WaitlistEntry)
            for entry in self._session.execute(statement).unique().scalars().all():
                delivered = False
                for channel in configured_channels(self._config):
                    sender = self._senders.get(channel)
                    if sender is None:
                        continue
                    message, prompt = self._message(entry, channel, now)
                    if message is None:
                        continue
                    try:
                        provider_id = sender.send(message)
                        delivered = True
                        if prompt is not None:
                            prompt.provider_message_id = str(provider_id or "")[:120] or None
                    except DeliveryError as error:
                        if prompt is not None:
                            self._session.delete(prompt)
                        logger.warning("waitlist_offer_delivery_failed entry=%s channel=%s reason=%s",
                                       entry.entry_id, channel.value, error.reason)
                entry.notify_attempts = (entry.notify_attempts or 0) + 1
                if delivered:
                    entry.offer_notified_at = now
                    result["sent"] += 1
                else:
                    result["failed"] += 1
        return result
