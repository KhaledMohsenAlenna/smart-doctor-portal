"""Self-service account features (Phase 5).

UC-02  verify e-mail             issue a one-time link at registration, confirm it later
UC-06  request password reset    always the same reply, so it never reveals whether an e-mail is registered
UC-07  set a new password        one-time token, valid RESET_TOKEN_MINUTES; it also unlocks the account
UC-16  view notifications        the user's own notification inbox
UC-17  view and edit profile     patient: name, phone, date of birth; everyone: change password
UC-24  doctor edits own profile  bio shown on the public doctor profile

Tokens: 32 random bytes sent to the user; only their SHA-256 is stored (auth_tokens.token_hash).
"""
import hashlib
import secrets
from datetime import timedelta

from ..adapters.messaging import DeliveryError, build_sender
from ..daos.auth_token_dao import AuthTokenDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.notification_dao import NotificationDAO
from ..daos.patient_dao import PatientDAO
from ..daos.user_dao import UserDAO
from ..models import AuthToken, Channel, Role, TokenType, User, utcnow
from ..models.base import to_local
from ..models.exceptions import NotFoundException, UnauthenticatedException, ValidationException
from .audit_service import AuditService
from .auth_service import PHONE_PATTERN, validate_password
from .validation import optional_text, parse_iso_date, required_text

VERIFY_TOKEN_HOURS = 48
RESET_TOKEN_MINUTES = 60
GENERIC_RESET_REPLY = "If an account exists for this e-mail, a reset link has been sent. It is valid for 60 minutes."
INVALID_TOKEN = "This link is invalid or has expired. Please request a new one."
NOTIFICATION_TEXT = {
    "BOOKED": "Your appointment is booked.",
    "CANCELLED": "An appointment was cancelled.",
    "RESCHEDULED": "Your appointment was moved to a new time.",
    "REMINDER": "Reminder: you have an appointment within 24 hours.",
    "SCHEDULE_CHANGED": "A doctor's schedule changed and affects a booked appointment.",
}


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AccountService:
    def __init__(self, database, config, sender=None):
        self._database = database
        self._config = config
        self._sender = sender or build_sender(config)
        self._users = UserDAO(database)
        self._tokens = AuthTokenDAO(database)
        self._patients = PatientDAO(database)
        self._doctors = DoctorDAO(database)
        self._notifications = NotificationDAO(database)
        self._audit = AuditService(database)

    # ---------- tokens ----------
    def _issue_token(self, user, token_type, lifetime, now):
        for old in self._tokens.find_unused_for_user(user.user_id, token_type):  # one live link per purpose
            old.mark_used(now)
        raw = secrets.token_urlsafe(32)
        self._tokens.save(AuthToken(user_id=user.user_id, type=token_type, token_hash=hash_token(raw),
                                    expires_at=now + lifetime))
        return raw

    def _consume_token(self, raw, token_type, now):
        token = self._tokens.find_by_hash(hash_token(raw or ""), token_type) if raw else None
        if token is None or token.is_expired(now):
            raise ValidationException(INVALID_TOKEN)
        user = self._users.find_by_id(token.user_id)
        if user is None:
            raise ValidationException(INVALID_TOKEN)
        token.mark_used(now)
        return user

    def _mail(self, user, subject, body):
        try:
            self._sender.send(Channel.EMAIL, user.email, subject, body)
        except DeliveryError:
            pass  # the link can be requested again; the reply to the user never changes

    # ---------- UC-02 verify e-mail ----------
    def send_verification(self, user_id, link_for, now=None):
        """link_for(raw_token) -> absolute URL. Returns the link (shown in development only)."""
        now = now or utcnow()
        with self._database.transaction():
            user = self._users.find_by_id(user_id)
            if user is None:
                raise NotFoundException("Account not found.")
            if user.email_verified_at is not None:
                return None
            raw = self._issue_token(user, TokenType.VERIFY_EMAIL, timedelta(hours=VERIFY_TOKEN_HOURS), now)
            self._audit.record(user.user_id, "EMAIL_VERIFICATION_SENT", "user", user.user_id)
        link = link_for(raw)
        self._mail(user, "Confirm your ClinicCare e-mail",
                   f"Welcome to ClinicCare. Confirm your e-mail address within {VERIFY_TOKEN_HOURS} hours:\n{link}")
        return link

    def verify_email(self, raw_token, now=None):
        now = now or utcnow()
        with self._database.transaction():
            user = self._consume_token(raw_token, TokenType.VERIFY_EMAIL, now)
            if user.email_verified_at is None:
                user.email_verified_at = now
            self._audit.record(user.user_id, "EMAIL_VERIFIED", "user", user.user_id)
        return {"email": user.email, "verified_at": user.email_verified_at.isoformat()}

    # ---------- UC-06 / UC-07 password reset ----------
    def request_password_reset(self, email, link_for, now=None):
        """Same reply for every e-mail. Returns (reply, link or None); the link is shown in development only."""
        now = now or utcnow()
        email = User.normalize_email(email)
        if not email:
            raise ValidationException("Enter your e-mail address.")
        link = None
        with self._database.transaction():
            user = self._users.find_by_email(email)
            if user is not None and user.is_active():
                raw = self._issue_token(user, TokenType.RESET_PASSWORD, timedelta(minutes=RESET_TOKEN_MINUTES), now)
                self._audit.record(user.user_id, "PASSWORD_RESET_REQUESTED", "user", user.user_id)
                link = link_for(raw)
        if link:
            self._mail(user, "Reset your ClinicCare password",
                       f"Use this link within {RESET_TOKEN_MINUTES} minutes to choose a new password:\n{link}\n"
                       "If you did not ask for it, ignore this e-mail.")
        return GENERIC_RESET_REPLY, link

    def check_reset_token(self, raw_token, now=None):
        now = now or utcnow()
        token = self._tokens.find_by_hash(hash_token(raw_token or ""), TokenType.RESET_PASSWORD) if raw_token else None
        if token is None or token.is_expired(now):
            raise ValidationException(INVALID_TOKEN)
        return True

    def reset_password(self, raw_token, password, confirm_password=None, now=None):
        now = now or utcnow()
        password = validate_password(password)
        if confirm_password is not None and confirm_password != password:
            raise ValidationException("The two passwords do not match.")
        with self._database.transaction():
            user = self._consume_token(raw_token, TokenType.RESET_PASSWORD, now)
            user.password_hash = User.hash_password(password)
            user.register_successful_login()  # clears the lockout counter
            self._audit.record(user.user_id, "PASSWORD_RESET", "user", user.user_id)
        return {"email": user.email}

    # ---------- UC-17 / UC-24 profile ----------
    def _user(self, actor):
        if actor is None:
            raise UnauthenticatedException()
        user = self._users.find_by_id(actor.user_id)
        if user is None:
            raise NotFoundException("Account not found.")
        return user

    def profile(self, actor):
        user = self._user(actor)
        view = {"email": user.email, "role": user.role.value, "email_verified": user.email_verified_at is not None}
        if user.role == Role.PATIENT:
            patient = self._patients.find_by_user_id(user.user_id)
            view.update(full_name=patient.full_name, phone=patient.phone or "",
                        date_of_birth=patient.date_of_birth.isoformat() if patient.date_of_birth else "")
        elif user.role == Role.DOCTOR:
            doctor = self._doctors.find_by_user_id(user.user_id)
            view.update(full_name=doctor.full_name, bio=doctor.bio or "", doctor_id=doctor.doctor_id,
                        specialty=doctor.specialty.name if doctor.specialty else None,
                        clinic=doctor.clinic.name if doctor.clinic else None)
        return view

    def update_profile(self, actor, data, now=None):
        user = self._user(actor)
        now = now or utcnow()
        with self._database.transaction():
            if user.role == Role.PATIENT:
                patient = self._patients.find_by_user_id(user.user_id)
                phone = optional_text(data, "phone", 20)
                if phone and not PHONE_PATTERN.match(phone):
                    raise ValidationException("Enter the phone number with digits only, e.g. +201001234567.")
                birth = (data.get("date_of_birth") or "").strip()
                birth_date = parse_iso_date(birth) if birth else None
                if birth_date and birth_date >= now.date():
                    raise ValidationException("The date of birth must be in the past.")
                patient.update_profile(required_text(data, "full_name", 120), phone)
                patient.date_of_birth = birth_date
            elif user.role == Role.DOCTOR:
                bio = optional_text(data, "bio", 2000)
                self._doctors.find_by_user_id(user.user_id).update_profile(bio)
            else:
                raise ValidationException("This role has no editable profile fields.")
            self._audit.record(user.user_id, "PROFILE_UPDATED", "user", user.user_id)
        return self.profile(actor)

    def change_password(self, actor, current_password, new_password, confirm_password=None):
        user = self._user(actor)
        if not user.verify_password(current_password or ""):
            raise ValidationException("The current password is not correct.")
        new_password = validate_password(new_password)
        if confirm_password is not None and confirm_password != new_password:
            raise ValidationException("The two passwords do not match.")
        if user.verify_password(new_password):
            raise ValidationException("Choose a password different from the current one.")
        with self._database.transaction():
            user.password_hash = User.hash_password(new_password)
            self._audit.record(user.user_id, "PASSWORD_CHANGED", "user", user.user_id)
        return True

    # ---------- UC-16 notifications ----------
    def notifications(self, actor, limit=100):
        user = self._user(actor)
        rows = []
        for notification, appointment in self._notifications.find_for_recipient(user.user_id, limit):
            slot = appointment.slot
            zone = slot.doctor.clinic.timezone if slot and slot.doctor and slot.doctor.clinic else "UTC"
            rows.append({
                "notification_id": notification.notification_id,
                "type": notification.type.value,
                "text": NOTIFICATION_TEXT.get(notification.type.value, notification.type.value),
                "channel": notification.channel.value,
                "status": notification.status.value,
                "appointment_id": appointment.appointment_id,
                "appointment_start": to_local(slot.starts_at, zone).strftime("%Y-%m-%d %H:%M") if slot else None,
                "doctor": slot.doctor.full_name if slot and slot.doctor else None,
            })
        return rows
