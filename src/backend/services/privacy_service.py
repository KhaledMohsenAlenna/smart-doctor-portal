"""PrivacyService: Egypt's Personal Data Protection Law (PDPL, Law 151 of 2020) readiness.

Consent   append-only rows in `consents`; the newest row per (user, purpose) is the current decision. A patient must
          have acknowledged the current privacy notice (PRIVACY_NOTICE) and explicitly consented to processing of
          health data (HEALTH_DATA, "sensitive data" under the law) before using the portal. EXTERNAL_AI is optional.
          A new PRIVACY_NOTICE_VERSION asks every patient again.
External  a third-party AI call (LLM answer, speech-to-text, text-to-speech) is allowed only when the deployment allows
AI        it (EXTERNAL_AI_ENABLED), the clinic allows it (clinics.external_ai_enabled) and, for a patient, the patient
          opted in. Otherwise the assistant answers from the approved documents only (extractive) and voice is off.
Export    the patient's own data as JSON (profile, family, appointments, notifications, chats, waitlist, consents,
          their own audit trail). Audited (DATA_EXPORTED).
Erasure   the account is de-identified in place: name, phone, e-mail and family members are wiped, chats deleted,
          future appointments cancelled (slots released to the waitlist), sessions revoked, the login made unusable.
          De-identified appointment rows stay for the clinic's records and statistics. Audited (ACCOUNT_ERASED).
"""
import logging
import secrets
from datetime import datetime

from flask import has_request_context, request
from sqlalchemy import delete, select

from ..daos.base_dao import BaseDAO
from ..daos.clinic_dao import ClinicDAO
from ..daos.patient_dao import PatientDAO
from ..daos.slot_dao import SlotDAO
from ..daos.user_dao import UserDAO
from ..models import (AccountStatus, Appointment, AppointmentStatus, AuditEvent, AuthToken, ChatMessage, ChatSession,
                      Consent, ConsentMethod, ConsentPurpose, DeliveryStatus, Dependent, HandoffRequest, Notification,
                      Role, WaitlistEntry, utcnow)
from ..models.exceptions import ForbiddenException, NotFoundException, ValidationException
from .account_service import SessionService
from .audit_service import AuditService

logger = logging.getLogger(__name__)

# Bump when the text of the notice changes in a material way: every patient is asked to accept it again.
PRIVACY_NOTICE_VERSION = "2026-12"
REQUIRED_PURPOSES = (ConsentPurpose.PRIVACY_NOTICE, ConsentPurpose.HEALTH_DATA)
ERASED_DOMAIN = "erased.invalid"
TRUE_VALUES = {"1", "true", "yes", "on"}


def truthy(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in TRUE_VALUES


def notice_version(config):
    return (config or {}).get("PRIVACY_NOTICE_VERSION") or PRIVACY_NOTICE_VERSION


def _client():
    if not has_request_context():
        return None, None
    return (request.remote_addr or "")[:45] or None, (request.headers.get("User-Agent") or "")[:200] or None


def _iso(value):
    return value.isoformat(timespec="seconds") if isinstance(value, datetime) else value


class PrivacyService:
    def __init__(self, database, config):
        self._database = database
        self._config = config or {}
        self._users = UserDAO(database)
        self._patients = PatientDAO(database)
        self._clinics = ClinicDAO(database)
        self._consents = BaseDAO(database, Consent)
        self._audit = AuditService(database)

    @property
    def _session(self):
        return self._database.session

    @property
    def version(self):
        return notice_version(self._config)

    # ---------- consent ----------
    def record(self, user_id, purpose, granted, method=ConsentMethod.WEB, recorded_by=None):
        """Appends one decision (inside the caller's transaction). IP and browser come from the request, if any."""
        ip_address, user_agent = _client()
        return self._consents.save(Consent(user_id=user_id, purpose=purpose, version=self.version,
                                           granted=bool(granted), method=method, recorded_by=recorded_by,
                                           ip_address=ip_address, user_agent=user_agent, created_at=utcnow()))

    def current(self, user_id):
        """{purpose: newest Consent row} for one user."""
        rows = self._session.execute(select(Consent).where(Consent.user_id == user_id)
                                     .order_by(Consent.consent_id)).scalars().all()
        latest = {}
        for row in rows:
            latest[row.purpose] = row
        return latest

    def has_required(self, user_id):
        latest = self.current(user_id)
        return all(latest.get(purpose) is not None and latest[purpose].granted and
                   latest[purpose].version == self.version for purpose in REQUIRED_PURPOSES)

    def ai_opt_in(self, user_id):
        row = self.current(user_id).get(ConsentPurpose.EXTERNAL_AI)
        return bool(row and row.granted)

    def check_registration(self, data):
        """The two required boxes of the registration form (or JSON body). Raises before anything is written."""
        if not truthy(data.get("accept_privacy")):
            raise ValidationException("Please read and accept the privacy notice to create an account.")
        if not truthy(data.get("accept_health_data")):
            raise ValidationException("We need your explicit consent to process health information (such as your "
                                      "appointments) to create an account.")

    def record_registration(self, user_id, data, method=ConsentMethod.WEB, recorded_by=None):
        """Stores the registration decisions; call check_registration first. Inside the caller's transaction."""
        self.record(user_id, ConsentPurpose.PRIVACY_NOTICE, True, method, recorded_by)
        self.record(user_id, ConsentPurpose.HEALTH_DATA, True, method, recorded_by)
        if "accept_external_ai" in data or method == ConsentMethod.WEB:
            self.record(user_id, ConsentPurpose.EXTERNAL_AI, truthy(data.get("accept_external_ai")), method,
                        recorded_by)

    def accept_notice(self, actor, external_ai):
        """The consent page: a signed-in patient accepts the current notice (and chooses about external AI)."""
        self._require_patient(actor)
        with self._database.transaction():
            self.record(actor.user_id, ConsentPurpose.PRIVACY_NOTICE, True)
            self.record(actor.user_id, ConsentPurpose.HEALTH_DATA, True)
            self.record(actor.user_id, ConsentPurpose.EXTERNAL_AI, bool(external_ai))
            self._audit.record(actor.user_id, "CONSENT_RECORDED", "user", actor.user_id)

    def set_ai_opt_in(self, actor, granted):
        self._require_patient(actor)
        with self._database.transaction():
            self.record(actor.user_id, ConsentPurpose.EXTERNAL_AI, bool(granted))
            self._audit.record(actor.user_id, "CONSENT_AI_GRANTED" if granted else "CONSENT_AI_WITHDRAWN", "user",
                               actor.user_id)

    def consent_history(self, user_id):
        rows = self._session.execute(select(Consent).where(Consent.user_id == user_id)
                                     .order_by(Consent.consent_id.desc())).scalars().all()
        return [self._consent_view(row) for row in rows]

    def _consent_view(self, row):
        return {"purpose": row.purpose.value, "granted": row.granted, "version": row.version,
                "method": row.method.value, "recorded_at": _iso(row.created_at),
                "recorded_at_label": row.created_at.strftime("%Y-%m-%d %H:%M UTC") if row.created_at else ""}

    # ---------- external AI kill switch ----------
    def deployment_allows_external_ai(self):
        value = self._config.get("EXTERNAL_AI_ENABLED", True)
        return truthy(value) if not isinstance(value, bool) else value

    def clinic_allows_external_ai(self, clinic_id):
        clinic = self._clinics.find_by_id(clinic_id or self._config.get("DEFAULT_CLINIC_ID", 1))
        return clinic is None or bool(clinic.external_ai_enabled)

    def external_ai_allowed(self, clinic_id, user_id=None, role=None):
        """May a third-party AI provider see this request? user_id/role: a patient also needs their own opt-in."""
        if not self.deployment_allows_external_ai() or not self.clinic_allows_external_ai(clinic_id):
            return False
        if role == Role.PATIENT and user_id is not None:
            return self.ai_opt_in(user_id)
        return True

    def external_ai_allowed_for(self, actor):
        if actor is None:
            return False
        clinic_id = actor.clinic_id or self._config.get("DEFAULT_CLINIC_ID", 1)
        return self.external_ai_allowed(clinic_id, actor.user_id, actor.role)

    def set_clinic_external_ai(self, actor, clinic_id, enabled):
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only a clinic administrator can change this setting.")
        with self._database.transaction():
            clinic = self._clinics.find_by_id(clinic_id)
            if clinic is None:
                raise NotFoundException("Clinic not found.")
            clinic.external_ai_enabled = bool(enabled)
            self._audit.record(actor.user_id, "EXTERNAL_AI_ENABLED" if enabled else "EXTERNAL_AI_DISABLED", "clinic",
                               clinic.clinic_id)
        return clinic

    # ---------- data subject rights ----------
    @staticmethod
    def _require_patient(actor):
        if actor is None or actor.role != Role.PATIENT:
            raise ForbiddenException("This page is for patients.")

    def _patient_of_user(self, user_id):
        patient = self._patients.find_by_user_id(user_id)
        if patient is None:
            raise NotFoundException("Patient profile not found.")
        return patient

    def check_password(self, user_id, secret):
        """Re-checks identity before export / deletion: the password, or for an account without one (made at the
        desk or by code) a REAUTH code sent to its mobile."""
        user = self._users.find_by_id(user_id)
        if user is not None and not user.has_usable_password and user.phone_e164:
            from ..models import OtpPurpose
            from .otp_service import OtpService

            OtpService(self._database, self._config).verify(user.phone_e164, OtpPurpose.REAUTH, secret)
            return user
        if user is None or not secret or not user.verify_password(secret):
            raise ValidationException("The password is not correct.")
        return user

    def uses_code(self, user_id):
        user = self._users.find_by_id(user_id)
        return user is not None and not user.has_usable_password and bool(user.phone_e164)

    def export(self, actor, now=None):
        """Everything the portal stores about the signed-in patient, as a JSON-ready dict. Audited."""
        self._require_patient(actor)
        now = now or utcnow()
        with self._database.transaction():
            data = self.export_user(actor.user_id, now)
            self._audit.record(actor.user_id, "DATA_EXPORTED", "user", actor.user_id)
        return data

    def export_user(self, user_id, now):
        user = self._users.find_by_id(user_id)
        patient = self._patient_of_user(user_id)
        session = self._session
        dependents = session.execute(select(Dependent).where(Dependent.guardian_patient_id == patient.patient_id)
                                     .order_by(Dependent.dependent_id)).scalars().all()
        appointments = session.execute(select(Appointment).where(Appointment.patient_id == patient.patient_id)
                                       .order_by(Appointment.appointment_id)).unique().scalars().all()
        notifications = session.execute(select(Notification).where(Notification.recipient_user_id == user_id)
                                        .order_by(Notification.notification_id)).scalars().all()
        chats = session.execute(select(ChatSession).where(ChatSession.user_id == user_id)
                                .order_by(ChatSession.session_id)).scalars().all()
        waitlist = session.execute(select(WaitlistEntry).where(WaitlistEntry.patient_id == patient.patient_id)
                                   .order_by(WaitlistEntry.entry_id)).unique().scalars().all()
        events = session.execute(select(AuditEvent).where(AuditEvent.actor_user_id == user_id)
                                 .order_by(AuditEvent.event_id.desc()).limit(500)).scalars().all()
        return {
            "generated_at": _iso(now),
            "notice_version": self.version,
            "account": {"user_id": user.user_id, "email": user.email, "mobile": user.phone_e164,
                        "role": user.role.value, "preferred_language": user.preferred_language,
                        "email_verified_at": _iso(user.email_verified_at),
                        "mobile_verified_at": _iso(user.phone_verified_at)},
            "profile": {"patient_id": patient.patient_id, "full_name": patient.full_name, "phone": patient.phone,
                        "date_of_birth": _iso(patient.date_of_birth) if patient.date_of_birth else None},
            "family_members": [{"dependent_id": item.dependent_id, "full_name": item.full_name,
                                "relationship": item.relationship.value,
                                "date_of_birth": item.date_of_birth.isoformat() if item.date_of_birth else None,
                                "active": item.is_active} for item in dependents],
            "appointments": [{"appointment_id": item.appointment_id, "status": item.status.value,
                              "starts_at": _iso(item.slot.starts_at) if item.slot else None,
                              "doctor": item.slot.doctor.full_name if item.slot and item.slot.doctor else None,
                              "for": item.visitor_name, "booking_channel": item.booking_channel.value,
                              "created_at": _iso(item.created_at), "cancelled_at": _iso(item.cancelled_at),
                              "confirmed_at": _iso(item.confirmed_at),
                              "cancel_reason": item.cancel_reason} for item in appointments],
            "notifications": [{"type": item.type.value, "channel": item.channel.value, "status": item.status.value,
                               "created_at": _iso(item.created_at), "sent_at": _iso(item.sent_at)}
                              for item in notifications],
            "assistant_chats": [{"session_id": chat.session_id, "status": chat.status.value, "messages": [
                {"sender": message.sender.value, "text": message.content, "at": _iso(message.created_at)}
                for message in session.execute(select(ChatMessage).where(ChatMessage.session_id == chat.session_id)
                                               .order_by(ChatMessage.message_id)).scalars().all()]}
                for chat in chats],
            "waitlist": [{"entry_id": item.entry_id, "doctor": item.doctor.full_name if item.doctor else None,
                          "status": item.status.value, "created_at": _iso(item.created_at)} for item in waitlist],
            "consents": self.consent_history(user_id),
            "activity_log": [{"action": event.action, "resource": event.resource_type, "at": _iso(event.created_at)}
                             for event in events],
        }

    def erasure_preview(self, actor, now=None):
        self._require_patient(actor)
        now = now or utcnow()
        patient = self._patient_of_user(actor.user_id)
        upcoming = [item for item in self._session.execute(
            select(Appointment).where(Appointment.patient_id == patient.patient_id,
                                      Appointment.status == AppointmentStatus.BOOKED)).unique().scalars().all()
                    if item.slot and item.slot.starts_at > now]
        warnings = ["This cannot be undone. You will be signed out and cannot sign in to this account again."]
        if upcoming:
            warnings.append(f"{len(upcoming)} upcoming appointment(s) will be cancelled and the times released.")
        return {"title": "Delete my account and personal data",
                "summary": ["Your name, phone, e-mail and family members are wiped; your assistant chats are deleted.",
                            "The clinic keeps de-identified visit records (date, doctor, status) for its medical and "
                            "financial records.",
                            "Your consent history is kept as proof, marked as withdrawn."],
                "warnings": warnings}

    def erase(self, actor, now=None, by_user_id=None):
        """De-identifies the patient account of actor (inside the caller's transaction when there is one)."""
        self._require_patient(actor)
        now = now or utcnow()
        with self._database.transaction():
            self._erase_user(actor.user_id, now, by_user_id or actor.user_id)

    # ---------- staff-assisted requests (patients registered at the desk may have no login) ----------
    def staff_patient(self, actor, patient_id):
        """A patient of the admin's clinic (has at least one appointment there). 404 otherwise: no browsing."""
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only a clinic administrator can handle privacy requests for a patient.")
        from ..daos.appointment_dao import AppointmentDAO

        try:
            patient = self._patients.find_by_id(int(patient_id))
        except (TypeError, ValueError):
            patient = None
        if patient is None or patient.patient_id not in AppointmentDAO(self._database).patient_ids_for_clinic(
                actor.clinic_id):
            raise NotFoundException("Patient not found in this clinic.")
        user = self._users.find_by_id(patient.user_id)
        if user is None or user.erased_at is not None:
            raise NotFoundException("Patient not found in this clinic.")
        return patient

    def export_for_staff(self, actor, patient_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            patient = self.staff_patient(actor, patient_id)
            data = self.export_user(patient.user_id, now)
            self._audit.record(actor.user_id, "DATA_EXPORTED_BY_STAFF", "patient", patient.patient_id)
        return data

    def erase_for_staff(self, actor, patient_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            patient = self.staff_patient(actor, patient_id)
            self._erase_user(patient.user_id, now, actor.user_id)

    def _erase_user(self, user_id, now, by_user_id):
        session = self._session
        user = self._users.find_by_id_for_update(user_id)
        if user is None or user.erased_at is not None:
            raise NotFoundException("Account not found.")
        patient = self._patient_of_user(user_id)
        self._cancel_future_appointments(patient, now, by_user_id)
        for entry in session.execute(select(WaitlistEntry).where(WaitlistEntry.patient_id == patient.patient_id))\
                .unique().scalars().all():
            if entry.is_active():
                entry.cancel()
        for dependent in session.execute(select(Dependent).where(Dependent.guardian_patient_id ==
                                                                 patient.patient_id)).scalars().all():
            dependent.full_name = "Deleted family member"
            dependent.date_of_birth = None
            dependent.is_active = False
        chat_ids = session.execute(select(ChatSession.session_id).where(ChatSession.user_id == user_id)).scalars().all()
        if chat_ids:
            session.execute(delete(HandoffRequest).where(HandoffRequest.session_id.in_(chat_ids)))
            session.execute(delete(ChatMessage).where(ChatMessage.session_id.in_(chat_ids)))
            session.execute(delete(ChatSession).where(ChatSession.session_id.in_(chat_ids)))
        for notification in session.execute(select(Notification).where(
                Notification.recipient_user_id == user_id,
                Notification.status == DeliveryStatus.PENDING)).scalars().all():
            notification.mark_failed()
            notification.last_error = "recipient_erased"
        for token in session.execute(select(AuthToken).where(AuthToken.user_id == user_id,
                                                             AuthToken.used_at.is_(None))).scalars().all():
            token.used_at = now
        for purpose in ConsentPurpose:
            self.record(user_id, purpose, False, recorded_by=None if by_user_id == user_id else by_user_id)
        phones = {phone for phone in (user.phone_e164, patient.phone) if phone}
        if phones:  # two-way messaging traces of this number
            from ..models import InboundMessage, MessagePrompt, OtpCode, OutboundMessage

            session.execute(delete(InboundMessage).where(InboundMessage.from_phone.in_(phones)))
            session.execute(delete(MessagePrompt).where(MessagePrompt.phone_e164.in_(phones)))
            session.execute(delete(OutboundMessage).where(OutboundMessage.to_phone.in_(phones)))
            session.execute(delete(OtpCode).where(OtpCode.phone_e164.in_(phones)))
        user.phone_e164 = None
        user.phone_verified_at = None
        patient.full_name = f"Deleted patient #{patient.patient_id}"
        patient.phone = None
        patient.date_of_birth = None
        user.email = f"erased-{user.user_id}-{secrets.token_hex(4)}@{ERASED_DOMAIN}"
        user.password_hash = "!" + secrets.token_hex(16)
        user.email_verified_at = None
        user.status = AccountStatus.DISABLED
        user.erased_at = now
        session.flush()
        SessionService(self._database, self._config).revoke_all(user_id, now)
        self._audit.record(by_user_id, "ACCOUNT_ERASED", "user", user_id)
        logger.info("account_erased user=%s by=%s", user_id, by_user_id)

    def _cancel_future_appointments(self, patient, now, by_user_id):
        from .schedule_conflict_service import ScheduleConflictService
        from .waitlist_service import WaitlistService

        upcoming = [item for item in self._session.execute(
            select(Appointment).where(Appointment.patient_id == patient.patient_id,
                                      Appointment.status == AppointmentStatus.BOOKED)).unique().scalars().all()
                    if item.slot and item.slot.starts_at > now]
        if not upcoming:
            return
        SlotDAO(self._database).lock_for_update([item.slot_id for item in upcoming])
        conflicts = ScheduleConflictService(self._database, self._config)
        waitlist = WaitlistService(self._database, self._config)
        for appointment in upcoming:
            appointment.cancel("PATIENT", "ACCOUNT_ERASED", now)
            appointment.slot.release()
            if conflicts.on_released(appointment, "PATIENT_CANCELLED", by_user_id, now):
                appointment.slot.block()
            else:
                self._session.flush()
                waitlist.offer_slot(appointment.slot, now, by_user_id)
            self._audit.record(by_user_id, "APPOINTMENT_CANCELLED", "appointment", appointment.appointment_id)


    def search_patients(self, actor, query):
        """Admin privacy desk: the clinic's own patients by phone, e-mail or part of the name."""
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only a clinic administrator can handle privacy requests for a patient.")
        from sqlalchemy import or_

        from ..daos.appointment_dao import AppointmentDAO
        from ..models import Patient, User

        query = (query or "").strip()[:80]
        known = AppointmentDAO(self._database).patient_ids_for_clinic(actor.clinic_id)
        if len(query) < 3 or not known:
            return []
        digits = "".join(ch for ch in query if ch.isdigit() or ch == "+")
        like = f"%{query.lower()}%"
        conditions = [Patient.full_name.ilike(like), User.email == User.normalize_email(query)]
        if len(digits) >= 4:
            conditions.append(Patient.phone.like(f"%{digits.lstrip('+')}%"))
        rows = self._session.execute(select(Patient, User).join(User, Patient.user_id == User.user_id)
                                     .where(Patient.patient_id.in_(known), User.erased_at.is_(None), or_(*conditions))
                                     .order_by(Patient.full_name).limit(20)).all()
        return [{"patient_id": patient.patient_id, "full_name": patient.full_name, "phone": patient.phone}
                for patient, _ in rows]
